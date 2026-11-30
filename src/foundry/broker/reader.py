"""Read-only Moomoo broker facts with strict wire mapping.

Every public read checks the expected competition paper account first. Account,
cash and order-history shapes were verified against the live server on 2026-11-19;
position rows and non-filled order status codes were not observable yet and fail
closed. Each mapper accepts one exact shape and never falls back to aliases.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus
from foundry.core.errors import FoundryError, SafetyError
from foundry.domain.order import BrokerOrderResult, BrokerPosition
from foundry.domain.symbol import CanonicalSymbol, SymbolNormalizationError

ACCOUNT_TOOL = "sim_trade_account_list"
POSITION_TOOL = "sim_trade_position_list"
ORDER_HISTORY_TOOL = "sim_trade_history_order_list"
CASH_TOOL = "sim_trade_cash_info"

#: Observed 2026-11-19: "Moomoo x Qoder AI Paper Trading Agent Challenge" is the only
#: account with account_type 2; ordinary paper accounts are type 1.
COMPETITION_ACCOUNT_TYPE = 2

#: Non-intent sentinel for a broker order whose remark is blank. Intent IDs are
#: generated as ``intent_<hash>``, so this value can never be a real intent.
UNMATCHED_REMARK_SENTINEL = "foundry_unmatched_broker_remark"

ET = ZoneInfo("America/New_York")

_ORDER_STATES = frozenset({"working", "filled", "cancelled", "rejected", "partial", "unknown"})
#: Mirrors the normalisation the reconciliation module expects. ``partial`` and
#: ``unknown`` only arise from unverified status codes (see ``_classify_unknown``).
_STATE_STATUS = {
    "working": BrokerOrderStatus.ACCEPTED,
    "filled": BrokerOrderStatus.FILLED,
    "cancelled": BrokerOrderStatus.REJECTED,
    "rejected": BrokerOrderStatus.REJECTED,
    "partial": BrokerOrderStatus.ACCEPTED,
    "unknown": BrokerOrderStatus.UNCERTAIN,
}
_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")


class BrokerReadError(FoundryError):
    """A broker response cannot be trusted as-is."""


class BrokerProtocolError(BrokerReadError, ValueError):
    """The broker response does not match the provisional shape."""


class AccountMismatchError(SafetyError):
    """The broker account list does not contain exactly the expected paper account."""


class ToolSession(Protocol):
    """The narrow MCP surface the reader needs."""

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


# ------------------------------------------------------------------ strict parsing


def _object(value: object, name: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise BrokerProtocolError(f"{name} must be a JSON object")
    return value


def _text(value: object, name: str, *, allow_blank: bool = False) -> str:
    if type(value) is not str:
        raise BrokerProtocolError(f"{name} must be a string")
    if not allow_blank and (
        not value
        or value != value.strip()
        or any(not character.isprintable() for character in value)
    ):
        raise BrokerProtocolError(f"{name} must be a nonblank, unpadded printable string")
    return value


def _integer(value: object, name: str) -> int:
    if type(value) is not int:
        raise BrokerProtocolError(f"{name} must be an integer")
    return value


def _boolean(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise BrokerProtocolError(f"{name} must be a boolean")
    return value


def _number(
    value: object, name: str, *, positive: bool = False, nonnegative: bool = False
) -> float:
    if type(value) is bool or type(value) not in (int, float):
        raise BrokerProtocolError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise BrokerProtocolError(f"{name} must be finite")
    if positive and number <= 0:
        raise BrokerProtocolError(f"{name} must be positive")
    if nonnegative and number < 0:
        raise BrokerProtocolError(f"{name} must be non-negative")
    return number


def _list(value: object, name: str) -> list[Any]:
    if type(value) is not list:
        raise BrokerProtocolError(f"{name} must be a list")
    return value


def _symbol(value: object) -> str:
    """Map a broker-reported ticker to the canonical bare form.

    Broker rows arrive as bare or ``US.``-prefixed uppercase tickers;
    ``CanonicalSymbol`` is the single grammar. The wire's own casing is not
    repaired: a lowercase code is a protocol breach, never an alias.
    """

    raw = _text(value, "symbol")
    try:
        symbol = CanonicalSymbol.parse(raw)
    except SymbolNormalizationError as exc:
        raise BrokerProtocolError(f"symbol must be a US ticker ({exc.code.value})") from None
    if raw != raw.upper():
        raise BrokerProtocolError("symbol must be an exact uppercase US ticker")
    return symbol.bare


# ------------------------------------------------------------------ envelope
#
# Wire shapes below were observed against the live Moomoo MCP server on 2026-11-19
# (competition account 1234567, market 100). Every response is
# ``{"ret_code": 0, "ret_msg": "success", "data": {...}, "pagination"?: {...}}`` and
# numbers arrive as decimal strings. Anything not yet observed fails closed.


def _data(payload: object, name: str) -> dict[str, Any]:
    body = _object(payload, name)
    code = body.get("ret_code")
    if type(code) is not int:
        raise BrokerProtocolError(f"{name} response is missing an integer ret_code")
    if code != 0:
        raise BrokerProtocolError(f"{name} failed: ret_code {code}: {body.get('ret_msg')!r}")
    return _object(body.get("data"), f"{name} data")


def _decimal(
    value: object, name: str, *, positive: bool = False, nonnegative: bool = False
) -> float:
    """Moomoo sends numbers as decimal strings; plain JSON numbers are also accepted."""

    if type(value) is str:
        if _DECIMAL.fullmatch(value) is None:
            raise BrokerProtocolError(f"{name} must be a plain decimal string")
        value = float(value)
    return _number(value, name, positive=positive, nonnegative=nonnegative)


def _microseconds(value: object, name: str) -> datetime:
    raw = value
    if type(raw) is str and raw.isdigit():
        raw = int(raw)
    if type(raw) is not int or raw <= 0:
        raise BrokerProtocolError(f"{name} must be a positive microsecond timestamp")
    return datetime.fromtimestamp(raw / 1_000_000, UTC)


# ------------------------------------------------------------------ account list


def _account_list_arguments() -> dict[str, Any]:
    return {}


def _map_account_list(payload: object, expected: PaperAccountContext) -> PaperAccountContext:
    """``data.accounts[] = {account_id, market_id, account_type, account_title, ...}``.

    The ``sim_trade_*`` family only lists paper accounts, so the account is paper by
    construction; it must still appear exactly once with the expected market.
    """

    data = _data(payload, "account list")
    accounts = _list(data.get("accounts"), "accounts")
    matching = 0
    for entry in accounts:
        row = _object(entry, "account row")
        account_id = _text(row.get("account_id"), "account_id")
        market = _integer(row.get("market_id"), "market_id")
        if account_id == expected.acc_id:
            if market != expected.market:
                raise AccountMismatchError("expected account is listed under another market")
            if _integer(row.get("account_type"), "account_type") != COMPETITION_ACCOUNT_TYPE:
                # The user's ordinary paper accounts are type 1; only the challenge
                # account is type 2. Refuse a misconfigured ordinary paper account.
                raise AccountMismatchError("expected account is not the competition account")
            matching += 1
    if matching != 1:
        raise AccountMismatchError(
            "broker account list does not contain exactly one expected paper account"
        )
    return expected


# -------------------------------------------------------------------- positions


def _position_list_arguments(expected: PaperAccountContext) -> dict[str, Any]:
    return {"acc_id": expected.acc_id, "market": expected.market}


#: Position row fields observed 2026-11-19: ``symbol`` bare ticker, ``qty`` signed decimal
#: string, ``cur_price`` mark, ``mv`` signed market value, ``pstn_type`` 0 long / 1 short
#: (Spike-2 KO short: ``qty "-11"``, ``mv "-1053.47"``, ``pstn_type 1``). A closed position
#: stays listed with ``qty "0"`` and is skipped. Any other type, or a sign that disagrees
#: with the type, fails closed.
_POSITION_FIELDS = ("symbol", "qty", "cur_price", "mv", "pstn_type")
_LONG_POSITION, _SHORT_POSITION = 0, 1


def _map_positions(payload: object, expected: PaperAccountContext) -> tuple[BrokerPosition, ...]:
    data = _data(payload, "position list")
    rows = _list(data.get("positions"), "positions")
    positions: list[BrokerPosition] = []
    seen: set[str] = set()
    for entry in rows:
        row = _object(entry, "position row")
        missing = [f for f in _POSITION_FIELDS if f not in row]
        if missing:
            raise BrokerProtocolError(
                f"position row shape not yet verified: missing {missing}; got {sorted(row)}"
            )
        symbol = _symbol(row["symbol"])
        if symbol in seen:
            raise BrokerProtocolError("position list repeats a symbol")
        seen.add(symbol)
        kind = _integer(row["pstn_type"], "pstn_type")
        quantity = _decimal(row["qty"], "qty")
        if quantity == 0:
            continue  # a position closed this session stays listed with qty 0
        if kind not in (_LONG_POSITION, _SHORT_POSITION):
            raise BrokerProtocolError(f"position type {kind!r} for {symbol} not yet verified")
        if (kind == _SHORT_POSITION) != (quantity < 0):
            raise BrokerProtocolError(f"{symbol} qty {quantity} disagrees with pstn_type {kind}")
        price = _decimal(row["cur_price"], "cur_price", nonnegative=True)
        value = _decimal(row["mv"], "mv")
        # The broker's own market value must agree with qty x mark (cent rounding only).
        if abs(quantity * price - value) > max(0.01, abs(quantity) * 0.01):
            raise BrokerProtocolError(f"{symbol} mv {value} disagrees with qty x cur_price")
        positions.append(BrokerPosition(symbol=symbol, quantity=quantity, market_price=price))
    return tuple(positions)


# -------------------------------------------------------------------------- cash


def _cash_info_arguments(expected: PaperAccountContext) -> dict[str, Any]:
    return {"acc_id": expected.acc_id}


def _map_cash(payload: object, expected: PaperAccountContext) -> float:
    """Economic cash: ``total_asset - long_mv - short_mv``.

    ``balance`` is not cash once a short exists: Moomoo holds 60% of the short's value
    back from it (Spike-2, 2026-11-19: an 11-share KO short moved ``balance`` *down*
    $632.98). ``total_asset - long_mv - short_mv`` (``short_mv`` is negative) behaves
    like ledger cash, i.e. cash plus short-sale proceeds less fees: it equalled
    ``balance`` with no shorts (99,299.52) and the ledger projection with the short
    open (100,352.09). The account check runs before this read.
    """

    data = _data(payload, "cash info")
    total = _decimal(data.get("total_asset"), "total_asset")
    long_mv = _decimal(data.get("long_mv"), "long_mv", nonnegative=True)
    short_mv = _decimal(data.get("short_mv"), "short_mv")
    if short_mv > 0:
        raise BrokerProtocolError("short_mv must not be positive")
    return total - long_mv - short_mv


# ----------------------------------------------------------------- order history

#: Observed order status codes (Spike-1/Spike-2, 2026-11-19): ``2`` working (accepted,
#: resting or not yet filled), ``4`` filled in full, ``5`` cancelled. Partial-fill,
#: rejected and expired codes are still unobserved, so their numeric values are never
#: guessed. Any other code is classified from the economic evidence in the row alone
#: (see ``_classify_unknown``); the raw code is kept in ``raw_metadata["status_code"]``.
_STATUS_CODES: dict[int, str] = {2: "working", 4: "filled", 5: "cancelled"}
_SIDE_CODES = {1: "BUY", 2: "SELL"}
_PAGE_SIZE = 50
_MAX_PAGES = 20


def _session_bounds(session: date) -> tuple[int, int]:
    start = datetime.combine(session, time(0, 0), ET)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1_000_000), int(end.timestamp() * 1_000_000)


def _history_order_arguments(
    expected: PaperAccountContext, session: date, next_key: str | None = None
) -> dict[str, Any]:
    begin, end = _session_bounds(session)
    arguments: dict[str, Any] = {
        "acc_id": expected.acc_id,
        "market": expected.market,
        "time_begin": begin,
        "time_end": end,
        "page_size": _PAGE_SIZE,
    }
    if next_key is not None:
        arguments["next_key"] = next_key
    return arguments


def _next_key(payload: object) -> str | None:
    pagination = _object(payload, "order history").get("pagination")
    if pagination is None:
        return None
    page = _object(pagination, "pagination")
    if not _boolean(page.get("has_more"), "has_more"):
        return None
    return _text(page.get("next_key"), "next_key")


def _classify_unknown(filled: float, quantity: float) -> str:
    """State for a row whose status code is not in ``_STATUS_CODES``.

    The economics decide, not the code: a full cumulative fill is filled, nothing
    filled is unknown (no fill is recorded and the order stays uncertain), and anything
    in between is a partial fill. Callers have already rejected ``filled > quantity``.
    """

    if filled == quantity:
        return "filled"
    if filled == 0:
        return "unknown"
    return "partial"


def _map_order(entry: object, received_at: datetime) -> BrokerOrderResult:
    row = _object(entry, "order row")
    broker_order_id = _text(row.get("order_id"), "order_id")
    raw_text = row.get("text", "")
    if raw_text is None:
        raw_text = ""
    if type(raw_text) is not str:
        raise BrokerProtocolError("order text must be a string")
    if any(not character.isprintable() for character in raw_text):
        raise BrokerProtocolError("order text contains control characters")
    intent_id = raw_text if raw_text else UNMATCHED_REMARK_SENTINEL
    symbol = _symbol(row.get("symbol"))
    side = _SIDE_CODES.get(_integer(row.get("side"), "side"))
    if side is None:
        raise BrokerProtocolError("side must be 1 (buy) or 2 (sell)")
    quantity = _decimal(row.get("qty"), "qty", positive=True)
    filled = _decimal(row.get("cum_qty"), "cum_qty", nonnegative=True)
    if "avg_fill_price" not in row:
        raise BrokerProtocolError("order row is missing avg_fill_price")
    average_raw = row["avg_fill_price"]
    # Unfilled rows were observed with avg_fill_price "0" (Spike-2 cover) and with a
    # stray price (Spike-2 short): with nothing filled there is no fill price to keep.
    unfilled = _decimal(row.get("cum_qty"), "cum_qty", nonnegative=True) == 0
    average = (
        None
        if average_raw is None or unfilled
        else _decimal(average_raw, "avg_fill_price", positive=True)
    )
    code = _integer(row.get("status"), "status")
    _microseconds(row.get("create_time"), "create_time")

    if filled > quantity:
        raise BrokerProtocolError("filled quantity exceeds the order quantity")
    state = _STATUS_CODES.get(code)
    if state is None:
        state = _classify_unknown(filled, quantity)
    if filled == 0:
        if average is not None:
            raise BrokerProtocolError("zero filled quantity must not report a fill price")
        filled_quantity: float | None = None
        average_fill_price: float | None = None
    else:
        if average is None:
            raise BrokerProtocolError("filled quantity requires an average fill price")
        filled_quantity = filled
        average_fill_price = average
    if state == "filled" and (filled != quantity or average is None):
        raise BrokerProtocolError("a filled order must report its full cumulative fill")

    return BrokerOrderResult(
        intent_id=intent_id,
        status=_STATE_STATUS[state],
        broker_order_id=broker_order_id,
        filled_quantity=filled_quantity,
        average_fill_price=average_fill_price,
        raw_metadata={
            "intent_id": intent_id,
            "symbol": symbol,
            "side": side,
            "order_quantity": quantity,
            "order_state": state,
            "status_code": code,
        },
        received_at=received_at,
    )


def _map_orders(
    payload: object,
    expected: PaperAccountContext,
    session: date,
    received_at: datetime,
) -> tuple[BrokerOrderResult, ...]:
    data = _data(payload, "order history")
    rows = _list(data.get("orders"), "orders")
    results: list[BrokerOrderResult] = []
    for entry in rows:
        row = _object(entry, "order row")
        created = _microseconds(row.get("create_time"), "create_time")
        if created.astimezone(ET).date() != session:
            continue
        results.append(_map_order(entry, received_at))
    return tuple(results)


# ---------------------------------------------------------------- normalised check


def validate_broker_order(result: object) -> BrokerOrderResult:
    """Validate the shared normalised order contract and return the result."""

    if type(result) is not BrokerOrderResult:
        raise ValueError("broker order result must be a BrokerOrderResult")
    metadata = result.raw_metadata
    if type(metadata) is not dict:
        raise ValueError("broker order raw_metadata must be a dict")
    symbol = metadata.get("symbol")
    if type(symbol) is not str or not symbol:
        raise ValueError("broker order metadata symbol must be a nonblank string")
    side = metadata.get("side")
    if side not in ("BUY", "SELL"):
        raise ValueError("broker order metadata side must be BUY or SELL")
    quantity = metadata.get("order_quantity")
    if type(quantity) is bool or type(quantity) not in (int, float):
        raise ValueError("broker order metadata order_quantity must be numeric")
    if not math.isfinite(float(quantity)) or float(quantity) <= 0:
        raise ValueError("broker order metadata order_quantity must be finite and positive")
    state = metadata.get("order_state")
    if state not in _ORDER_STATES:
        raise ValueError("broker order metadata order_state is unknown")
    if "intent_id" in metadata and metadata["intent_id"] != result.intent_id:
        raise ValueError("broker order metadata intent_id disagrees with the result")
    if not result.intent_id:
        raise ValueError("broker order intent_id must be nonblank")
    if type(result.status) is not BrokerOrderStatus:
        raise ValueError("broker order status must be a BrokerOrderStatus")
    if result.status is not _STATE_STATUS[state]:
        raise ValueError("broker order status disagrees with order_state")
    filled = result.filled_quantity
    price = result.average_fill_price
    if (filled is None) is not (price is None):
        raise ValueError("filled quantity and average price must be supplied together")
    if filled is not None:
        if not math.isfinite(filled) or filled <= 0:
            raise ValueError("filled quantity must be finite and positive")
        if filled > float(quantity):
            raise ValueError("filled quantity exceeds the order quantity")
    if state == "filled" and (filled is None or filled != float(quantity)):
        raise ValueError("a filled order must report its full cumulative fill")
    if state == "working" and filled is not None and filled >= float(quantity):
        raise ValueError("a working order cannot already be fully filled")
    if state == "partial" and (filled is None or filled >= float(quantity)):
        raise ValueError("a partial order must report a fill below the order quantity")
    if state == "unknown" and filled is not None:
        raise ValueError("an unknown-status order must not report a fill")
    if state == "cancelled" and filled is not None and filled >= float(quantity):
        raise ValueError("a cancelled order cannot be fully filled")
    if state == "rejected" and filled is not None:
        raise ValueError("a rejected order must not report a fill")
    if result.broker_order_id is not None and (
        type(result.broker_order_id) is not str or not result.broker_order_id
    ):
        raise ValueError("broker order id must be a nonblank string when present")
    if type(result.message) is not str:
        raise ValueError("broker order message must be a string")
    if result.received_at.tzinfo is None or result.received_at.utcoffset() is None:
        raise ValueError("broker order received_at must be timezone-aware")
    return result


# --------------------------------------------------------------------- reader


class MoomooBrokerReader:
    """Direct broker facts for the competition paper account."""

    def __init__(
        self,
        session: ToolSession,
        expected_account: PaperAccountContext,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(expected_account, PaperAccountContext):
            raise TypeError("expected_account must be a PaperAccountContext")
        self._session = session
        self.expected_account = expected_account
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self._clock()
        if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
            raise BrokerProtocolError("clock must return a timezone-aware datetime")
        return now

    def account(self) -> PaperAccountContext:
        payload = _object(
            self._session.call(ACCOUNT_TOOL, _account_list_arguments()), "account list"
        )
        return _map_account_list(payload, self.expected_account)

    def positions(self) -> tuple[BrokerPosition, ...]:
        self.account()
        payload = _object(
            self._session.call(POSITION_TOOL, _position_list_arguments(self.expected_account)),
            "position list",
        )
        return _map_positions(payload, self.expected_account)

    def orders(self, session: date) -> tuple[BrokerOrderResult, ...]:
        if type(session) is not date:
            raise TypeError("orders() requires a session date")
        self.account()
        received_at = self._now()
        results: list[BrokerOrderResult] = []
        next_key: str | None = None
        for _ in range(_MAX_PAGES):
            payload = _object(
                self._session.call(
                    ORDER_HISTORY_TOOL,
                    _history_order_arguments(self.expected_account, session, next_key),
                ),
                "order history",
            )
            results.extend(_map_orders(payload, self.expected_account, session, received_at))
            next_key = _next_key(payload)
            if next_key is None:
                ids = [r.broker_order_id for r in results]
                if len(ids) != len(set(ids)):
                    raise BrokerProtocolError("order history pages repeat an order")
                return tuple(results)
        raise BrokerProtocolError("order history exceeds the page limit")

    def cash(self) -> float:
        self.account()
        payload = _object(
            self._session.call(CASH_TOOL, _cash_info_arguments(self.expected_account)),
            "cash info",
        )
        return _map_cash(payload, self.expected_account)


__all__ = [
    "ACCOUNT_TOOL",
    "CASH_TOOL",
    "COMPETITION_ACCOUNT_TYPE",
    "ORDER_HISTORY_TOOL",
    "POSITION_TOOL",
    "UNMATCHED_REMARK_SENTINEL",
    "AccountMismatchError",
    "BrokerProtocolError",
    "BrokerReadError",
    "MoomooBrokerReader",
    "ToolSession",
    "validate_broker_order",
]
