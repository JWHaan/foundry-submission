"""The real planner inside CycleRunner through S6, with offline FakeQoder seats."""

from __future__ import annotations

import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts.contracts import OrderVerdict, PmDecision, RiskReview
from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.gate import merge_gate
from foundry.artifacts.records import SignalBook, SignalTarget, record_to_json
from foundry.artifacts.types import ArtifactType, Verdict
from foundry.core.config import Settings
from foundry.core.enums import OrderSide
from foundry.core.ids import content_hash
from foundry.domain.order import BrokerPosition
from foundry.domain.risk import RiskDecision
from foundry.ops.interfaces import CycleConfig
from foundry.portfolio.planner import SettingsOrderPlanner, plan_orders

_OPS = Path(__file__).resolve().parents[1] / "ops"
if str(_OPS) not in sys.path:
    sys.path.insert(0, str(_OPS))

from test_cycle import make_cycle, payload  # noqa: E402

ET = ZoneInfo("America/New_York")


def _signature(plan) -> tuple:
    return tuple(
        (i.intent_id, i.symbol, i.side, i.target_qty, i.current_qty, i.delta_qty, i.reference_price)
        for i in plan.intents
    )


def test_real_planner_drives_the_cycle_through_s6_and_the_gate_passes_it_unchanged(tmp_path):
    h = make_cycle(tmp_path)
    h.runner.planner = SettingsOrderPlanner(Settings(), h.clock)
    summary = h.runner.run()

    assert summary["status"] == "completed", summary
    assert h.store.verify_all() == 9
    plan = payload(h, ArtifactType.ORDER_PLAN)
    # The fixture's scripted seats were built from FakeOrderPlanner: IDs and quantities must match.
    assert _signature(plan) == _signature(h.plan)
    assert [i.symbol for i in plan.intents] == ["AAPL", "MSFT"]
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert approved.blocked == ()
    assert approved.intent_ids == tuple(i.intent_id for i in plan.intents)
    assert all(o.order.quantity == o.planned_qty for o in approved.orders)
    assert len(approved.orders) == 2


def test_pm_defaulted_runs_full_s1_sizing_through_the_real_planner(tmp_path):
    h = make_cycle(tmp_path, variants={"pm": "defaulted"})
    h.runner.planner = SettingsOrderPlanner(Settings(), h.clock)
    summary = h.runner.run()

    # A PM failure is not a pause: deterministic S1 weights at full scale, every gate still runs.
    assert summary["status"] == "completed", summary
    plan = payload(h, ArtifactType.ORDER_PLAN)
    assert plan.applied.pause is False and plan.applied.gross_scale == 1.0
    assert _signature(plan) == _signature(h.plan)
    assert [(i.symbol, i.target_qty) for i in plan.intents] == [("AAPL", 4.0), ("MSFT", 2.0)]
    assert payload(h, ArtifactType.APPROVED_LIST).intent_ids == tuple(
        i.intent_id for i in plan.intents
    )
    assert any(s.agent_id == "executor" for s in h.api._sessions.values())


def test_tiny_full_exit_kept_by_the_planner_passes_the_s6_gate():
    """artifacts/gate.py exempts an unshrunk full exit from the minimum, as the planner does."""

    session = date(2026, 11, 18)
    run = RunStamp(
        run_id="gap-run",
        cycle_date=session,
        strategy_id="gap-test",
        strategy_hash="d" * 64,
        data_cutoff=date(2026, 11, 17),
    )
    book = SignalBook(targets=(), scope=(), rebalance_due=True)
    positions = (BrokerPosition(symbol="DUST", quantity=1.0, market_price=3.0),)
    plan, _ = plan_orders(
        book,
        PmDecision(gross_scale=1.0),
        run,
        positions,
        Settings(),
        datetime(2026, 11, 18, 7, 30, tzinfo=ET),
    )
    assert [(i.symbol, i.target_qty, i.reason) for i in plan.intents] == [("DUST", 0.0, "flatten")]

    intent = plan.intents[0]
    review = RiskReview(
        verdicts=(OrderVerdict(intent_id=intent.intent_id, verdict=Verdict.APPROVE),),
        summary="approve the exit",
    )
    decisions = {
        intent.intent_id: RiskDecision(
            intent_id=intent.intent_id, allowed=True, checks=(), blocked_reason=None
        )
    }
    approved = merge_gate(plan, review, decisions, kill_switch_active=False)

    assert [(o.order.symbol, o.order.quantity) for o in approved.orders] == [("DUST", 1.0)]
    assert approved.blocked == ()


