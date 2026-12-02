"""Pure broker reconciliation and a durable S8 adapter; callers own suspension."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import BrokerResults, record_to_json
from foundry.artifacts.types import ArtifactType
from foundry.broker.reader import validate_broker_order
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus, OrderSide
from foundry.core.ids import canonical_json, content_hash
from foundry.core.money import (
    NOTIONAL_TOLERANCE_DECIMAL,
    QUANTITY_TOLERANCE_DECIMAL,
    ZERO_DECIMAL,
    canonical_decimal_text,
    exact_decimal,
)
from foundry.domain.order import (
    BrokerOrderResult,
    BrokerPosition,
    OrderIntent,
    PaperOrder,
)
from foundry.domain.reconciliation import ReconBreak, ReconBreakType, Reconciliation
from foundry.ledger import FeeCover, FeeRecord, FillRecord, FinancingRecord, LedgerConflictError
from foundry.ops.schedule import COMPETITION_SESSIONS, ET

if TYPE_CHECKING:
    from foundry.ledger.store import LedgerStore, LedgerView

#: Claimed orders absent at the broker become FILL_MISSING at this age.
CLAIM_GRACE = timedelta(minutes=10)
#: Cash allowance for broker cent rounding only, never for fees. moomoo rounds each reported
#: value to the cent and derived cash (total assets minus market values) is a difference of
#: rounded values, so the broker can differ from the projection by a fraction of a cent per
#: fill. The allowance is bounded at a few cents: ``CENT_ROUNDING_BASE`` covers the snapshot
#: and derived cash, and ``CENT_ROUNDING_PER_FILL`` half a cent per contributing fill.
#: Real fees ($0.99 or more per order observed) are far larger, so they still break and are
#: inferred by ``infer_fee``.
CENT_ROUNDING_BASE = Decimal("0.02")
CENT_ROUNDING_PER_FILL = Decimal("0.005")
#: Per-fill fee cap for cash-delta fee inference: $5 or 0.5% of fill notional, whichever
#: is larger. The Spike-1 fill (2 AAPL, $697.14) was charged $0.99.
FEE_CAP_FLOOR = Decimal("5")
FEE_CAP_RATE = Decimal("0.005")
#: Non-trade cash adjustments (short borrow/financing fees, interest). Moomoo books them
#: straight to cash with no order row: 11-25 to 11-27 cash fell $5.82 with no order on
#: $29.6k short (about 3.6% a year). ``infer_financing`` accepts a day with no new fill
#: only within short notional x this annual ceiling x calendar days since the last
#: recorded cash event, plus a small floor for mark-timing jitter in the derived cash.
FINANCING_RATE_CAP = Decimal("0.10")
FINANCING_FLOOR = Decimal("0.50")
#: Clock skew allowed between injected now and observed timestamps.
CLOCK_SKEW = timedelta(minutes=5)

_ORDER_STATES = {
    "working": BrokerOrderStatus.ACCEPTED,
    "filled": BrokerOrderStatus.FILLED,
    "cancelled": BrokerOrderStatus.REJECTED,
    "rejected": BrokerOrderStatus.REJECTED,
    "partial": BrokerOrderStatus.ACCEPTED,
    "unknown": BrokerOrderStatus.UNCERTAIN,
}
_ORDER_BREAKS = {
    ReconBreakType.ORDER_ORPHAN,
    ReconBreakType.FILL_MISSING,
    ReconBreakType.UNMATCHED_BROKER_ORDER,
}


@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerView:
    """One broker observation: account, positions, session orders and cash."""

    account: PaperAccountContext
    positions: tuple[BrokerPosition, ...]
    orders: tuple[BrokerOrderResult, ...]
    cash: Decimal
    observed_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.account, PaperAccountContext):
            raise TypeError("broker view account must be a PaperAccountContext")
        object.__setattr__(self, "positions", tuple(self.positions))
        object.__setattr__(self, "orders", tuple(self.orders))
        for position in self.positions:
            if not isinstance(position, BrokerPosition):
                raise TypeError("broker view positions must be BrokerPosition records")
        for order in self.orders:
            if not isinstance(order, BrokerOrderResult):
                raise TypeError("broker view orders must be BrokerOrderResult records")
        object.__setattr__(self, "cash", exact_decimal(self.cash, "broker view cash"))
        _aware(self.observed_at, "broker view observed_at")


@dataclass(slots=True)
class _Facts:
    """An attributable broker order with its normalised source facts."""

    broker_order_id: str
    intent_id: str
    symbol: str
    side: OrderSide
    quantity: Decimal
    filled_quantity: Decimal
    filled_price: Decimal | None


class _InvalidOrder(ValueError):
    """Broker facts for a known order are internally inconsistent."""


def _aware(value: object, name: str) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


def _number(value: object, name: str, *, positive: bool = False) -> Decimal:
    number = exact_decimal(value, name)
    if positive and number <= 0:
        raise ValueError(f"{name} must be positive")
    return number


def _canonical(value: Any) -> Any:
    """JSON-ready, order-independent projection for snapshot hashing."""

    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _canonical(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return canonical_decimal_text(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        return {str(key): _canonical(item) for key, item in sorted(value.items(), key=str)}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_canonical(item) for item in value]
        return sorted(items, key=canonical_json)
    raise TypeError(f"cannot canonicalise {type(value).__name__}")


def _ledger_view(ledger_view: object) -> Any:
    if ledger_view is None:
        raise TypeError("ledger view is required; no baseline may be inferred")
    for name in (
        "account",
        "intents",
        "approved_orders",
        "submissions",
        "broker_orders",
        "fills",
        "positions",
        "cash",
        "snapshot_at",
    ):
        if not hasattr(ledger_view, name):
            raise TypeError(f"ledger view is missing {name!r}")
    if not isinstance(ledger_view.account, PaperAccountContext):
        raise TypeError("ledger view account must be a PaperAccountContext")
    names = ("intents", "approved_orders", "submissions", "broker_orders", "fills", "positions")
    for name in names:
        if not isinstance(getattr(ledger_view, name), tuple):
            raise TypeError(f"ledger view {name} must be a tuple")
    _number(ledger_view.cash, "ledger view cash")
    _aware(ledger_view.snapshot_at, "ledger view snapshot_at")
    return ledger_view


def _intent_key(item: object) -> object:
    return getattr(item, "intent_id", None)


def _index(items: tuple, name: str, key: Callable[[Any], Any]) -> dict[str, Any]:
    indexed: dict[str, Any] = {}
    for item in items:
        identity = key(item)
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError(f"{name} record is missing a usable identifier")
        if identity in indexed:
            raise ValueError(f"{name} contains duplicate identifier {identity!r}")
        indexed[identity] = item
    return indexed


def _remark(order: BrokerOrderResult) -> str | None:
    metadata = order.raw_metadata
    if not isinstance(metadata, Mapping):
        return None
    value = metadata.get("intent_id")
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def _facts(order: BrokerOrderResult, approved: PaperOrder) -> _Facts:
    validate_broker_order(order)
    if order.intent_id != approved.intent_id:
        raise _InvalidOrder("broker remark disagrees with the approved intent")
    metadata = order.raw_metadata
    if not isinstance(metadata, Mapping):
        raise _InvalidOrder("broker order metadata is not a mapping")
    symbol = metadata.get("symbol")
    if not isinstance(symbol, str) or not symbol.strip():
        raise _InvalidOrder("broker order metadata symbol is invalid")
    side = metadata.get("side")
    if side not in (OrderSide.BUY.value, OrderSide.SELL.value):
        raise _InvalidOrder("broker order metadata side is invalid")
    quantity = _number(metadata.get("order_quantity"), "order_quantity", positive=True)
    state = metadata.get("order_state")
    if state not in _ORDER_STATES:
        raise _InvalidOrder("broker order metadata order_state is invalid")
    filled = order.filled_quantity
    price = order.average_fill_price
    if order.status is BrokerOrderStatus.UNCERTAIN and filled is not None:
        raise _InvalidOrder("uncertain broker order reports a fill")
    if order.status is not _ORDER_STATES[state]:
        raise _InvalidOrder("broker order status disagrees with order_state")
    if symbol != approved.symbol:
        raise _InvalidOrder("broker order symbol disagrees with the approved order")
    if side != approved.side.value:
        raise _InvalidOrder("broker order side disagrees with the approved order")
    approved_quantity = _number(approved.quantity, "approved quantity", positive=True)
    if abs(quantity - approved_quantity) > QUANTITY_TOLERANCE_DECIMAL:
        raise _InvalidOrder("broker order quantity disagrees with the approved order")
    if state == "filled" and filled is None:
        raise _InvalidOrder("filled broker order has no cumulative fill")
    if state == "rejected" and filled is not None:
        raise _InvalidOrder("rejected broker order reports a fill")
    if filled is not None:
        filled = _number(filled, "filled_quantity", positive=True)
        price = _number(price, "average_fill_price", positive=True)
        if filled > approved_quantity + QUANTITY_TOLERANCE_DECIMAL:
            raise _InvalidOrder("broker fill quantity exceeds the approved quantity")
        if filled > quantity + QUANTITY_TOLERANCE_DECIMAL:
            raise _InvalidOrder("broker fill quantity exceeds the order quantity")
    broker_order_id = order.broker_order_id
    if not isinstance(broker_order_id, str) or not broker_order_id.strip():
        raise _InvalidOrder("matched broker order has no broker_order_id")
    return _Facts(
        broker_order_id=broker_order_id,
        intent_id=approved.intent_id,
        symbol=symbol,
        side=approved.side,
        quantity=quantity,
        filled_quantity=filled if filled is not None else ZERO_DECIMAL,
        filled_price=price if filled is not None else None,
    )


def _stored_fill(fill: object) -> tuple[str, str, Decimal, Decimal]:
    names = (
        "broker_order_id",
        "intent_id",
        "cumulative_quantity",
        "cumulative_notional",
        "observed_at",
    )
    for name in names:
        if not hasattr(fill, name):
            raise TypeError(f"ledger fill is missing {name!r}")
    broker_order_id = fill.broker_order_id
    intent_id = fill.intent_id
    if not isinstance(broker_order_id, str) or not broker_order_id.strip():
        raise ValueError("ledger fill broker_order_id is invalid")
    if not isinstance(intent_id, str) or not intent_id.strip():
        raise ValueError("ledger fill intent_id is invalid")
    quantity = _number(fill.cumulative_quantity, "fill cumulative_quantity", positive=True)
    notional = _number(fill.cumulative_notional, "fill cumulative_notional")
    if notional < 0:
        raise ValueError("ledger fill cumulative_notional must be non-negative")
    _aware(fill.observed_at, "ledger fill observed_at")
    return broker_order_id, intent_id, quantity, notional


def _effective_fill(
    facts: _Facts, stored: tuple[str, str, Decimal, Decimal] | None, breaks: list[ReconBreak]
) -> tuple[Decimal, Decimal] | None:
    """Return (cumulative quantity, cumulative notional), preferring newer broker truth."""

    if stored is None:
        if facts.filled_quantity <= 0:
            return None
        if facts.filled_price is None:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=facts.symbol,
                    detail=f"broker fill for {facts.intent_id} has no price",
                )
            )
            return None
        return facts.filled_quantity, facts.filled_quantity * facts.filled_price
    _, stored_intent, stored_qty, stored_notional = stored
    if stored_intent != facts.intent_id:
        breaks.append(
            ReconBreak(
                break_type=ReconBreakType.ORDER_ORPHAN,
                symbol=facts.symbol,
                detail=f"fill {facts.broker_order_id} intent disagrees with the broker order",
            )
        )
        return None
    broker_qty = facts.filled_quantity
    if stored_qty - broker_qty > QUANTITY_TOLERANCE_DECIMAL:
        breaks.append(
            ReconBreak(
                break_type=ReconBreakType.ORDER_ORPHAN,
                symbol=facts.symbol,
                detail=(
                    f"fill {facts.broker_order_id} regressed from {stored_qty} "
                    f"to {broker_qty} shares"
                ),
            )
        )
        return None
    if abs(broker_qty - stored_qty) <= QUANTITY_TOLERANCE_DECIMAL:
        broker_notional = (
            facts.filled_price * stored_qty if facts.filled_price is not None else None
        )
        if broker_notional is None or abs(broker_notional - stored_notional) > (
            NOTIONAL_TOLERANCE_DECIMAL
        ):
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=facts.symbol,
                    detail=f"fill {facts.broker_order_id} changes price at the same quantity",
                )
            )
            return None
        return stored_qty, stored_notional
    if facts.filled_price is None:
        breaks.append(
            ReconBreak(
                break_type=ReconBreakType.ORDER_ORPHAN,
                symbol=facts.symbol,
                detail=f"increased fill {facts.broker_order_id} has no price",
            )
        )
        return None
    return broker_qty, broker_qty * facts.filled_price


def _session_closed(session: date, now: datetime) -> bool:
    local = now.astimezone(ET)
    close = COMPETITION_SESSIONS.get(session)
    if close is None:
        # Not a calendar session (or past the competition): closed once the date has
        # passed, so a claim can never stay live forever.
        return local.date() > session
    return local >= datetime.combine(session, close, ET)


def _after_close(run: RunStamp, now: datetime) -> bool:
    return _session_closed(run.cycle_date, now)


def reconcile_views(
    ledger_view: LedgerView,
    broker_view: BrokerView,
    now: datetime,
    *,
    run: RunStamp | None = None,
    session_scope: bool = False,
) -> Reconciliation:
    """Pure S8 comparison. Raises on unusable inputs; never mutates state.

    ``session_scope`` (end of day) accepts a claim from any run of ``run.cycle_date``;
    by default (S8) a broker order must belong to a claim of ``run`` itself.
    """

    return _reconcile(ledger_view, broker_view, now, run=run, session_scope=session_scope)[0]


def cash_rounding_allowance(fill_count: int) -> Decimal:
    """Most broker cash may differ from the projection through cent rounding alone."""

    return CENT_ROUNDING_BASE + CENT_ROUNDING_PER_FILL * fill_count


def _reconcile(
    ledger_view: LedgerView,
    broker_view: BrokerView,
    now: datetime,
    *,
    run: RunStamp | None = None,
    session_scope: bool = False,
) -> tuple[Reconciliation, float, int]:
    """The comparison, the cash the ledger projects (net of recorded fees), and the count of
    fills that contributed to that projection (the basis of the cash rounding allowance)."""

    lv = _ledger_view(ledger_view)
    if not isinstance(broker_view, BrokerView):
        raise TypeError("broker view must be a BrokerView")
    _aware(now, "now")
    if lv.account != broker_view.account:
        raise ValueError("ledger and broker accounts do not match")
    if now < broker_view.observed_at - CLOCK_SKEW or now < lv.snapshot_at - CLOCK_SKEW:
        raise ValueError("now precedes the reconciled snapshots")

    ledger_sha = content_hash(_canonical(lv))
    broker_sha = content_hash(_canonical(broker_view))

    intents = _index(lv.intents, "intent", _intent_key)
    approved = _index(lv.approved_orders, "approved order", _intent_key)
    submissions = _index(lv.submissions, "submission", _intent_key)
    for item in intents.values():
        if not isinstance(item, OrderIntent):
            raise TypeError("ledger intents must be OrderIntent records")
    for item in approved.values():
        if not isinstance(item, PaperOrder):
            raise TypeError("ledger approved orders must be PaperOrder records")
    for item in lv.positions:
        if not isinstance(item, BrokerPosition):
            raise TypeError("ledger positions must be BrokerPosition records")
    for item in lv.broker_orders:
        if not isinstance(item, BrokerOrderResult):
            raise TypeError("ledger broker orders must be BrokerOrderResult records")
    for submission in submissions.values():
        if not hasattr(submission, "claimed_at"):
            raise TypeError("ledger submission is missing claimed_at")
        _aware(submission.claimed_at, "submission claimed_at")

    stored: dict[str, tuple[str, str, float, float]] = {}
    for fill in lv.fills:
        record = _stored_fill(fill)
        if record[0] in stored:
            raise ValueError(f"ledger fills contain duplicate {record[0]!r}")
        stored[record[0]] = record

    breaks: list[ReconBreak] = []
    unmatched: list[str] = []
    matched_intents: set[str] = set()
    used_order_ids: set[str] = set()
    contributions: list[tuple[str, Decimal, Decimal]] = []  # symbol, signed qty, signed cash

    recorded_by_intent: dict[str, str] = {}
    recorded_by_id: dict[str, str | None] = {}
    for recorded in lv.broker_orders:
        reason = _remark(recorded)
        if reason is not None and recorded.broker_order_id:
            recorded_by_intent.setdefault(reason, recorded.broker_order_id)
        if recorded.broker_order_id:
            recorded_by_id.setdefault(recorded.broker_order_id, reason)

    for order in broker_view.orders:
        prior_intent = recorded_by_id.get(order.broker_order_id or "")
        if prior_intent is not None and _remark(order) not in (None, prior_intent):
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=None,
                    detail=(
                        f"recorded broker id {order.broker_order_id} now carries another intent"
                    ),
                )
            )
            continue
        reason = _remark(order)
        if (
            reason is None
            or reason not in approved
            or reason not in submissions
            or reason not in intents
            or intents[reason].planned_execution_date
            != (run.cycle_date if run is not None else now.astimezone(ET).date())
            # EOD reconciles the whole session under its own run id; the claims belong
            # to the cycle run that placed them (11-24: matching on the EOD id made
            # every order "unmatched" and tripped the kill switch on a clean day).
            or (run is not None and not session_scope and submissions[reason].run_id != run.run_id)
        ):
            label = order.broker_order_id or (
                f"unidentified-order-at-{order.received_at.isoformat()}"
            )
            unmatched.append(label)
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.UNMATCHED_BROKER_ORDER,
                    symbol=None,
                    detail=f"broker order {label} has no approved, claimed intent",
                )
            )
            continue
        try:
            facts = _facts(order, approved[reason])
        except (TypeError, ValueError) as exc:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=approved[reason].symbol,
                    detail=f"broker order for {reason}: {exc}",
                )
            )
            continue
        if reason in matched_intents:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=facts.symbol,
                    detail=f"multiple broker orders for intent {reason}",
                )
            )
            continue
        if facts.broker_order_id in used_order_ids:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=facts.symbol,
                    detail=f"duplicate broker order id {facts.broker_order_id}",
                )
            )
            continue
        recorded_id = recorded_by_intent.get(reason)
        if recorded_id is not None and recorded_id != facts.broker_order_id:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=facts.symbol,
                    detail=(
                        f"intent {reason} was recorded as {recorded_id}, "
                        f"broker now shows {facts.broker_order_id}"
                    ),
                )
            )
            continue
        used_order_ids.add(facts.broker_order_id)
        matched_intents.add(reason)
        if (
            run is not None
            and order.raw_metadata.get("order_state") == "working"
            and _after_close(run, now)
        ):
            # Placement orders are intraday-only and must expire at the close. One still
            # working afterwards means that assumption failed: stop, never carry it over.
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=facts.symbol,
                    detail=f"intraday order {facts.broker_order_id} still working after the close",
                )
            )
        effective = _effective_fill(facts, stored.get(facts.broker_order_id), breaks)
        if effective is not None:
            quantity, notional = effective
            sign = Decimal(1) if facts.side is OrderSide.BUY else Decimal(-1)
            contributions.append((facts.symbol, sign * quantity, -sign * notional))

    for broker_order_id, record in stored.items():
        _, intent_id, quantity, notional = record
        if broker_order_id in used_order_ids:
            continue
        order = approved.get(intent_id)
        if intent_id not in intents or order is None or intent_id not in submissions:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=order.symbol if order is not None else None,
                    detail=f"durable fill {broker_order_id} has no approved, claimed intent",
                )
            )
            continue
        approved_quantity = exact_decimal(order.quantity, "approved quantity")
        if quantity > approved_quantity + QUANTITY_TOLERANCE_DECIMAL:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=order.symbol,
                    detail=f"durable fill {broker_order_id} exceeds approved quantity",
                )
            )
            continue
        sign = Decimal(1) if order.side is OrderSide.BUY else Decimal(-1)
        contributions.append((order.symbol, sign * quantity, -sign * notional))

    terminal: set[str] = set()
    for order in lv.broker_orders:
        if order.intent_id not in approved:
            continue
        try:
            _facts(order, approved[order.intent_id])
        except (TypeError, ValueError) as exc:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.ORDER_ORPHAN,
                    symbol=approved[order.intent_id].symbol,
                    detail=f"invalid recorded order: {exc}",
                )
            )
            continue
        if order.status in (BrokerOrderStatus.FILLED, BrokerOrderStatus.REJECTED):
            terminal.add(order.intent_id)
    for submission in submissions.values():
        intent_id = submission.intent_id
        if intent_id in matched_intents or intent_id in terminal:
            continue
        # The claim's own session, not the reconciling run's: a claim planned for an
        # earlier session is past its close even when today's market is not (11-27: the
        # 07:33 pre-trade guard re-raised the four refused 11-24 REIT shorts).
        # A claim is permanently bound to the session it was made for: its intent's
        # planned date, or the ET date it was claimed when no intent is recorded.
        # Never the reconciling run's session.
        claim_session = (
            intents[intent_id].planned_execution_date
            if intent_id in intents
            else submission.claimed_at.astimezone(ET).date()
        )
        if _session_closed(claim_session, now):
            # After the close an intraday claim with no broker order can no longer
            # execute: the broker refused it before creating an order (11-24: the four
            # REIT shorts, "backend business error") or it never arrived. Any fill would
            # appear in the order history and the position/cash checks, so absence here
            # is not a missing fill. Before the close it still breaks after the grace.
            continue
        claimed_at = submission.claimed_at
        if now - claimed_at >= CLAIM_GRACE:
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.FILL_MISSING,
                    symbol=approved[intent_id].symbol if intent_id in approved else None,
                    detail=(
                        f"claimed intent {intent_id} is absent from broker orders after 10 minutes"
                    ),
                )
            )

    expected: dict[str, Decimal] = {}
    for position in lv.positions:
        quantity = exact_decimal(position.quantity, "ledger position quantity")
        expected[position.symbol] = expected.get(position.symbol, ZERO_DECIMAL) + quantity
    expected_cash = (
        exact_decimal(lv.cash, "ledger cash")
        - sum((fee.amount for fee in getattr(lv, "fees", ())), ZERO_DECIMAL)
        - sum((item.amount for item in getattr(lv, "financing", ())), ZERO_DECIMAL)
    )
    for symbol, quantity, cash in contributions:
        expected[symbol] = expected.get(symbol, ZERO_DECIMAL) + quantity
        expected_cash += cash

    actual: dict[str, Decimal] = {}
    for position in broker_view.positions:
        quantity = exact_decimal(position.quantity, "broker position quantity")
        actual[position.symbol] = actual.get(position.symbol, ZERO_DECIMAL) + quantity

    positions_match = True
    for symbol in sorted(set(expected) | set(actual)):
        projected = expected.get(symbol, ZERO_DECIMAL)
        observed = actual.get(symbol, ZERO_DECIMAL)
        if abs(projected - observed) > QUANTITY_TOLERANCE_DECIMAL:
            positions_match = False
            breaks.append(
                ReconBreak(
                    break_type=ReconBreakType.POSITION_MISMATCH,
                    symbol=symbol,
                    detail=f"ledger projects {projected} shares, broker reports {observed}",
                )
            )

    if abs(expected_cash - broker_view.cash) > cash_rounding_allowance(len(contributions)):
        breaks.append(
            ReconBreak(
                break_type=ReconBreakType.CASH_MISMATCH,
                symbol=None,
                detail=(
                    f"ledger projects cash {expected_cash:.6f}, "
                    f"broker reports {broker_view.cash:.6f}"
                ),
            )
        )

    breaks.sort(key=lambda b: (b.break_type.value, b.symbol or "", b.detail))
    orders_match = not any(b.break_type in _ORDER_BREAKS for b in breaks)
    recon = Reconciliation(
        positions_match=positions_match,
        orders_match=orders_match,
        unmatched_broker_orders=tuple(sorted(set(unmatched))),
        breaks=tuple(breaks),
        broker_snapshot_sha256=broker_sha,
        ledger_snapshot_sha256=ledger_sha,
    )
    return recon, expected_cash, len(contributions)


def fee_cap(notional: object) -> Decimal:
    """Most a single fill may be charged before the shortfall counts as a cash break."""

    notional_decimal = exact_decimal(notional, "notional")
    return max(FEE_CAP_FLOOR, FEE_CAP_RATE * abs(notional_decimal))


def infer_fee(
    ledger_view: LedgerView,
    broker_view: BrokerView,
    now: datetime,
    *,
    run: RunStamp | None = None,
    session_scope: bool = False,
) -> FeeRecord | None:
    """A fee explaining the cash shortfall, or None when cash must stay a break.

    Paper order rows report no fees, so the only evidence is the cash delta. A fee is
    inferred only when cash is the sole break, broker cash is *below* the projection,
    newly filled orders exist with no recorded fee, and the shortfall is within those
    fills' combined cap. An order that already carries a fee counts again only when its
    cumulative fill has grown past the ledger's stored fill, capped on the newly filled
    notional. Anything else (cash above projection, a position or order break, a
    shortfall with no new fill, or one larger than the cap) stays a break.

    The returned record's ``covers`` bind each order to the cumulative fill
    watermark the fee pays, so the ledger stores a further fee on the same order
    as a distinct event instead of conflicting on the first one.
    """

    recon, expected_cash, fill_count = _reconcile(
        ledger_view, broker_view, now, run=run, session_scope=session_scope
    )
    if recon.clean or recon.unmatched_broker_orders:
        return None
    if {b.break_type for b in recon.breaks} != {ReconBreakType.CASH_MISMATCH}:
        return None
    shortfall = expected_cash - broker_view.cash
    if shortfall <= cash_rounding_allowance(fill_count):
        return None
    charged = {o for fee in getattr(ledger_view, "fees", ()) for o in fee.broker_order_ids}
    intents = {intent.intent_id for intent in ledger_view.intents}
    costed = {fill.broker_order_id: fill for fill in ledger_view.fills}
    fresh: list[FeeCover] = []
    cap = ZERO_DECIMAL
    for order in broker_view.orders:
        if not (
            order.broker_order_id
            and order.intent_id in intents
            and order.filled_quantity
            and order.average_fill_price
        ):
            continue
        filled = exact_decimal(order.filled_quantity, "filled_quantity")
        price = exact_decimal(order.average_fill_price, "average_fill_price")
        notional = filled * price
        cover = FeeCover(
            broker_order_id=str(order.broker_order_id),
            cumulative_quantity=filled,
            cumulative_notional=notional,
        )
        if order.broker_order_id in charged:
            prior = costed.get(order.broker_order_id)
            if prior is None or filled <= prior.cumulative_quantity + QUANTITY_TOLERANCE_DECIMAL:
                continue
            notional = max(notional - prior.cumulative_notional, ZERO_DECIMAL)
        fresh.append(cover)
        cap += fee_cap(notional)
    if not fresh or shortfall > cap:
        return None
    return FeeRecord(
        broker_order_ids=tuple(cover.broker_order_id for cover in fresh),
        amount=shortfall,
        observed_at=broker_view.observed_at,
        covers=tuple(fresh),
    )


def short_notional(broker_view: BrokerView) -> Decimal:
    """Gross market value of the short positions the broker reports."""

    return sum(
        (
            abs(exact_decimal(p.quantity, "position quantity"))
            * exact_decimal(p.market_price, "position market price")
            for p in broker_view.positions
            if p.quantity < 0
        ),
        ZERO_DECIMAL,
    )


def financing_cap(notional: object, days: int) -> Decimal:
    """Most non-trade cash movement accepted over ``days`` on ``notional`` short."""

    notional_decimal = exact_decimal(notional, "short notional")
    return FINANCING_FLOOR + notional_decimal * FINANCING_RATE_CAP * days / Decimal(365)


def _last_cash_event(ledger_view: LedgerView) -> datetime:
    stamps = [ledger_view.snapshot_at]
    stamps += [fill.observed_at for fill in ledger_view.fills]
    stamps += [fee.observed_at for fee in getattr(ledger_view, "fees", ())]
    stamps += [item.observed_at for item in getattr(ledger_view, "financing", ())]
    return max(stamps)


def infer_financing(
    ledger_view: LedgerView,
    broker_view: BrokerView,
    now: datetime,
    *,
    run: RunStamp | None = None,
    session_scope: bool = False,
) -> FinancingRecord | None:
    """A non-trade cash adjustment explaining the cash break, or None (stays a break).

    Inferred only when cash is the sole break, no broker order shows a fill beyond the
    ledger's stored fill (trade costs are ``infer_fee``'s), no adjustment is recorded
    for today's ET date yet, and the delta (either sign: charges and credits) is within
    ``financing_cap`` for the short notional and the calendar days since the last
    recorded cash event. Anything else stays a cash break (fail closed).
    """

    recon, expected_cash, fill_count = _reconcile(
        ledger_view, broker_view, now, run=run, session_scope=session_scope
    )
    if recon.clean or recon.unmatched_broker_orders:
        return None
    if {b.break_type for b in recon.breaks} != {ReconBreakType.CASH_MISMATCH}:
        return None
    stored = {fill.broker_order_id: fill for fill in ledger_view.fills}
    for order in broker_view.orders:
        if not order.filled_quantity:
            continue
        prior = stored.get(order.broker_order_id or "")
        filled = exact_decimal(order.filled_quantity, "filled_quantity")
        if prior is None or filled > prior.cumulative_quantity + QUANTITY_TOLERANCE_DECIMAL:
            return None
    today = now.astimezone(ET).date()
    if any(item.as_of == today for item in getattr(ledger_view, "financing", ())):
        return None
    delta = expected_cash - broker_view.cash
    if abs(delta) <= cash_rounding_allowance(fill_count):
        return None
    anchor = _last_cash_event(ledger_view).astimezone(ET).date()
    days = max(1, (today - anchor).days)
    notional = short_notional(broker_view)
    if abs(delta) > financing_cap(notional, days):
        return None
    return FinancingRecord(
        as_of=today,
        amount=delta,
        observed_at=broker_view.observed_at,
        short_notional=notional,
        days=days,
    )


def apply_financing(
    ledger: LedgerStore,
    view: LedgerView,
    broker_view: BrokerView,
    now: datetime,
    *,
    run: RunStamp | None = None,
    session_scope: bool = False,
) -> LedgerView | None:
    """Record an inferred financing adjustment; the refreshed view, or None if none.

    A conflicting adjustment already recorded for the date keeps the break.
    """

    financing = infer_financing(view, broker_view, now, run=run, session_scope=session_scope)
    if financing is None:
        return None
    try:
        ledger.record_financing(financing)
    except LedgerConflictError:
        return None
    return ledger.view()


def record_observation(
    ledger: LedgerStore, run: RunStamp, snapshot: BrokerView, recon: Reconciliation
) -> None:
    ledger.record_snapshot(
        positions=snapshot.positions,
        cash=snapshot.cash,
        observed_at=snapshot.observed_at,
        run_id=run.run_id,
    )
    payload = {
        "run_id": run.run_id,
        "broker": record_to_json(
            BrokerResults(results=snapshot.orders), ArtifactType.BROKER_RESULTS
        ),
        "reconciliation": record_to_json(recon, ArtifactType.RECONCILIATION),
    }
    ledger.record_event(
        event_id=f"broker-observation:{content_hash(payload)}:{snapshot.observed_at.isoformat()}",
        kind="broker_observations",
        intent_id=None,
        payload=payload,
        occurred_at=snapshot.observed_at,
    )
    if recon.orders_match:
        for order in snapshot.orders:
            ledger.record_broker_order(order, observed_at=snapshot.observed_at)
            if order.filled_quantity is not None:
                ledger.record_fill(
                    FillRecord(
                        order.broker_order_id,
                        order.intent_id,
                        order.filled_quantity,
                        exact_decimal(order.filled_quantity, "filled_quantity")
                        * exact_decimal(order.average_fill_price, "average_fill_price"),
                        snapshot.observed_at,
                    )
                )
            if order.raw_metadata["order_state"] == "cancelled":
                ledger.record_event(
                    event_id=f"broker-cancel:{order.broker_order_id}:{snapshot.observed_at.isoformat()}",
                    kind="cancels",
                    intent_id=order.intent_id,
                    payload={"phase": "broker_observed", "broker_order_id": order.broker_order_id},
                    occurred_at=snapshot.observed_at,
                )


class LedgerReconciler:
    """Account-first reconciliation with durable direct-broker observations."""

    def __init__(
        self,
        ledger: LedgerStore,
        *,
        account: PaperAccountContext,
        now: Callable[[], datetime],
        sync: Callable[[RunStamp], None] | None = None,
        session_scope: bool = False,
    ) -> None:
        """``session_scope`` is for the end-of-day job, whose synthetic run id owns no
        claims: it matches broker orders to claims from any run of the session."""

        if not callable(getattr(ledger, "view", None)):
            raise TypeError("ledger must expose view()")
        if not isinstance(account, PaperAccountContext):
            raise TypeError("account must be a PaperAccountContext")
        if not callable(now):
            raise TypeError("now must be callable")
        if sync is not None and not callable(sync):
            raise TypeError("sync must be callable or None")
        self._ledger = ledger
        self._account = account
        self._now = now
        self._sync = sync
        self._session_scope = bool(session_scope)

    def reconcile(self, *, run: RunStamp, broker: Any) -> Reconciliation:
        if not isinstance(run, RunStamp):
            raise TypeError("run must be a RunStamp")
        broker_account = broker.account()
        if broker_account != self._account:
            raise ValueError("broker account does not match the expected paper account")
        if self._sync is not None:
            self._sync(run)
        view = self._ledger.view()
        if view.account != self._account:
            raise ValueError("ledger account does not match the expected paper account")
        observed_at = self._now()
        broker_view = BrokerView(
            account=broker_account,
            positions=broker.positions(),
            orders=broker.orders(run.cycle_date),
            cash=broker.cash(),
            observed_at=observed_at,
        )
        scope = self._session_scope
        recon = reconcile_views(view, broker_view, observed_at, run=run, session_scope=scope)
        fee = infer_fee(view, broker_view, observed_at, run=run, session_scope=scope)
        if fee is not None:
            charged = set(fee.broker_order_ids)
            paid = {o.intent_id for o in broker_view.orders if o.broker_order_id in charged}
            already = {o for f in getattr(view, "fees", ()) for o in f.broker_order_ids}
            try:
                self._ledger.record_fee(fee, intent_ids=tuple(sorted(paid)))
            except LedgerConflictError:
                # The ledger keeps one fee event per covered fill: a further fee it
                # still rejects (the same fill re-charged, or a conflicting event)
                # stays a cash break (fail closed). A conflict on an order with no
                # recorded fee is still an error.
                if not charged & already:
                    raise
            else:
                view = self._ledger.view()
                recon = reconcile_views(
                    view, broker_view, observed_at, run=run, session_scope=scope
                )
        refreshed = apply_financing(
            self._ledger, view, broker_view, observed_at, run=run, session_scope=scope
        )
        if refreshed is not None:
            view = refreshed
            recon = reconcile_views(view, broker_view, observed_at, run=run, session_scope=scope)
        record_observation(self._ledger, run, broker_view, recon)
        return recon


__all__ = [
    "CENT_ROUNDING_BASE",
    "CENT_ROUNDING_PER_FILL",
    "CLAIM_GRACE",
    "FEE_CAP_FLOOR",
    "FEE_CAP_RATE",
    "FINANCING_FLOOR",
    "FINANCING_RATE_CAP",
    "BrokerView",
    "LedgerReconciler",
    "apply_financing",
    "cash_rounding_allowance",
    "fee_cap",
    "financing_cap",
    "infer_fee",
    "infer_financing",
    "reconcile_views",
    "short_notional",
]
