from __future__ import annotations

import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from foundry.artifacts.records import ApprovedList, ApprovedOrder
from foundry.cloud.execution_contract import (
    CANCEL_TOOL,
    PLACE_TOOL,
    PaperAccountContext,
    build_instructions,
)
from foundry.cloud.execution_store import ExecutionStore
from foundry.cloud.gate_confirm import Confirmation, OrderConfirmGate, UnlimitedLimiter
from foundry.core.enums import OrderSide
from foundry.domain.order import PaperOrder
from foundry.domain.risk import RiskDecision

NOW = datetime(2026, 11, 17, 14, 30, tzinfo=UTC)
ACCOUNT = PaperAccountContext(acc_id="verified-paper-test", market=100, verified_paper=True)


def _approved(intent_id: str, symbol: str, side: OrderSide, qty: float, price: float):
    return ApprovedOrder(
        order=PaperOrder(
            intent_id=intent_id,
            strategy_id="strat_1",
            symbol=symbol,
            side=side,
            quantity=qty,
            reference_price=price,
            remark=intent_id,
        ),
        planned_qty=qty,
        auditor_verdict="approve",
        engine=RiskDecision(intent_id=intent_id, allowed=True, checks=(), blocked_reason=None),
    )


APPROVED = ApprovedList(
    orders=(
        _approved("intent_buy", "AAPL", OrderSide.BUY, 10, 200.0),
        _approved("intent_trim", "MSFT", OrderSide.SELL, 5, 400.0),
    )
)
PLACE_ARGS = {
    "acc_id": ACCOUNT.acc_id,
    "market": 100,
    "symbol": "US.AAPL",
    "order_side": 1,
    "order_type": 1,
    "qty": "10",
    "price": "200",
    "order_trade_time_type": 1,
    "text": "intent_buy",
}
TRIM_ARGS = {
    **PLACE_ARGS,
    "symbol": "US.MSFT",
    "order_side": 2,
    "qty": "5",
    "price": "400",
    "text": "intent_trim",
}


class CountingLimiter:
    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason
        self.calls: list[datetime] = []

    def acquire(self, now: datetime) -> str | None:
        self.calls.append(now)
        return self.reason


@pytest.fixture
def make_gate(tmp_path):
    def make(**overrides):
        options = {
            "account": ACCOUNT,
            "run_id": "run-1",
            "state_path": tmp_path / "execution.sqlite",
            "reduce_only_intents": frozenset({"intent_trim"}),
            "kill_switch_active": lambda: False,
            "limiter": UnlimitedLimiter(),
            "allow_unlimited_limiter": True,
            "now": lambda: NOW,
        }
        approved = overrides.pop("approved", APPROVED)
        options.update(overrides)
        return OrderConfirmGate(approved, **options)

    return make


def tool_event(tool: str, args: Any, event_id: str = "evt_1") -> dict[str, Any]:
    return {
        "id": event_id,
        "type": "agent.mcp_tool_use",
        "name": tool,
        "mcp_server_name": "moomoo",
        "input": args,
        "evaluated_permission": "ask",
    }


def place(event_id: str = "evt_1", **overrides: Any) -> dict[str, Any]:
    return tool_event(PLACE_TOOL, {**PLACE_ARGS, **overrides}, event_id)


def cancel(order_id: Any = "B123", **overrides: Any) -> dict[str, Any]:
    return tool_event(
        CANCEL_TOOL,
        {
            "acc_id": ACCOUNT.acc_id,
            "market": 100,
            "order_id": order_id,
            **overrides,
        },
    )


def test_deterministic_frozen_broker_ready_instructions(make_gate):
    gate = make_gate()
    assert gate.broker_ready_arguments() == [PLACE_ARGS, TRIM_ARGS]
    assert gate.instructions == build_instructions(APPROVED, ACCOUNT).instructions
    assert [i.order_side for i in gate.instructions] == [1, 2]
    assert all(type(i.order_type) is int and i.order_type == 1 for i in gate.instructions)
    with pytest.raises(FrozenInstanceError):
        gate.instructions[0].price = "201"
    payload = gate.broker_ready_arguments()
    payload[0]["qty"] = "999"
    assert gate.broker_ready_arguments()[0] == PLACE_ARGS
    assert gate.decide(tool_event(PLACE_TOOL, gate.broker_ready_arguments()[1])).allow


