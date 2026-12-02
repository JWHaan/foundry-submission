"""Offline execution recovery, cumulative fills and real-ledger S8 integration."""

from __future__ import annotations

import importlib
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    OrderPlan,
    PlanApplied,
    record_from_json,
)
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType
from foundry.broker.fills import LedgerSync, PostExecutionService, bootstrap_ledger
from foundry.broker.reconcile import BrokerView, LedgerReconciler, reconcile_views
from foundry.cloud.api import AGENT_MCP_TOOL_USE
from foundry.cloud.execution_contract import CANCEL_TOOL, PLACE_TOOL, PaperAccountContext
from foundry.cloud.execution_store import ExecutionStore
from foundry.cloud.gate_confirm import OrderConfirmGate, UnlimitedLimiter
from foundry.core.enums import BrokerOrderStatus, OrderSide, StrategyStatus
from foundry.core.errors import PersistenceError
from foundry.domain.order import BrokerOrderResult, BrokerPosition, OrderIntent, PaperOrder
from foundry.domain.reconciliation import ReconBreakType
from foundry.domain.risk import RiskDecision
from foundry.ledger import LedgerStore
from foundry.ops.cycle import CycleRunner
from foundry.ops.interfaces import BrokerReader
from foundry.ops.schedule import ET
from foundry.risk.kill_switch import KillSwitch
from foundry.risk.kill_switch_store import SqliteKillSwitchStore

from .fakes import FakeBrokerReader

ACCOUNT = PaperAccountContext(acc_id="paper-001", market=100, verified_paper=True)
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=ET)


def event(tool, args, identity="ask-1"):
    return {
        "type": AGENT_MCP_TOOL_USE,
        "mcp_server_name": "moomoo",
        "name": tool,
        "id": identity,
        "input": args,
    }


def order(intent, *, filled=None, state="working", broker_id="B1"):
    return BrokerOrderResult(
        intent_id=intent.intent_id,
        status={
            "working": BrokerOrderStatus.ACCEPTED,
            "filled": BrokerOrderStatus.FILLED,
            "cancelled": BrokerOrderStatus.REJECTED,
        }[state],
        broker_order_id=broker_id,
        filled_quantity=filled,
        average_fill_price=intent.reference_price if filled is not None else None,
        received_at=NOW,
        raw_metadata={
            "intent_id": intent.intent_id,
            "symbol": intent.symbol,
            "side": intent.side.value,
            "order_quantity": intent.quantity,
            "order_state": state,
        },
    )


def snapshot(orders=(), *, quantity=0, cash=10000, account=ACCOUNT):
    return BrokerView(
        account=account,
        positions=(BrokerPosition(symbol="AAPL", quantity=quantity, market_price=100),)
        if quantity
        else (),
        orders=orders,
        cash=cash,
        observed_at=NOW,
    )


