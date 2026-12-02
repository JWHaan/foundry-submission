"""Offline Executor path: broker-ready message -> FakeQoder -> runner -> durable gate."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from foundry.artifacts import ArtifactStore, ArtifactType, Outcome, RunStamp, ValidationContext
from foundry.artifacts.records import ApprovedList, ApprovedOrder
from foundry.cloud.execution_contract import (
    CANCEL_TOOL,
    PLACE_TOOL,
    PaperAccountContext,
    us_symbol,
)
from foundry.cloud.fake import FakeQoder, mcp_call, submit
from foundry.cloud.gate_confirm import OrderConfirmGate, UnlimitedLimiter
from foundry.cloud.runner import SeatRunner
from foundry.cloud.seats import SeatSpec
from foundry.core.enums import OrderSide
from foundry.domain.order import PaperOrder
from foundry.domain.risk import RiskDecision

INTENT = "intent_aaaaaaaaaaaaaaaaaaaaaaaa"
ACCOUNT = PaperAccountContext(acc_id="verified-paper-fixture", market=100, verified_paper=True)
RUN = RunStamp(
    run_id="run-x",
    cycle_date=date(2026, 11, 19),
    strategy_id="s",
    strategy_hash="0" * 64,
    data_cutoff=date(2026, 11, 18),
)


def _approved() -> ApprovedList:
    order = PaperOrder(
        intent_id=INTENT,
        strategy_id="s",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10.0,
        reference_price=350.0,
        remark=INTENT,
    )
    decision = RiskDecision(intent_id=INTENT, allowed=True, checks=(), blocked_reason=None)
    return ApprovedList(
        orders=(
            ApprovedOrder(
                order=order, planned_qty=10.0, auditor_verdict="approve", engine=decision
            ),
        )
    )


def _gate(tmp_path: Path) -> OrderConfirmGate:
    return OrderConfirmGate(
        _approved(),
        account=ACCOUNT,
        run_id=RUN.run_id,
        state_path=tmp_path / "execution.sqlite",
        reduce_only_intents=frozenset(),
        kill_switch_active=lambda: False,
        limiter=UnlimitedLimiter(),
        allow_unlimited_limiter=True,
    )


def _run(tmp_path, gate, script, *, cancellations=()):
    api = FakeQoder({"exec": script})
    spec = SeatSpec(
        seat="executor",
        artifact_type=ArtifactType.EXECUTION_REPORT,
        agent_id="exec",
        agent_version=1,
        environment_id="env",
        vault_ids=("moomoo-trade",),
        prompt_version="v1",
        model="fast",
        deadline_s=60,
    )
    runner = SeatRunner(
        api,
        ArtifactStore(tmp_path / "ledger"),
        now=lambda: datetime(2026, 11, 19, 15, tzinfo=UTC),
        sleep=lambda _s: None,
        watchdog=False,
    )
    message = json.dumps(
        {
            "run_id": RUN.run_id,
            "paper_orders": gate.broker_ready_arguments(),
            "authorized_cancellations": list(cancellations),
        }
    )
    out = runner.run(
        spec,
        message=message,
        ctx=ValidationContext(approved_intent_ids=_approved().intent_ids),
        run=RUN,
        confirm=gate.confirm,
    )
    assert out.result.outcome is Outcome.VALID
    sent = api.session(out.session_id).sent_events
    initial_message = next(e for e in sent if e["type"] == "user.message")
    assert json.loads(initial_message["content"][0]["text"]) == json.loads(message)
    confirmations = [e for e in sent if e["type"] == "user.tool_confirmation"]
    assert [e["result"] for e in confirmations] == [
        "allow" if d.allow else "deny" for d in gate.decisions
    ]
    assert all("tool_use_id" in e for e in confirmations)
    return out


def _report(*, uncertain=False):
    result = {"intent_id": INTENT, "status": "submitted", "broker_order_id": "B1"}
    if uncertain:
        result = {
            "intent_id": INTENT,
            "status": "not_submitted",
            "note": "Attempt may have reached broker; outcome unknown, reconciliation required.",
        }
    return submit("submit_execution_report", {"results": [result]})


def test_gate_denies_rogue_changed_real_and_duplicate_orders_in_runner(tmp_path: Path):
    gate = _gate(tmp_path)
    args = gate.broker_ready_arguments()[0]
    script = [
        mcp_call(PLACE_TOOL, {**args, "text": "intent_rogue"}, None, permission="ask"),
        mcp_call(PLACE_TOOL, {**args, "price": "350.01"}, None, permission="ask"),
        mcp_call("trading_order_place", args, None, permission="ask"),
        mcp_call(PLACE_TOOL, args, None, permission="ask"),
        mcp_call(PLACE_TOOL, args, None, permission="ask"),
        _report(),
    ]
    out = _run(tmp_path, gate, script)
    assert [(d.reason, d.allow) for d in gate.decisions] == [
        ("no_matching_order", False),
        ("price_mismatch", False),
        ("unknown_tool", False),
        ("matched", True),
        ("already_submitted", False),
    ]
    assert out.result.outcome is Outcome.VALID
    assert gate.submitted_intents == frozenset({INTENT})
    # A valid agent report is not broker reconciliation or cancellation authority.
    cancel_args = {"acc_id": ACCOUNT.acc_id, "market": 100, "order_id": "B1"}
    cancel_event = mcp_call(CANCEL_TOOL, cancel_args, None, permission="ask")[0]
    assert gate.decide(cancel_event).reason == "cancel_unknown_order"


def test_runner_restart_after_uncertain_submission_does_not_replay(tmp_path: Path):
    gate = _gate(tmp_path)
    args = gate.broker_ready_arguments()[0]
    _run(
        tmp_path,
        gate,
        [mcp_call(PLACE_TOOL, args, None, permission="ask"), _report(uncertain=True)],
    )
    assert gate.decisions[0].allow
    restarted = _gate(tmp_path)
    _run(
        tmp_path / "restarted-session",
        restarted,
        [mcp_call(PLACE_TOOL, args, None, permission="ask"), _report(uncertain=True)],
    )
    assert [(d.reason, d.allow) for d in restarted.decisions] == [("already_submitted", False)]


def test_runner_cancel_needs_registered_id_and_explicit_authorization(tmp_path: Path):
    gate = _gate(tmp_path)
    placement = mcp_call(PLACE_TOOL, gate.broker_ready_arguments()[0], None, permission="ask")[0]
    assert gate.decide(placement).allow
    # Deterministic harness reconciliation fixture, not a value accepted from the report.
    gate.register_broker_order(INTENT, "B1")
    gate = _gate(tmp_path)
    args = {"acc_id": ACCOUNT.acc_id, "market": 100, "order_id": "B1"}
    _run(tmp_path, gate, [mcp_call(CANCEL_TOOL, args, None, permission="ask"), _report()])
    assert gate.decisions[0].reason == "cancel_not_authorized"
    gate = _gate(tmp_path)
    authorized = gate.authorize_cancellation("B1")
    _run(
        tmp_path / "authorized-session",
        gate,
        [
            mcp_call(CANCEL_TOOL, {**authorized, "acc_id": "wrong"}, None, permission="ask"),
            mcp_call(CANCEL_TOOL, authorized, None, permission="ask"),
            mcp_call(CANCEL_TOOL, authorized, None, permission="ask"),
            _report(),
        ],
        cancellations=[authorized],
    )
    assert [(d.reason, d.allow) for d in gate.decisions] == [
        ("account_mismatch", False),
        ("matched", True),
        ("cancel_already_claimed", False),
    ]


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("BRK.B", "US.BRK.B"),
        ("US.BRK.B", "US.BRK.B"),
        ("BF.B", "US.BF.B"),
        ("US.BF.B", "US.BF.B"),
        ("BF/B", "US.BF.B"),
        ("BRK-B", "US.BRK.B"),
        (" bf.b ", "US.BF.B"),
    ],
)
def test_class_share_aliases_canonicalise_to_one_broker_form(symbol: str, expected: str) -> None:
    # Class shares are formattable now: keeping them out of the book is an S1 policy
    # decision (class_share_unsupported), not a parse failure. Every alias must land
    # on the same canonical broker string so approved-list comparisons cannot differ
    # by notation.
    assert us_symbol(symbol) == expected


@pytest.mark.parametrize(
    "symbol",
    ["", "US.", "A.B.C", "1ABC", "HK.0700", "aapl us", None, 7],
)
def test_malformed_symbols_are_rejected_with_a_typed_code(symbol) -> None:
    from foundry.domain.symbol import SymbolNormalizationError

    with pytest.raises(SymbolNormalizationError) as excinfo:
        us_symbol(symbol)
    assert excinfo.value.code is not None


def test_plain_and_hyphenated_tickers_are_prefixed_once() -> None:
    assert us_symbol("AAPL") == us_symbol("US.AAPL") == "US.AAPL"
    assert us_symbol("BRK-B") == "US.BRK.B"