def test_exact_match_allowed_once_and_durable_before_return(make_gate, tmp_path):
    limiter = CountingLimiter()
    gate = make_gate(limiter=limiter)
    first = gate.decide(place())
    assert first == Confirmation(
        allow=True,
        deny_message="",
        intent_id="intent_buy",
        reason="matched",
        event_id="evt_1",
        tool=PLACE_TOOL,
    )
    with sqlite3.connect(tmp_path / "execution.sqlite") as db:
        assert db.execute(
            "SELECT run_id, acc_id, market, intent_id, broker_order_id FROM execution_claims"
        ).fetchall() == [("run-1", ACCOUNT.acc_id, 100, "intent_buy", None)]
    second = gate.decide(place("evt_2"))
    assert (second.allow, second.reason) == (False, "already_submitted")
    assert limiter.calls == [NOW]
    assert gate.decisions == [first, second]
    assert gate.submitted_intents == frozenset({"intent_buy"})
    assert isinstance(gate.submitted_intents, frozenset)


@pytest.mark.parametrize("loss", ["missing", "truncated", "replaced"])
def test_execution_state_loss_before_first_sync_refuses_recreation(make_gate, tmp_path, loss):
    from foundry.core.errors import PersistenceError

    gate = make_gate()
    assert gate.decide(place()).allow
    path = tmp_path / "execution.sqlite"
    if loss == "missing":
        path.rename(tmp_path / "held.sqlite")
    elif loss == "truncated":
        path.write_bytes(b"")
    else:
        other = tmp_path / "other.sqlite"
        make_gate(state_path=other)
        path.write_bytes(other.read_bytes())
    with pytest.raises(PersistenceError):
        make_gate()
    with pytest.raises(PersistenceError):
        gate.decide(place("retry"))


def test_cancel_audit_failure_retains_one_shot_claim(make_gate, monkeypatch):
    gate = make_gate()
    gate.decide(place())
    gate.register_broker_order("intent_buy", "B123")
    gate.authorize_cancellation("B123")

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("audit unavailable")

    monkeypatch.setattr(gate._store, "record_confirmation", unavailable)
    assert not gate.decide(cancel()).allow
    reopened = make_gate()
    reopened.authorize_cancellation("B123")
    assert reopened.decide(cancel()).reason == "cancel_already_claimed"


def test_claim_timestamp_and_confirmation_audit_are_durable(make_gate, tmp_path):
    gate = make_gate()
    assert gate.decide(place()).allow
    assert not gate.decide(place("duplicate")).allow
    path = tmp_path / "execution.sqlite"
    (claim,) = ExecutionStore.read_claims(path, account=ACCOUNT)
    assert claim.claimed_at == NOW and claim.intent_id == "intent_buy"
    rows = ExecutionStore.read_confirmations(path, account=ACCOUNT)
    assert [r["body"]["allow"] for r in rows] == [True, False]
    assert [r["body"]["reason"] for r in rows] == ["matched", "already_submitted"]
    assert all(datetime.fromisoformat(r["decided_at"]) == NOW for r in rows)


def test_confirmation_audit_failure_cannot_allow_or_release_claim(make_gate, monkeypatch):
    gate = make_gate()

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("audit disk unavailable")

    monkeypatch.setattr(gate._store, "record_confirmation", unavailable)
    result = gate.decide(place())
    assert not result.allow and result.reason == "storage_error"
    assert gate.submitted_intents == frozenset({"intent_buy"})
    assert make_gate().decide(place()).reason == "already_submitted"