def setup(tmp_path, *, now=NOW, claim=True):
    clock = [now]
    run = RunStamp(
        run_id="run-1",
        cycle_date=now.date(),
        strategy_id="strat-1",
        strategy_hash="a" * 64,
        data_cutoff=now.date() - timedelta(days=1),
    )
    intent = OrderIntent(
        intent_id="intent_alpha",
        strategy_id=run.strategy_id,
        symbol="AAPL",
        side=OrderSide.BUY,
        target_qty=10,
        current_qty=0,
        delta_qty=10,
        reference_price=100,
        decision_timestamp=now,
        planned_execution_date=run.cycle_date,
        reason="rebalance",
    )
    approved = ApprovedList(
        orders=(
            ApprovedOrder(
                order=PaperOrder.from_intent(intent),
                planned_qty=10,
                auditor_verdict="approve",
                engine=RiskDecision(
                    intent_id=intent.intent_id, allowed=True, checks=(), blocked_reason=None
                ),
            ),
        )
    )
    artifacts = ArtifactStore(tmp_path)
    artifacts.put_record(
        ArtifactType.ORDER_PLAN,
        OrderPlan(
            intents=(intent,),
            applied=PlanApplied(
                gross_scale=1, pause=False, accepted_vetoes=(), net_rebalance_scale=1
            ),
        ),
        run=run,
        created_at=now,
    )
    artifacts.put_record(ArtifactType.APPROVED_LIST, approved, run=run, created_at=now)
    ledger = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    ledger.record_snapshot(
        positions=(), cash=10000, observed_at=now - timedelta(minutes=1), run_id="baseline"
    )
    kill = KillSwitch(SqliteKillSwitchStore.create(tmp_path / "kill.sqlite"))
    execution = tmp_path / "execution.sqlite"
    gate = OrderConfirmGate(
        approved,
        account=ACCOUNT,
        run_id=run.run_id,
        state_path=execution,
        reduce_only_intents=frozenset(),
        kill_switch_active=lambda: kill.blocks_orders,
        limiter=UnlimitedLimiter(),
        allow_unlimited_limiter=True,
        now=lambda: clock[0],
    )
    ask = event(PLACE_TOOL, gate.broker_ready_arguments()[0])
    if claim:
        assert gate.decide(ask).allow
    sync = LedgerSync(ledger, artifacts, execution_path=execution, account=ACCOUNT)
    sync(run)
    return SimpleNamespace(
        ledger=ledger,
        gate=gate,
        run=run,
        intent=intent,
        ask=ask,
        execution=execution,
        clock=clock,
        kill=kill,
        sync=sync,
        artifacts=artifacts,
    )


def service(h, broker):
    return PostExecutionService(
        h.ledger,
        broker=broker,
        account=ACCOUNT,
        execution_path=h.execution,
        kill_switch=h.kill,
        now=lambda: h.clock[0],
        sync=h.sync,
    )


def test_partial_fill_then_cancel_records_only_actual_fill_without_resubmission(tmp_path):
    h = setup(tmp_path)
    partial = order(h.intent, filled=4)
    broker = FakeBrokerReader(
        [
            snapshot((partial,), quantity=4, cash=9600),
            snapshot((order(h.intent, filled=4, state="cancelled"),), quantity=4, cash=9600),
        ],
        expected_account=ACCOUNT,
    )
    assert isinstance(broker, BrokerReader)
    worker = service(h, broker)
    first = worker.observe(run=h.run, gate=h.gate)
    assert first.reconciliation.clean and not first.cancellation_requests
    assert h.ledger.view().fills[0].cumulative_quantity == 4
    h.clock[0] = NOW.replace(hour=15, minute=45)
    at_cutoff = worker.observe(run=h.run, gate=h.gate)
    assert at_cutoff.cancellation_requests == (
        {"acc_id": ACCOUNT.acc_id, "market": 100, "order_id": "B1"},
    )
    cancel = event(CANCEL_TOOL, at_cutoff.cancellation_requests[0], "cancel-ask")
    assert h.gate.decide(cancel).allow
    assert not h.gate.decide(cancel).allow
    h.clock[0] += timedelta(seconds=1)
    assert not worker.observe(run=h.run, gate=h.gate).cancellation_requests
    broker.advance()
    h.clock[0] += timedelta(seconds=1)
    result = worker.observe(run=h.run, gate=h.gate)
    assert result.reconciliation.clean and not result.suspend
    reopened = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    assert reopened.view().fills[0].cumulative_quantity == 4
    assert reopened.view().fills[0].cumulative_notional == 400
    assert reopened.view().cash == 10000
    assert not h.gate.decide(h.ask).allow
    assert len(ExecutionStore.read_claims(h.execution, account=ACCOUNT)) == 1
    phases = {e["payload"].get("phase") for e in reopened.events() if e["kind"] == "cancels"}
    assert phases == {"authorized", "confirmation", "broker_observed"}