def test_signal_target_side_is_not_used_for_order_direction():
    """Direction follows the sign of the delta, whatever the book's side label says."""

    session = date(2026, 11, 18)
    run = RunStamp(
        run_id="side-run",
        cycle_date=session,
        strategy_id="side-test",
        strategy_hash="e" * 64,
        data_cutoff=date(2026, 11, 17),
    )
    book = SignalBook(
        targets=(
            SignalTarget(
                symbol="SHORTY",
                side=OrderSide.BUY,
                rank=1,
                signal_value=0.5,
                target_qty=-10.0,
                current_qty=0.0,
                reference_price=100.0,
            ),
        ),
        scope=("SHORTY",),
        rebalance_due=True,
    )
    plan, _ = plan_orders(
        book,
        PmDecision(gross_scale=1.0),
        run,
        (),
        Settings(),
        datetime(2026, 11, 18, 7, 30, tzinfo=ET),
    )
    (intent,) = plan.intents
    assert intent.side is OrderSide.SELL
    assert intent.target_qty == -10.0


# ----------------------------------------------------------------- oversized slice through S4/S6


_SCENARIO_SESSION = date(2026, 11, 18)


def _scenario_book() -> SignalBook:
    """AAPL is to be fully exited; MSFT opens a small position."""

    return SignalBook(
        targets=(
            SignalTarget(
                symbol="AAPL",
                side=OrderSide.SELL,
                rank=1,
                signal_value=0.1,
                target_qty=0.0,
                current_qty=60.0,
                reference_price=250.0,
            ),
            SignalTarget(
                symbol="MSFT",
                side=OrderSide.BUY,
                rank=2,
                signal_value=0.7,
                target_qty=2.0,
                current_qty=0.0,
                reference_price=500.0,
            ),
        ),
        scope=("AAPL", "MSFT"),
        rebalance_due=True,
    )


_SCENARIO_POSITIONS = (BrokerPosition(symbol="AAPL", quantity=60.0, market_price=250.0),)


def _scenario_plan(strategy_hash: str, settings: Settings | None = None):
    run = RunStamp(
        run_id="expected",
        cycle_date=_SCENARIO_SESSION,
        strategy_id="cycle-test",
        strategy_hash=strategy_hash,
        data_cutoff=date(2026, 11, 17),
    )
    plan, report = plan_orders(
        _scenario_book(),
        PmDecision(gross_scale=1.0),
        run,
        _SCENARIO_POSITIONS,
        settings or Settings(),
        datetime(2026, 11, 18, 7, 30, tzinfo=ET),
    )
    return plan, report


def _scenario_cycle(tmp_path, *, forge=None, settings: Settings | None = None):
    settings = settings or Settings()
    probe = make_cycle(tmp_path / "probe")
    plan, _ = _scenario_plan(probe.runtime.frozen.strategy_hash, settings)
    h = make_cycle(tmp_path / "run", plan=plan, config=CycleConfig(no_executor=True))
    h.runner.settings = settings
    h.runner.builder.book = _scenario_book()
    h.broker.facts = replace(h.broker.facts, positions=_SCENARIO_POSITIONS)
    real = SettingsOrderPlanner(settings, h.clock)
    h.runner.planner = _ForgedPlanner(real, forge) if forge is not None else real
    return h


def test_oversized_full_exit_is_sliced_through_real_s4_and_s6_and_persisted(tmp_path):
    h = _scenario_cycle(tmp_path)
    summary = h.runner.run()

    assert summary["reason"] == "no_executor", summary
    plan = payload(h, ArtifactType.ORDER_PLAN)
    by_symbol = {i.symbol: i for i in plan.intents}
    assert by_symbol["AAPL"].target_qty == 20.0 and by_symbol["AAPL"].delta_qty == -40.0
    assert by_symbol["AAPL"].notional == 10_000.0
    expected_aapl = _scenario_plan(h.runtime.frozen.strategy_hash)[0].intents[0]
    assert by_symbol["AAPL"].intent_id == expected_aapl.intent_id
    assert by_symbol["MSFT"].target_qty == 2.0  # the unrelated opening survives the slice
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert approved.blocked == ()
    sent = {o.order.symbol: o.order.quantity for o in approved.orders}
    assert sent == {"AAPL": 40.0, "MSFT": 2.0}

    report = summary["planner_report"]
    assert report["slices"] == [
        {"symbol": "AAPL", "requested_qty": 60.0, "emitted_qty": 40.0, "reference_price": 250.0}
    ]
    assert report["plan_hash"] == content_hash(record_to_json(plan, ArtifactType.ORDER_PLAN))
    assert report["run_id"] == h.runner.stamp.run_id
    assert h.runner.progress.summary(h.runner.stamp.run_id)["planner_report"] == report


def test_report_persistence_failure_fails_closed_before_any_plan_is_published(tmp_path):
    h = _scenario_cycle(tmp_path)
    original = h.runner.progress.save_summary

    def failing(run_id, summary):
        if "planner_report" in summary:
            raise OSError("summary store unavailable")
        original(run_id, summary)

    h.runner.progress.save_summary = failing
    with pytest.raises(OSError):
        h.runner.run()
    assert ArtifactType.ORDER_PLAN not in h.runner.artifacts
    assert all(
        a.envelope.artifact_type is not ArtifactType.ORDER_PLAN
        for a in h.store.list_run(h.runner.stamp.run_id)
    )