def test_claim_reader_refuses_unknown_legacy_time_and_wrong_account(make_gate, tmp_path):
    gate = make_gate()
    gate.decide(place())
    path = tmp_path / "execution.sqlite"
    with pytest.raises(ValueError, match="account binding"):
        ExecutionStore.read_claims(path, account=replace(ACCOUNT, acc_id="another-paper"))
    with sqlite3.connect(path) as db:
        db.execute("UPDATE execution_claims SET claimed_at = NULL")
    with pytest.raises(ValueError, match="no timestamp"):
        ExecutionStore.read_claims(path, account=ACCOUNT)
    assert make_gate().decide(place()).reason == "already_submitted"


def test_restart_unknown_outcome_and_new_run_never_replay(make_gate):
    assert make_gate().decide(place()).allow
    # No result arrived. Both reconstruction and a new run ID must retain the claim.
    assert make_gate().decide(place()).reason == "already_submitted"
    assert make_gate(run_id="run-2").decide(place()).reason == "already_submitted"


def test_simultaneous_gates_claim_once_and_consume_one_slot(make_gate):
    limiter = CountingLimiter()
    gates = [make_gate(limiter=limiter), make_gate(limiter=limiter)]
    barrier = Barrier(2)

    def attempt(gate):
        barrier.wait(timeout=5)
        return gate.decide(place())

    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(attempt, gates))
    assert sorted(d.reason for d in decisions) == ["already_submitted", "matched"]
    assert sum(d.allow for d in decisions) == 1
    assert limiter.calls == [NOW]


@pytest.mark.parametrize(
    "overrides",
    [
        {"acc_id": "another-paper-account"},
        {"market": 1},
        {"market": 101},
        {"symbol": "US.MSFT"},
        {"symbol": "HK.AAPL"},
        {"symbol": "US.HK.AAPL"},
        {"symbol": "us.aapl1"},
        {"symbol": " aapl/1 "},
        {"order_side": 2},
        {"order_side": 3},
        {"order_side": "BUY"},
        {"order_side": "1"},
        {"order_side": True},
        {"order_side": 1.0},
        {"order_type": 3},
        {"order_type": "NORMAL"},
        {"order_type": "1"},
        {"order_type": True},
        {"order_type": 1.0},
        {"order_trade_time_type": 2},
        {"order_trade_time_type": True},
        {"order_trade_time_type": "1"},
        {"order_trade_time_type": 1.0},
        {"market": True},
        {"market": "100"},
        {"market": 100.0},
        {"qty": "10.0000000001"},
        {"qty": 10},
        {"qty": True},
        {"qty": "0"},
        {"qty": "-10"},
        {"qty": "NaN"},
        {"qty": "Infinity"},
        {"qty": "1e1"},
        {"qty": " 10"},
        {"price": "200.00000000000000001"},
        {"price": "201.9"},
        {"price": "198.1"},
        {"price": 200.0},
        {"price": True},
        {"price": "NaN"},
        {"price": "Infinity"},
        {"price": float("inf")},
        {"price": float("nan")},
        {"price": "0"},
        {"price": "-200"},
        {"text": "intent_other"},
        {"text": " intent_buy"},
        {"text": "intent_buy\n"},
        {"text": "intent_buy\x00"},
        {"text": "é" * 51},
        {"text": "x" * 101},
        {"text": ""},
        {"text": 7},
        {"remark": "intent_buy"},
        {"code": "US.AAPL"},
        {"trd_side": "BUY"},
        {"extra": None},
    ],
)
def test_changed_fields_denied_without_claim_or_limiter(make_gate, overrides):
    limiter = CountingLimiter()
    gate = make_gate(limiter=limiter)
    decision = gate.decide(place(**overrides))
    assert not decision.allow
    assert decision.deny_message
    assert not limiter.calls
    assert not gate.submitted_intents