def test_second_mid_session_fee_is_inferred_and_reconciles(tmp_path):
    """A further fee on the same order reconciles instead of suspending.

    4 of 10 AAPL fill and carry a $0.99 fee; the remaining 6 fill later and the
    broker charges a second $0.99. ``observe`` must infer and record that fee
    (per covered fill, so the second charge is a distinct durable event) and
    re-run the reconciliation on the refreshed view rather than suspending on
    the cash shortfall.
    """

    h = setup(tmp_path)
    broker = FakeBrokerReader(
        [
            snapshot((order(h.intent, filled=4),), quantity=4, cash=9_599.01),
            snapshot(
                (order(h.intent, filled=10, state="filled"),),
                quantity=10,
                cash=8_998.02,
            ),
        ],
        expected_account=ACCOUNT,
    )
    worker = service(h, broker)
    first = worker.observe(run=h.run, gate=h.gate)
    assert first.reconciliation.clean and not first.suspend
    assert [f.amount for f in h.ledger.view().fees] == [Decimal("0.99")]
    assert h.ledger.view().fills[0].cumulative_quantity == 4

    broker.advance()
    h.clock[0] += timedelta(minutes=5)
    second = worker.observe(run=h.run, gate=h.gate)
    assert second.reconciliation.clean, second.reconciliation.breaks
    assert not second.suspend
    fees = h.ledger.view().fees
    assert [f.amount for f in fees] == [Decimal("0.99"), Decimal("0.99")]
    assert len({f.event_id for f in fees}) == 2
    assert h.ledger.view().fills[0].cumulative_quantity == 10
    assert not h.kill.blocks_orders

    # Replaying identical broker truth is idempotent: no third fee.
    h.clock[0] += timedelta(minutes=1)
    replay = worker.observe(run=h.run, gate=h.gate)
    assert replay.reconciliation.clean and not replay.suspend
    assert len(h.ledger.view().fees) == 2


@pytest.mark.parametrize("day,cutoff", [(19, 15), (27, 12)])
def test_cancellation_cutoff_is_exact_for_regular_and_early_close(tmp_path, day, cutoff):
    start = NOW.replace(day=day)
    h = setup(tmp_path, now=start)
    broker = FakeBrokerReader([snapshot((order(h.intent),))], expected_account=ACCOUNT)
    worker = service(h, broker)
    h.clock[0] = start.replace(hour=cutoff, minute=44, second=59)
    assert not worker.observe(run=h.run, gate=h.gate).cancellation_requests
    h.clock[0] += timedelta(seconds=1)
    assert len(worker.observe(run=h.run, gate=h.gate).cancellation_requests) == 1


def test_lost_submit_response_is_registered_from_broker_only(tmp_path):
    h = setup(tmp_path)
    broker = FakeBrokerReader([snapshot((order(h.intent),))], expected_account=ACCOUNT)
    h.clock[0] += timedelta(minutes=11)
    result = service(h, broker).observe(run=h.run, gate=h.gate)
    assert result.reconciliation.clean
    claims = ExecutionStore.read_claims(h.execution, account=ACCOUNT)
    assert claims[0].broker_order_id == "B1"
    assert h.ledger.view().fills == ()
    assert h.gate.decide(h.ask).reason == "already_submitted"


def test_missing_claim_after_ten_minutes_suspends_without_inventing_fill(tmp_path):
    h = setup(tmp_path)
    broker = FakeBrokerReader([snapshot()], expected_account=ACCOUNT)
    worker = service(h, broker)
    h.clock[0] += timedelta(minutes=9, seconds=59)
    assert not worker.observe(run=h.run, gate=h.gate).suspend
    h.clock[0] += timedelta(seconds=1)
    result = worker.observe(run=h.run, gate=h.gate)
    assert result.suspend
    assert ReconBreakType.FILL_MISSING in {b.break_type for b in result.reconciliation.breaks}
    assert not h.ledger.view().fills
    assert h.gate.decide(h.ask).reason == "already_submitted"


