"""MoomooBrokerReader tests against a scripted tool session; no network.

Fixtures copy the wire shapes observed against the live Moomoo MCP server on
2026-11-19 (competition account 1234567). Position rows and non-filled order
status codes were not observable that day; the tests pin that they fail closed.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from foundry.broker.mcp import McpSession
from foundry.broker.reader import (
    ACCOUNT_TOOL,
    CASH_TOOL,
    ORDER_HISTORY_TOOL,
    POSITION_TOOL,
    UNMATCHED_REMARK_SENTINEL,
    AccountMismatchError,
    BrokerProtocolError,
    MoomooBrokerReader,
    validate_broker_order,
)
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus
from foundry.ops.interfaces import BrokerReader

EXPECTED = PaperAccountContext(acc_id="1234567", market=100, verified_paper=True)
SESSION = date(2026, 11, 17)
RECEIVED = datetime(2026, 11, 19, 8, 0, tzinfo=UTC)
#: 2026-11-17 10:45:19 ET, as Moomoo sends it (microseconds, string).
CREATED = "1794930319000000"


class FakeSession:
    def __init__(self, **responses: Any) -> None:
        self.responses = {
            name: list(value) if type(value) is list else value for name, value in responses.items()
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        value = self.responses[name]
        if type(value) is list:
            value = value.pop(0)
        if callable(value):
            return value(arguments)
        return value


def _ok(data: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"ret_code": 0, "ret_msg": "success", "data": data, **extra}


def _account(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "account_id": EXPECTED.acc_id,
        "account_title": "Moomoo x Qoder AI Paper Trading Agent Challenge",
        "account_type": 2,
        "broker_id": 0,
        "intra_account_id": 0,
        "market_id": 100,
    }
    row.update(overrides)
    return row


def _ordinary_paper() -> dict[str, Any]:
    return _account(
        account_id="7654321", account_title="US Margin Account [Paper Trading]", account_type=1
    )


def _accounts(*rows: dict[str, Any]) -> dict[str, Any]:
    return _ok({"accounts": list(rows)})


def _positions(*rows: dict[str, Any]) -> dict[str, Any]:
    return _ok({"positions": list(rows)})


def _cash(balance: str = "99997.651") -> dict[str, Any]:
    return _ok(
        {
            "balance": balance,
            "hold": "0",
            "long_mv": "0",
            "max_power_long": "199995.302",
            "mv": "0",
            "realized_profit": None,
            "short_mv": "0",
            "total_asset": balance,
            "unrealized_profit": None,
        }
    )


def _orders(*rows: dict[str, Any], has_more: bool = False, next_key: str = "0") -> dict[str, Any]:
    return _ok({"orders": list(rows)}, pagination={"has_more": has_more, "next_key": next_key})


def _order(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "aux_price": None,
        "avg_fill_price": "351.994",
        "create_time": CREATED,
        "cum_qty": "1",
        "market": 2,
        "order_id": "1000039",
        "order_trade_time_type": 1,
        "order_type": 3,
        "price": "422.34",
        "qty": "1",
        "side": 1,
        "status": 4,
        "stock_name": "Apple",
        "symbol": "AAPL",
        "text": "intent_abc",
        "time_in_force": 0,
        "update_time": CREATED,
    }
    row.update(overrides)
    return row


def _reader(session: FakeSession) -> MoomooBrokerReader:
    return MoomooBrokerReader(session, EXPECTED, clock=lambda: RECEIVED)


def test_reader_satisfies_the_broker_reader_protocol() -> None:
    assert isinstance(_reader(FakeSession()), BrokerReader)


def test_account_selects_the_competition_account_among_ordinary_paper_accounts() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(
            _account(account_id="36657", market_id=1, account_type=1),
            _ordinary_paper(),
            _account(),
        )
    )
    assert _reader(session).account() == EXPECTED
    assert session.calls == [(ACCOUNT_TOOL, {})]


@pytest.mark.parametrize(
    "payload",
    [
        _accounts(),
        _accounts(_ordinary_paper()),
        _accounts(_account(), _account()),
        _accounts(_account(market_id=1)),
        _accounts(_account(account_type=1)),
    ],
)
def test_account_mismatch_or_ambiguity_is_fatal(payload: dict[str, Any]) -> None:
    with pytest.raises(AccountMismatchError):
        _reader(FakeSession(sim_trade_account_list=payload)).account()


def test_ordinary_paper_account_is_refused_even_when_configured() -> None:
    reader = MoomooBrokerReader(
        FakeSession(sim_trade_account_list=_accounts(_ordinary_paper(), _account())),
        replace(EXPECTED, acc_id="7654321"),
        clock=lambda: RECEIVED,
    )
    with pytest.raises(AccountMismatchError, match="competition"):
        reader.account()


@pytest.mark.parametrize(
    "payload",
    [
        {"ret_code": -11, "ret_msg": "rate limit exceeded"},
        {"ret_msg": "success", "data": {"accounts": []}},
        {"ret_code": 0, "ret_msg": "success"},
        _ok({"accounts": "nope"}),
        _ok({"accounts": [_account(account_id=1234567)]}),
        _ok({"accounts": [_account(market_id="100")]}),
    ],
)
def test_malformed_account_list_fails_closed(payload: dict[str, Any]) -> None:
    with pytest.raises((BrokerProtocolError, AccountMismatchError)):
        _reader(FakeSession(sim_trade_account_list=payload)).account()


def test_positions_check_the_account_first_and_send_the_scope() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()), sim_trade_position_list=_positions()
    )
    assert _reader(session).positions() == ()
    assert session.calls == [
        (ACCOUNT_TOOL, {}),
        (POSITION_TOOL, {"acc_id": EXPECTED.acc_id, "market": 100}),
    ]


def test_unverified_position_row_shape_fails_closed_and_names_its_keys() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_position_list=_positions({"code": "US.AAPL", "position": "2"}),
    )
    with pytest.raises(BrokerProtocolError, match=r"not yet verified.*code"):
        _reader(session).positions()


def test_cash_reads_the_balance_with_only_the_account_id() -> None:
    session = FakeSession(sim_trade_account_list=_accounts(_account()), sim_trade_cash_info=_cash())
    assert _reader(session).cash() == pytest.approx(99997.651)
    assert session.calls[-1] == (CASH_TOOL, {"acc_id": EXPECTED.acc_id})


@pytest.mark.parametrize(
    "payload",
    [
        _cash(balance="1e5"),
        _cash(balance="NaN"),
        _cash(balance=""),
        _ok({"total_asset": "10"}),
        {"ret_code": 1, "ret_msg": "account not found"},
    ],
)
def test_malformed_cash_responses_fail_closed(payload: dict[str, Any]) -> None:
    session = FakeSession(sim_trade_account_list=_accounts(_account()), sim_trade_cash_info=payload)
    with pytest.raises(BrokerProtocolError):
        _reader(session).cash()


@pytest.mark.parametrize("method", ["positions", "cash", "orders"])
def test_account_mismatch_stops_before_any_scoped_tool(method: str) -> None:
    session = FakeSession(sim_trade_account_list=_accounts(_ordinary_paper()))
    reader = _reader(session)
    with pytest.raises(AccountMismatchError):
        if method == "orders":
            reader.orders(SESSION)
        else:
            getattr(reader, method)()
    assert [name for name, _ in session.calls] == [ACCOUNT_TOOL]


def test_orders_map_the_observed_filled_order_and_its_session_window() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order()),
    )
    (result,) = _reader(session).orders(SESSION)
    assert result.intent_id == "intent_abc"
    assert result.status is BrokerOrderStatus.FILLED
    assert result.broker_order_id == "1000039"
    assert result.filled_quantity == 1.0 and result.average_fill_price == pytest.approx(351.994)
    assert result.raw_metadata["side"] == "BUY"
    assert result.raw_metadata["symbol"] == "AAPL"
    validate_broker_order(result)
    _, arguments = session.calls[-1]
    assert arguments["acc_id"] == EXPECTED.acc_id and arguments["market"] == 100
    # The ET session day, in microseconds: [00:00 ET, next 00:00 ET).
    assert arguments["time_begin"] == 1794891600000000
    assert arguments["time_end"] == 1794978000000000
    assert "next_key" not in arguments


def test_orders_outside_the_session_are_dropped() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order()),
    )
    assert _reader(session).orders(date(2026, 11, 18)) == ()


def test_orders_follow_pagination_and_refuse_repeats() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=[
            _orders(_order(), has_more=True, next_key="k2"),
            _orders(_order(order_id="1000069", side=2, text="intent_def")),
        ],
    )
    results = _reader(session).orders(SESSION)
    assert [r.broker_order_id for r in results] == ["1000039", "1000069"]
    assert session.calls[-1][1]["next_key"] == "k2"
    repeat = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=[
            _orders(_order(), has_more=True, next_key="k2"),
            _orders(_order()),
        ],
    )
    with pytest.raises(BrokerProtocolError, match="repeat"):
        _reader(repeat).orders(SESSION)


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": 3, "cum_qty": "2"},  # overfill under an unverified code
        {"status": 6, "avg_fill_price": None},  # full fill under an unverified code needs a price
        {"status": 9, "qty": "3", "cum_qty": "1", "avg_fill_price": None},  # partial needs a price
        {"status": 9, "cum_qty": "1", "avg_fill_price": "0"},  # a fill price must be positive
        {"status": 9, "qty": "0", "cum_qty": "0"},
        {"status": 9, "symbol": "aapl"},
        {"status": 9, "create_time": "yesterday"},
        {"status": 9, "text": "intent\nabc"},
    ],
)
def test_malformed_rows_with_unverified_status_codes_still_fail_closed(
    overrides: dict[str, Any],
) -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order(**overrides)),
    )
    with pytest.raises(BrokerProtocolError):
        _reader(session).orders(SESSION)


@pytest.mark.parametrize(
    ("overrides", "state", "status", "filled", "average"),
    [
        # Unverified codes are classified from qty, cum_qty and the fill price alone.
        (
            {"status": 3, "qty": "1", "cum_qty": "1"},
            "filled",
            BrokerOrderStatus.FILLED,
            1.0,
            351.994,
        ),
        (
            {"status": 3, "qty": "3", "cum_qty": "1"},
            "partial",
            BrokerOrderStatus.ACCEPTED,
            1.0,
            351.994,
        ),
        (
            {"status": 9, "qty": "3", "cum_qty": "2"},
            "partial",
            BrokerOrderStatus.ACCEPTED,
            2.0,
            351.994,
        ),
        (
            {"status": 6, "qty": "3", "cum_qty": "0", "avg_fill_price": "0"},
            "unknown",
            BrokerOrderStatus.UNCERTAIN,
            None,
            None,
        ),
    ],
)
def test_unverified_status_codes_are_classified_from_the_economics(
    overrides: dict[str, Any],
    state: str,
    status: BrokerOrderStatus,
    filled: float | None,
    average: float | None,
) -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order(**overrides)),
    )
    (result,) = _reader(session).orders(SESSION)
    assert result.raw_metadata["order_state"] == state
    assert result.status is status
    assert (result.filled_quantity, result.average_fill_price) == (filled, average)
    assert result.raw_metadata["status_code"] == overrides["status"]
    assert validate_broker_order(result) is result


def test_validate_bounds_partial_and_unknown_fills() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(
            _order(status=9, qty="3", cum_qty="1"),
            _order(order_id="1000040", status=9, qty="3", cum_qty="0", avg_fill_price="0"),
        ),
    )
    partial, unknown = _reader(session).orders(SESSION)
    with pytest.raises(ValueError, match="partial order"):
        validate_broker_order(replace(partial, filled_quantity=3.0))
    with pytest.raises(ValueError, match="unknown-status"):
        validate_broker_order(replace(unknown, filled_quantity=1.0, average_fill_price=300.0))


def test_blank_text_is_never_matched_to_an_intent() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order(text="")),
    )
    assert _reader(session).orders(SESSION)[0].intent_id == UNMATCHED_REMARK_SENTINEL


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "4"},
        {"side": 3},
        {"qty": "0"},
        {"qty": "-1"},
        {"cum_qty": "2"},
        {"cum_qty": "0"},  # status 4 claims a full fill
        {"avg_fill_price": None},
        {"create_time": "yesterday"},
        {"text": "intent\nabc"},
        {"symbol": "aapl"},
        {"order_id": ""},
    ],
)
def test_malformed_order_rows_fail_closed(overrides: dict[str, Any]) -> None:
    row = _order(**overrides)
    if "avg_fill_price" not in overrides and overrides.get("cum_qty") == "0":
        row["avg_fill_price"] = None
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(row),
    )
    with pytest.raises(BrokerProtocolError):
        _reader(session).orders(SESSION)


def test_orders_requires_a_plain_date_before_any_call() -> None:
    session = FakeSession(sim_trade_account_list=_accounts(_account()))
    with pytest.raises(TypeError):
        _reader(session).orders(datetime(2026, 11, 17, 10, tzinfo=UTC))
    assert session.calls == []


def test_validate_broker_order_rejects_tampered_metadata() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order()),
    )
    result = _reader(session).orders(SESSION)[0]
    bad_metadata = [
        {**result.raw_metadata, "side": "buy"},
        {**result.raw_metadata, "symbol": ""},
        {**result.raw_metadata, "order_quantity": True},
        {**result.raw_metadata, "order_state": "pending"},
        {**result.raw_metadata, "intent_id": "intent_other"},
        {key: value for key, value in result.raw_metadata.items() if key != "symbol"},
        [],
    ]
    for metadata in bad_metadata:
        with pytest.raises(ValueError):
            validate_broker_order(replace(result, raw_metadata=metadata))
    with pytest.raises(ValueError):
        validate_broker_order(replace(result, status="ACCEPTED"))
    with pytest.raises(ValueError):
        validate_broker_order(object())


def _token_file(tmp_path: Path) -> Path:
    path = tmp_path / "moomoo_read.json"
    path.write_text(
        json.dumps(
            {
                "client_id": "client-1",
                "token_endpoint": "https://webapi.moomoo.com/oauth2/token",
                "access_token": "access-1",
                "token_type": "Bearer",
                "scope": "quote:read trade:read accid:283726816558097095",
                "refresh_token": "refresh-1",
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


def test_reader_over_a_real_mcp_session_uses_only_allowlisted_tools(
    tmp_path: Path,
) -> None:
    methods: list[str] = []
    requested: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            methods.append(method)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"serverInfo": {"name": "fake"}},
                },
            )
        if method == "notifications/initialized":
            methods.append(method)
            return httpx.Response(202)
        name = body["params"]["name"]
        requested.append((name, body["params"]["arguments"]))
        if name == ACCOUNT_TOOL:
            payload: dict[str, Any] = _accounts(_account())
        elif name == POSITION_TOOL:
            payload = _positions()
        elif name == CASH_TOOL:
            payload = _cash("1000")
        else:
            payload = _orders(_order())
        # Moomoo returns tool output as one JSON text item, as observed live.
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )

    with McpSession(
        _token_file(tmp_path),
        transport=httpx.MockTransport(handler),
        clock=lambda: RECEIVED,
    ) as session:
        reader = MoomooBrokerReader(session, EXPECTED, clock=lambda: RECEIVED)
        assert reader.account() == EXPECTED
        assert reader.positions() == ()
        assert reader.cash() == 1000.0
        assert reader.orders(SESSION)[0].intent_id == "intent_abc"

    assert {name for name, _ in requested} == {
        ACCOUNT_TOOL,
        POSITION_TOOL,
        CASH_TOOL,
        ORDER_HISTORY_TOOL,
    }
    assert methods == ["initialize", "notifications/initialized"]


def _position(**overrides: Any) -> dict[str, Any]:
    """The row observed on the Spike-1 paper fill, 2026-11-19."""

    row: dict[str, Any] = {
        "buy_avg_price": "348.57",
        "cost_price": "348.57",
        "cur_price": "348.51",
        "market": 100,
        "mv": "697.02",
        "profit": "-0.12",
        "pstn_id": "725989",
        "pstn_type": 0,
        "qty": "2",
        "qty_avbl": "2",
        "stock_name": "Apple",
        "symbol": "AAPL",
    }
    row.update(overrides)
    return row


def test_observed_long_position_row_maps_to_a_broker_position() -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_position_list=_positions(_position()),
    )
    (position,) = _reader(session).positions()
    assert (position.symbol, position.quantity, position.market_price) == ("AAPL", 2.0, 348.51)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"pstn_type": 2}, "not yet verified"),
        ({"pstn_type": 1}, "disagrees"),
        ({"mv": "900.00"}, "disagrees"),
        ({"qty": "two"}, "qty"),
        ({"cur_price": "-1"}, "cur_price"),
    ],
)
def test_unverified_or_inconsistent_position_rows_fail_closed(
    overrides: dict[str, Any], match: str
) -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_position_list=_positions(_position(**overrides)),
    )
    with pytest.raises(BrokerProtocolError, match=match):
        _reader(session).positions()


@pytest.mark.parametrize(
    ("overrides", "state", "filled", "average"),
    [
        # Spike-2 observations, 2026-11-19.
        ({"status": 2, "cum_qty": "0", "avg_fill_price": "95.779"}, "working", None, None),
        ({"status": 2, "cum_qty": "0", "avg_fill_price": "0"}, "working", None, None),
        ({"status": 5, "cum_qty": "0", "avg_fill_price": None}, "cancelled", None, None),
        ({"status": 4, "cum_qty": "1", "avg_fill_price": "351.994"}, "filled", 1.0, 351.994),
    ],
)
def test_observed_status_codes_map(
    overrides: dict[str, Any], state: str, filled: float | None, average: float | None
) -> None:
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_history_order_list=_orders(_order(**overrides)),
    )
    (result,) = _reader(session).orders(SESSION)
    assert result.raw_metadata["order_state"] == state
    assert (result.filled_quantity, result.average_fill_price) == (filled, average)


def test_observed_short_row_maps_negative_and_closed_rows_are_skipped() -> None:
    short = _position(symbol="KO", qty="-11", cur_price="95.77", mv="-1053.47", pstn_type=1)
    closed = _position(symbol="MSFT", qty="0", cur_price="0", mv="0", pstn_type=0)
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()),
        sim_trade_position_list=_positions(_position(), short, closed),
    )
    positions = {p.symbol: p.quantity for p in _reader(session).positions()}
    assert positions == {"AAPL": 2.0, "KO": -11.0}


def test_cash_is_economic_cash_not_the_margin_reduced_balance() -> None:
    # Spike-2 with the KO short open: balance excluded 60% of the short as margin.
    open_short = {
        "balance": "98666.538",
        "long_mv": "699.89",
        "short_mv": "-1053.47",
        "total_asset": "99998.51",
    }
    session = FakeSession(
        sim_trade_account_list=_accounts(_account()), sim_trade_cash_info=_ok(open_short)
    )
    assert _reader(session).cash() == pytest.approx(100352.09)