@pytest.mark.parametrize("field", PLACE_ARGS)
@pytest.mark.parametrize("null", [True, False])
def test_every_field_required_and_nonnull(make_gate, field, null):
    args = dict(PLACE_ARGS)
    if null:
        args[field] = None
    else:
        del args[field]
    assert make_gate().decide(tool_event(PLACE_TOOL, args)).reason == "malformed_input"


@pytest.mark.parametrize("args", [None, "qty=10", [], 7])
def test_non_object_input_denied(make_gate, args):
    assert make_gate().decide(tool_event(PLACE_TOOL, args)).reason == "malformed_input"


def test_bare_symbol_and_equivalent_decimal_strings_are_exact_values(make_gate):
    assert make_gate().decide(place(symbol="AAPL", price="200.00", qty="10.0")).allow


def test_kill_switch_dynamic_and_explicit_reduce_only_subset(make_gate):
    state = [True]
    gate = make_gate(kill_switch_active=lambda: state[0])
    assert gate.decide(place()).reason == "kill_switch"
    assert gate.decide(tool_event(PLACE_TOOL, TRIM_ARGS)).allow
    state[0] = False
    assert gate.decide(place()).allow


def test_sell_is_not_implicitly_reduce_only(make_gate):
    gate = make_gate(reduce_only_intents=frozenset(), kill_switch_active=lambda: True)
    assert gate.decide(tool_event(PLACE_TOOL, TRIM_ARGS)).reason == "kill_switch"


def test_approved_halt_cannot_be_cleared_by_callback(make_gate):
    gate = make_gate(approved=replace(APPROVED, kill_switch_active=True))
    assert gate.decide(place()).reason == "kill_switch"


def test_unknown_reduce_only_intent_rejected(make_gate):
    with pytest.raises(ValueError, match="subset"):
        make_gate(reduce_only_intents=frozenset({"unapproved"}))


def test_limiter_is_last_and_denial_can_retry(make_gate):
    limiter = CountingLimiter("daily cap reached")
    halted = [True]
    gate = make_gate(limiter=limiter, kill_switch_active=lambda: halted[0])
    assert not gate.decide(place(qty="12")).allow
    assert gate.decide(place()).reason == "kill_switch"
    assert limiter.calls == []
    halted[0] = False
    decision = gate.decide(place())
    assert decision.reason == "rate_limited"
    assert decision.deny_message == "rate limited: daily cap reached"
    assert not gate.submitted_intents
    limiter.reason = None
    assert gate.decide(place()).allow
    assert gate.decide(place()).reason == "already_submitted"
    assert limiter.calls == [NOW, NOW]


@pytest.mark.parametrize(
    "tool",
    [
        "place_order",
        "cancel_order",
        "trading_order_place",
        "trading_order_cancel",
        "sim_trade_modify_order",
        "transfer_funds",
        "get_positions",
        "sim_trade_stock_position",
    ],
)
def test_legacy_real_modify_and_unlisted_read_tools_denied(make_gate, tool):
    assert make_gate().decide(tool_event(tool, PLACE_ARGS)).reason == "unknown_tool"


@pytest.mark.parametrize("server", [None, "other", "Moomoo"])
def test_wrong_server(make_gate, server):
    event = place()
    event["mcp_server_name"] = server
    assert make_gate().decide(event).reason == "wrong_server"


def test_event_type_and_confirmation_shapes(make_gate):
    gate = make_gate()
    event = place()
    event["type"] = "agent.message"
    assert gate.decide(event).reason == "malformed_input"
    event["type"] = "agent.tool_use"
    assert gate.confirm(event) == (True, "")
    assert gate.as_confirmation_event(gate.decisions[-1]) == {
        "type": "user.tool_confirmation",
        "tool_use_id": "evt_1",
        "result": "allow",
    }
    allowed, message = gate.confirm(place("evt_2"))
    assert not allowed
    assert message == "intent_buy has already been submitted"
    assert gate.as_confirmation_event(gate.decisions[-1]) == {
        "type": "user.tool_confirmation",
        "tool_use_id": "evt_2",
        "result": "deny",
        "deny_message": message,
    }
    assert gate.ledger_rows()[-2:] == [
        {
            "seat": "risk_gate",
            "subject": "intent_buy",
            "action": "order_confirm_allow",
            "codes": ["matched"],
            "note": "",
        },
        {
            "seat": "risk_gate",
            "subject": "intent_buy",
            "action": "order_confirm_deny",
            "codes": ["already_submitted"],
            "note": message,
        },
    ]