def test_disappeared_partial_remainder_is_not_resolved_by_durable_fill(tmp_path):
    h = setup(tmp_path)
    broker = FakeBrokerReader(
        [
            snapshot((order(h.intent, filled=4),), quantity=4, cash=9600),
            snapshot(quantity=4, cash=9600),
        ],
        expected_account=ACCOUNT,
    )
    worker = service(h, broker)
    assert not worker.observe(run=h.run, gate=h.gate).suspend
    broker.advance()
    h.clock[0] += timedelta(minutes=10)
    result = worker.observe(run=h.run, gate=h.gate)
    assert result.suspend
    assert result.reconciliation.positions_match
    assert ReconBreakType.FILL_MISSING in {b.break_type for b in result.reconciliation.breaks}
    assert h.ledger.view().fills[0].cumulative_quantity == 4


def test_foreign_broker_order_persists_kill_switch(tmp_path):
    h = setup(tmp_path)
    foreign = replace(order(h.intent), intent_id="foreign", raw_metadata={})
    broker = FakeBrokerReader([snapshot((foreign,))], expected_account=ACCOUNT)
    result = service(h, broker).observe(run=h.run, gate=h.gate)
    assert result.suspend and result.reconciliation.requires_kill_switch
    assert KillSwitch(SqliteKillSwitchStore(tmp_path / "kill.sqlite")).blocks_orders
    assert not h.ledger.view().broker_orders
    assert any(e["kind"] == "broker_observations" for e in h.ledger.events())


def test_wrong_account_stops_before_other_reads_or_sync(tmp_path):
    h = setup(tmp_path)
    wrong = PaperAccountContext(acc_id="other-paper", market=100, verified_paper=True)
    broker = FakeBrokerReader([snapshot(account=wrong)], expected_account=ACCOUNT)
    worker = service(h, broker)
    worker.sync = lambda _: pytest.fail("sync ran before account validation")
    with pytest.raises(ValueError, match="account"):
        worker.observe(run=h.run, gate=h.gate)
    assert broker.calls == ["account"]


@pytest.mark.parametrize("change", ["duplicate", "partial_terminal", "remark"])
def test_conflicting_broker_orders_never_become_ledger_fills(tmp_path, change):
    h = setup(tmp_path)
    original = order(h.intent, filled=4)
    if change == "duplicate":
        orders = (original, replace(original, broker_order_id="B2"))
    elif change == "partial_terminal":
        orders = (
            replace(
                original,
                status=BrokerOrderStatus.FILLED,
                raw_metadata={**original.raw_metadata, "order_state": "filled"},
            ),
        )
    else:
        orders = (replace(original, intent_id="other"),)
    broker = FakeBrokerReader([snapshot(orders, quantity=4, cash=9600)], expected_account=ACCOUNT)
    result = service(h, broker).observe(run=h.run, gate=h.gate)
    assert result.suspend
    assert not h.ledger.view().fills
    assert not h.ledger.view().broker_orders


def test_sync_is_idempotent_and_refuses_missing_execution_database(tmp_path):
    h = setup(tmp_path)
    before = h.ledger.events()
    h.sync(h.run)
    assert h.ledger.events() == before
    h.execution.rename(tmp_path / "execution-held.sqlite")
    with pytest.raises(PersistenceError, match="disappeared"):
        h.sync(h.run)


def test_bootstrap_refuses_a_baseline_after_unsynced_execution(tmp_path):
    h = setup(tmp_path)
    fresh = LedgerStore(tmp_path / "fresh.sqlite", account=ACCOUNT)
    broker = FakeBrokerReader([snapshot()], expected_account=ACCOUNT)
    with pytest.raises(PersistenceError, match="precede all execution"):
        bootstrap_ledger(
            fresh, broker=broker, account=ACCOUNT, execution_path=h.execution, run=h.run, now=NOW
        )
    assert not fresh.has_baseline
    assert broker.calls == ["account"]