def test_resume_refuses_a_plan_without_its_matching_durable_report(tmp_path):
    h = _scenario_cycle(tmp_path)
    assert h.runner.run()["reason"] == "no_executor"
    run_id = h.runner.stamp.run_id
    tampered = dict(h.runner.progress.summary(run_id))
    tampered["planner_report"] = {**tampered["planner_report"], "plan_hash": "0" * 64}
    h.runner.progress.save_summary(run_id, tampered)

    resumed = h.runner.run()
    assert resumed["status"] == "stopped" and resumed["reason"] == "data_quality", resumed


def test_resume_refuses_a_plan_whose_report_is_missing(tmp_path):
    h = _scenario_cycle(tmp_path)
    assert h.runner.run()["reason"] == "no_executor"
    run_id = h.runner.stamp.run_id
    stripped = dict(h.runner.progress.summary(run_id))
    del stripped["planner_report"]
    h.runner.progress.save_summary(run_id, stripped)

    resumed = h.runner.run()
    assert resumed["status"] == "stopped" and resumed["reason"] == "data_quality", resumed


class _ForgedPlanner:
    """Wraps the real planner and rewrites its single AAPL intent; no report is offered."""

    def __init__(self, inner, forge):
        self.inner, self.forge = inner, forge

    def plan(self, **kwargs):
        plan = self.inner.plan(**kwargs)
        return replace(plan, intents=tuple(self.forge(i) for i in plan.intents))


def _forge(**fields):
    def apply(intent):
        if intent.symbol != "AAPL":
            return intent
        updated = replace(intent, **fields)
        return replace(updated, delta_qty=updated.target_qty - updated.current_qty)

    return apply


@pytest.mark.parametrize(
    "forge",
    [
        _forge(target_qty=25.0),  # smaller than the permitted slice: not maximal
        _forge(target_qty=20.0000005),  # forged fractional grid for an integral request
        _forge(side=OrderSide.BUY),
        _forge(target_qty=10.0),  # over the cap: 12_500 notional
        _forge(target_qty=0.0),  # unsliced full exit: exceeds the cap
        _forge(reference_price=260.0),  # price other than the book price
        _forge(target_qty=65.0),  # opening back up through the bound: not a reduction
    ],
)
def test_forged_slices_are_refused_by_the_real_s4_audit(tmp_path, forge):
    h = _scenario_cycle(tmp_path, forge=forge)
    summary = h.runner.run()

    assert summary["status"] == "stopped" and summary["reason"] == "data_quality", summary
    assert ArtifactType.ORDER_PLAN not in h.runner.artifacts


def test_configured_calendar_applies_to_both_s4_and_s6(tmp_path):
    base = Settings()
    settings = replace(
        base,
        execution=replace(
            base.execution, forced_reduce_only_sessions=(_SCENARIO_SESSION.isoformat(),)
        ),
    )
    h = _scenario_cycle(tmp_path, settings=settings)
    h.runtime.risk_overrides["cycle_turnover"] = 1.0
    summary = h.runner.run()
    assert summary["reason"] == "no_executor", summary
    assert summary["planner_report"]["mode"] == "reduce_only"
    assert summary["planner_report"]["mode_dropped"] == ["MSFT"]
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert approved.blocked == ()
    assert [order.order.symbol for order in approved.orders] == ["AAPL"]


def test_changing_the_configured_calendar_on_resume_fails_closed(tmp_path):
    h = _scenario_cycle(tmp_path)
    assert h.runner.run()["reason"] == "no_executor"
    settings = h.runner.settings
    h.runner.settings = replace(
        settings,
        execution=replace(settings.execution, forced_reduce_only_sessions=("2026-11-20",)),
    )
    resumed = h.runner.run()
    assert resumed["reason"] == "data_quality"
    assert "configuration changed" in resumed["detail"]


def test_report_survives_a_crash_after_plan_publication_before_stage_completion(tmp_path):
    class Interrupted(BaseException):
        pass

    h = _scenario_cycle(tmp_path)
    original = h.runner.progress.done

    def crash(run_id, stage, *args, **kwargs):
        if stage == "S4":
            raise Interrupted()
        return original(run_id, stage, *args, **kwargs)

    h.runner.progress.done = crash
    with pytest.raises(Interrupted):
        h.runner.run()
    report = h.runner.progress.summary(h.runner.stamp.run_id)["planner_report"]
    h.runner.progress.done = original
    h.runner.planner = SettingsOrderPlanner(h.runner.settings, h.clock)
    assert h.runner.planner.last_report() is None
    resumed = h.runner.run()
    assert resumed["reason"] == "no_executor", resumed
    assert resumed["planner_report"] == report
    assert h.store.verify_all() == 6