def test_cancel_requires_registration_and_separate_harness_authorization(make_gate):
    gate = make_gate(kill_switch_active=lambda: False)
    assert gate.decide(cancel()).reason == "cancel_unknown_order"
    with pytest.raises(ValueError):
        gate.authorize_cancellation("B123")
    with pytest.raises(ValueError, match="claim"):
        gate.register_broker_order("intent_buy", "B123")
    assert gate.decide(place()).allow
    gate.register_broker_order("intent_buy", "B123")
    assert gate.decide(cancel()).reason == "cancel_not_authorized"
    gate.authorize_cancellation("B123")
    # Broker ID survives restart, but cancellation authorization must be renewed.
    gate = make_gate(kill_switch_active=lambda: True)
    assert gate.decide(cancel()).reason == "cancel_not_authorized"
    args = gate.authorize_cancellation("B123")
    assert args == cancel()["input"]
    result = gate.decide(tool_event(CANCEL_TOOL, args))
    assert (result.allow, result.reason, result.intent_id) == (True, "matched", "intent_buy")
    assert gate.decide(cancel()).reason == "cancel_already_claimed"
    restarted = make_gate()
    restarted.authorize_cancellation("B123")
    assert restarted.decide(cancel()).reason == "cancel_already_claimed"


@pytest.mark.parametrize(
    "overrides",
    [
        {"acc_id": "wrong"},
        {"acc_id": 1},
        {"market": 1},
        {"market": True},
        {"market": 100.0},
        {"market": "100"},
        {"order_id": 123},
        {"order_id": " B123"},
        {"order_id": "B123\n"},
        {"order_id": True},
        {"order_id": ""},
        {"order_id": None},
        {"extra": 1},
    ],
)
def test_cancel_strict_schema_and_binding(make_gate, overrides):
    gate = make_gate()
    assert gate.decide(place()).allow
    gate.register_broker_order("intent_buy", "B123")
    gate.authorize_cancellation("B123")
    assert not gate.decide(cancel(**overrides)).allow
    assert gate.decide(cancel()).allow  # invalid attempt did not consume authorization


@pytest.mark.parametrize("field", ["acc_id", "market", "order_id"])
def test_cancel_missing_fields(make_gate, field):
    args = cancel()["input"]
    del args[field]
    assert make_gate().decide(tool_event(CANCEL_TOOL, args)).reason == "malformed_input"


def test_registration_is_immutable_and_scoped(make_gate):
    gate = make_gate()
    with pytest.raises(ValueError):
        gate.register_broker_order("unknown", "B123")
    assert gate.decide(place()).allow
    assert gate.decide(tool_event(PLACE_TOOL, TRIM_ARGS)).allow
    gate.register_broker_order("intent_buy", "B123")
    gate.register_broker_order("intent_buy", "B123")  # idempotent reconciliation
    with pytest.raises(ValueError, match="replace"):
        gate.register_broker_order("intent_buy", "B456")
    with pytest.raises(ValueError, match="another intent"):
        gate.register_broker_order("intent_trim", "B123")
    other_run = make_gate(run_id="run-2")
    assert other_run.decide(cancel()).reason == "cancel_unknown_order"
    with pytest.raises(ValueError, match="this run/account"):
        other_run.register_broker_order("intent_buy", "B123")
    other_account = make_gate(run_id="run-3", account=replace(ACCOUNT, acc_id="other-paper"))
    assert other_account.decide(cancel(acc_id="other-paper")).reason == "cancel_unknown_order"