def test_bootstrap_is_idempotent_and_never_rebases_positions(tmp_path):
    h = setup(tmp_path)
    broker = FakeBrokerReader([snapshot(quantity=9, cash=5)], expected_account=ACCOUNT)
    bootstrap_ledger(
        h.ledger, broker=broker, account=ACCOUNT, execution_path=h.execution, run=h.run, now=NOW
    )
    assert h.ledger.view().cash == 10000 and h.ledger.view().positions == ()
    assert broker.calls == ["account"]


def test_old_session_remark_is_unmatched_and_kills_switch(tmp_path):
    h = setup(tmp_path)
    h.clock[0] += timedelta(days=1)
    run = h.run.model_copy(update={"run_id": "run-2", "cycle_date": h.clock[0].date()})
    broker = FakeBrokerReader([snapshot((order(h.intent),))], expected_account=ACCOUNT)
    result = service(h, broker).observe(run=run, gate=h.gate)
    assert result.suspend and result.reconciliation.requires_kill_switch
    assert h.kill.blocks_orders
    assert not h.ledger.view().broker_orders


def test_other_run_same_session_remark_is_unmatched(tmp_path):
    h = setup(tmp_path)
    run = h.run.model_copy(update={"run_id": "run-2"})
    recon = reconcile_views(h.ledger.view(), snapshot((order(h.intent),)), NOW, run=run)
    assert recon.requires_kill_switch


def test_no_cancellation_authorization_after_close(tmp_path):
    h = setup(tmp_path)
    h.clock[0] = NOW.replace(hour=16)
    broker = FakeBrokerReader([snapshot((order(h.intent),))], expected_account=ACCOUNT)
    assert not service(h, broker).observe(run=h.run, gate=h.gate).cancellation_requests


def test_next_session_reconciles_fills_without_manual_post_execution_call(tmp_path, monkeypatch):
    h, ledger, sync, broker = integration(tmp_path, monkeypatch)
    assert h.runner.run()["status"] == "completed"
    first = broker.source()
    h.clock.advance(86400)
    broker.source = lambda: replace(first, orders=(), observed_at=h.clock.now_et())
    run = h.runner.stamp.model_copy(
        update={"run_id": "next-run", "cycle_date": h.clock.now_et().date()}
    )
    reconciler = LedgerReconciler(ledger, account=ACCOUNT, now=h.clock.now_et, sync=sync)
    assert reconciler.reconcile(run=run, broker=broker).clean
    assert sorted(fill.cumulative_quantity for fill in ledger.view().fills) == [2, 4]


def integration(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "ops"))
    fixtures = importlib.import_module("test_cycle")
    h = fixtures.make_cycle(tmp_path)
    original_source = h.broker.order_source
    by_id = {i.intent_id: i for i in h.plan.intents}

    def source():
        results = tuple(
            replace(
                result,
                raw_metadata={
                    "intent_id": result.intent_id,
                    "symbol": by_id[result.intent_id].symbol,
                    "side": "BUY",
                    "order_quantity": result.filled_quantity,
                    "order_state": "filled",
                },
            )
            for result in original_source(h.clock.now_et().date())
        )
        positions = tuple(
            BrokerPosition(
                symbol=by_id[r.intent_id].symbol,
                quantity=r.filled_quantity,
                market_price=r.average_fill_price,
            )
            for r in results
        )
        return BrokerView(
            account=ACCOUNT,
            positions=positions,
            orders=results,
            cash=10000 - sum(r.filled_quantity * r.average_fill_price for r in results),
            observed_at=h.clock.now_et(),
        )

    ledger = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    broker = FakeBrokerReader([source()], expected_account=ACCOUNT, source=source)
    baseline_run = RunStamp(
        run_id="baseline",
        cycle_date=h.clock.now_et().date(),
        strategy_id=h.runtime.frozen.strategy_id,
        strategy_hash=h.runtime.frozen.strategy_hash,
        data_cutoff=h.kwargs["data_cutoff"],
    )
    bootstrap_ledger(
        ledger,
        broker=broker,
        account=ACCOUNT,
        execution_path=tmp_path / "execution.sqlite",
        run=baseline_run,
        now=h.clock.now_et(),
    )
    sync = LedgerSync(
        ledger, h.store, execution_path=tmp_path / "execution.sqlite", account=ACCOUNT
    )

    def observation_time():
        h.clock.advance(0.001)
        return h.clock.now_et()

    reconciler = LedgerReconciler(ledger, account=ACCOUNT, now=observation_time, sync=sync)
    h.kwargs.update(broker=broker, reconciler=reconciler)
    h.runner = CycleRunner(**h.kwargs)
    return h, ledger, sync, broker


def test_cycle_runner_uses_real_ledger_reconciler_and_broker_facts_through_s8(
    tmp_path, monkeypatch
):
    h, ledger, sync, broker = integration(tmp_path, monkeypatch)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    artifacts = h.runner.artifacts
    results = record_from_json(
        artifacts[ArtifactType.BROKER_RESULTS].payload, ArtifactType.BROKER_RESULTS
    )
    recon = record_from_json(
        artifacts[ArtifactType.RECONCILIATION].payload, ArtifactType.RECONCILIATION
    )
    assert {r.broker_order_id for r in results.results} == {"broker-0", "broker-1"}
    assert recon.clean
    assert h.store.verify_all() == 9
    assert sorted(fill.cumulative_quantity for fill in ledger.view().fills) == [2, 4]
    worker = PostExecutionService(
        ledger,
        broker=broker,
        account=ACCOUNT,
        execution_path=tmp_path / "execution.sqlite",
        kill_switch=h.runner.kill_switch,
        now=h.clock.now_et,
        sync=sync,
    )
    result = worker.observe(run=h.runner.stamp, gate=h.runner.confirm_gate)
    assert not result.suspend
    assert sorted(fill.cumulative_quantity for fill in ledger.view().fills) == [2, 4]
    before = len(h.api._sessions)
    h.runner = CycleRunner(**h.kwargs)
    assert h.runner.run()["run_id"] == summary["run_id"]
    assert len(h.api._sessions) == before


def test_lost_allow_response_blocks_cycle_on_restart_with_real_reconciler(tmp_path, monkeypatch):
    h, ledger, _, _ = integration(tmp_path, monkeypatch)
    original = h.runner._confirm

    def crash(event):
        assert original(event)[0]
        raise SystemExit("lost response after durable claim")

    h.runner._confirm = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    h.clock.advance(600)
    before = len(h.api._sessions)
    h.runner = CycleRunner(**h.kwargs)
    summary = h.runner.run()
    assert summary["status"] == "stopped", summary
    assert h.runtime.frozen.status is StrategyStatus.SUSPENDED
    assert len(h.api._sessions) == before
    assert not ledger.view().fills
    recon = record_from_json(
        h.runner.artifacts[ArtifactType.RECONCILIATION].payload, ArtifactType.RECONCILIATION
    )
    assert ReconBreakType.FILL_MISSING in {b.break_type for b in recon.breaks}


def test_historical_cancelled_fill_remains_projected_next_session(tmp_path):
    h = setup(tmp_path)
    broker = FakeBrokerReader(
        [snapshot((order(h.intent, filled=4, state="cancelled"),), quantity=4, cash=9600)],
        expected_account=ACCOUNT,
    )
    assert not service(h, broker).observe(run=h.run, gate=h.gate).suspend
    next_day = NOW + timedelta(days=1)
    fresh = replace(snapshot(quantity=4, cash=9600), observed_at=next_day)
    assert reconcile_views(h.ledger.view(), fresh, next_day).clean