@pytest.mark.parametrize(
    "overrides",
    [
        {"acc_id": ""},
        {"acc_id": " paper"},
        {"acc_id": 123},
        {"market": 1},
        {"market": True},
        {"market": 100.0},
        {"market": "100"},
        {"verified_paper": False},
        {"verified_paper": 1},
    ],
)
def test_account_context_requires_explicit_verified_us_identity(overrides):
    with pytest.raises(ValueError):
        replace(ACCOUNT, **overrides)


def test_account_and_run_id_are_required(make_gate):
    with pytest.raises(TypeError):
        PaperAccountContext(market=100, verified_paper=True)
    with pytest.raises(ValueError, match="run_id"):
        make_gate(run_id="")
    with pytest.raises(ValueError, match="persistent"):
        make_gate(state_path=Path(":memory:"))


def test_run_identity_and_contract_cannot_drift(make_gate):
    make_gate()
    with pytest.raises(ValueError, match="already bound"):
        make_gate(account=replace(ACCOUNT, acc_id="other"))
    with pytest.raises(ValueError, match="already bound"):
        make_gate(reduce_only_intents=frozenset())
    changed = replace(APPROVED.orders[0], order=replace(APPROVED.orders[0].order, quantity=11))
    with pytest.raises(ValueError, match="already bound"):
        make_gate(approved=replace(APPROVED, orders=(changed, APPROVED.orders[1])))


@pytest.mark.parametrize(
    "changes",
    [
        {"quantity": float("nan")},
        {"quantity": float("inf")},
        {"quantity": 0},
        {"quantity": True},
        {"reference_price": float("nan")},
        {"reference_price": float("inf")},
        {"reference_price": -1},
        {"order_type": "MARKET"},
        {"order_type": "LIMIT"},
        {"order_type": 1},
        {"side": "BUY"},
        {"symbol": "HK.AAPL"},
        {"intent_id": "x" * 101, "remark": "x" * 101},
        {"intent_id": "bad\nintent", "remark": "bad\nintent"},
    ],
)
def test_invalid_approved_contract_is_withheld_not_fatal(make_gate, tmp_path, changes):
    item = replace(APPROVED.orders[0], order=replace(APPROVED.orders[0].order, **changes))
    gate = make_gate(approved=replace(APPROVED, orders=(item,)), reduce_only_intents=frozenset())
    assert gate.instructions == ()
    assert item.order.intent_id in gate.rejected


def test_storage_failure_denies_and_uncertain_commit_stays_claimed(make_gate, monkeypatch):
    gate = make_gate()
    claim = gate._store.claim

    def uncertain(*args):
        claim(*args)
        raise sqlite3.OperationalError("simulated lost commit acknowledgment")

    monkeypatch.setattr(gate._store, "claim", uncertain)
    assert gate.decide(place()).reason == "storage_error"
    assert make_gate().decide(place()).reason == "already_submitted"


def test_minute_wait_is_hard_bounded_to_a_subsecond_budget(make_gate):
    with pytest.raises(ValueError, match="minute_wait_s"):
        make_gate(minute_wait_s=1.0)


def test_minute_rate_wait_uses_small_slices_and_logs_timeout(make_gate, caplog):
    sleeps: list[float] = []
    limiter = CountingLimiter("rate_limit_minute")
    gate = make_gate(limiter=limiter, minute_wait_s=0.2, sleep=sleeps.append)

    with caplog.at_level(logging.WARNING):
        decision = gate.decide(place())

    assert not decision.allow and decision.reason == "rate_limited"
    assert sum(sleeps) == pytest.approx(0.2)
    assert sleeps and max(sleeps) <= 0.05
    assert "still rate limited" in caplog.text
    assert "0.200" in caplog.text
    assert not gate.submitted_intents


def test_unlimited_limiter_requires_an_explicit_nonproduction_opt_in(make_gate):
    with pytest.raises(ValueError, match="UnlimitedLimiter"):
        make_gate(limiter=UnlimitedLimiter(), allow_unlimited_limiter=False)
