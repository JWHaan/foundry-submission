"""Pure reconciliation and the ledger adapter, without network or broker calls."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import ApprovedList, ApprovedOrder
from foundry.broker.reconcile import (
    BrokerView,
    LedgerReconciler,
    cash_rounding_allowance,
    fee_cap,
    infer_fee,
    reconcile_views,
)
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus, OrderSide
from foundry.domain.order import BrokerOrderResult, BrokerPosition, OrderIntent, PaperOrder
from foundry.domain.reconciliation import ReconBreakType, Reconciliation
from foundry.domain.risk import RiskDecision
from foundry.ledger.store import (
    FeeRecord,
    FillRecord,
    LedgerConflictError,
    LedgerStore,
    LedgerView,
    Submission,
)
from foundry.ops.interfaces import Reconciler

NOW = datetime(2026, 11, 18, 14, 30, tzinfo=UTC)
CYCLE = date(2026, 11, 18)
ET_ZONE = ZoneInfo("America/New_York")
ACCOUNT = PaperAccountContext(acc_id="paper-001", market=100, verified_paper=True)
OTHER = PaperAccountContext(acc_id="paper-999", market=100, verified_paper=True)
STATUS = {
    "working": BrokerOrderStatus.ACCEPTED,
    "filled": BrokerOrderStatus.FILLED,
    "cancelled": BrokerOrderStatus.REJECTED,
    "rejected": BrokerOrderStatus.REJECTED,
    "partial": BrokerOrderStatus.ACCEPTED,
    "unknown": BrokerOrderStatus.UNCERTAIN,
}


def run_stamp() -> RunStamp:
    return RunStamp(
        run_id="run-1",
        cycle_date=CYCLE,
        strategy_id="strat",
        strategy_hash="a" * 64,
        data_cutoff=date(2026, 11, 17),
    )


def make_intent(
    symbol: str = "AAPL", *, side: OrderSide = OrderSide.BUY, target: float = 4, current: float = 0
) -> OrderIntent:
    return OrderIntent(
        intent_id=f"intent_{symbol.lower()}",
        strategy_id="strat",
        symbol=symbol,
        side=side,
        target_qty=target,
        current_qty=current,
        delta_qty=target - current,
        reference_price=250.0,
        decision_timestamp=NOW - timedelta(hours=1),
        planned_execution_date=CYCLE,
        reason="test rebalance",
    )


def make_submission(intent: OrderIntent, *, age: timedelta = timedelta(minutes=1)) -> Submission:
    return Submission(intent_id=intent.intent_id, run_id="run-1", claimed_at=NOW - age)


def make_ledger(
    *,
    intents: tuple[OrderIntent, ...] = (),
    approved: tuple[PaperOrder, ...] = (),
    submissions: tuple[Submission, ...] = (),
    broker_orders: tuple[BrokerOrderResult, ...] = (),
    fills: tuple[FillRecord, ...] = (),
    positions: tuple[BrokerPosition, ...] = (),
    cash: float = 10_000.0,
    account: PaperAccountContext = ACCOUNT,
) -> LedgerView:
    return LedgerView(
        account=account,
        intents=intents,
        approved_orders=approved,
        submissions=submissions,
        broker_orders=broker_orders,
        fills=fills,
        positions=positions,
        cash=cash,
        snapshot_at=NOW,
    )


def owned_ledger(
    intent: OrderIntent,
    *,
    submissions: tuple[Submission, ...] | None = None,
    broker_orders: tuple[BrokerOrderResult, ...] = (),
    fills: tuple[FillRecord, ...] = (),
    positions: tuple[BrokerPosition, ...] = (),
    cash: float = 10_000.0,
) -> LedgerView:
    return make_ledger(
        intents=(intent,),
        approved=(PaperOrder.from_intent(intent),),
        submissions=(make_submission(intent),) if submissions is None else submissions,
        broker_orders=broker_orders,
        fills=fills,
        positions=positions,
        cash=cash,
    )


def meta(
    intent_id: str,
    *,
    symbol: str = "AAPL",
    side: str = "BUY",
    quantity: float = 4,
    state: str = "working",
) -> dict:
    return {
        "symbol": symbol,
        "side": side,
        "order_quantity": quantity,
        "order_state": state,
        "intent_id": intent_id,
    }


def make_order(
    intent_id: str = "intent_aapl",
    *,
    state: str = "working",
    filled: float | None = None,
    price: float | None = None,
    broker_order_id: str | None = "B1",
    status: BrokerOrderStatus | None = None,
    **meta_overrides: object,
) -> BrokerOrderResult:
    return BrokerOrderResult(
        intent_id=intent_id,
        status=status or STATUS[state],
        broker_order_id=broker_order_id,
        filled_quantity=filled,
        average_fill_price=price,
        raw_metadata=meta(intent_id, state=state, **meta_overrides),
        received_at=NOW,
    )


def make_broker(
    *,
    positions: tuple[BrokerPosition, ...] = (),
    orders: tuple[BrokerOrderResult, ...] = (),
    cash: float = 10_000.0,
    account: PaperAccountContext = ACCOUNT,
    observed_at: datetime = NOW,
) -> BrokerView:
    return BrokerView(
        account=account, positions=positions, orders=orders, cash=cash, observed_at=observed_at
    )


def aapl(quantity: float = 4.0) -> BrokerPosition:
    return BrokerPosition(symbol="AAPL", quantity=quantity, market_price=250.0)


def break_types(recon: Reconciliation) -> set[ReconBreakType]:
    return {b.break_type for b in recon.breaks}


# ------------------------------------------------------------------ pure


def test_clean_filled_order_projects_position_and_cash() -> None:
    intent = make_intent()
    recon = reconcile_views(
        owned_ledger(intent),
        make_broker(
            positions=(aapl(),),
            orders=(make_order(state="filled", filled=4, price=250),),
            cash=9_000.0,
        ),
        NOW,
    )
    assert recon.clean
    assert recon.positions_match and recon.orders_match
    assert recon.breaks == ()
    assert not recon.requires_kill_switch
    assert len(recon.broker_snapshot_sha256) == 64
    assert len(recon.ledger_snapshot_sha256) == 64


def test_partial_working_fill_is_own_fill_not_drift() -> None:
    intent = make_intent()
    recon = reconcile_views(
        owned_ledger(intent),
        make_broker(
            positions=(BrokerPosition(symbol="AAPL", quantity=2, market_price=250),),
            orders=(make_order(state="working", filled=2, price=250),),
            cash=9_500.0,
        ),
        NOW,
    )
    assert recon.clean
    assert recon.breaks == ()


def two_intent_ledger() -> LedgerView:
    aapl_intent = make_intent("AAPL")
    msft_intent = make_intent("MSFT")
    return make_ledger(
        intents=(aapl_intent, msft_intent),
        approved=(PaperOrder.from_intent(aapl_intent), PaperOrder.from_intent(msft_intent)),
        submissions=(make_submission(aapl_intent), make_submission(msft_intent)),
    )


def test_unknown_code_zero_fill_beside_a_filled_order_reconciles_clean() -> None:
    recon = reconcile_views(
        two_intent_ledger(),
        make_broker(
            positions=(aapl(),),
            orders=(
                make_order(
                    "intent_aapl", state="filled", filled=4, price=250, broker_order_id="B1"
                ),
                make_order(
                    "intent_msft",
                    state="unknown",
                    broker_order_id="B2",
                    symbol="MSFT",
                ),
            ),
            cash=9_000.0,
        ),
        NOW,
    )
    assert recon.clean
    assert recon.breaks == ()
    assert ReconBreakType.FILL_MISSING not in break_types(recon)


def test_partial_unknown_code_fill_is_reflected_in_positions() -> None:
    orders = (
        make_order("intent_aapl", state="filled", filled=4, price=250, broker_order_id="B1"),
        make_order(
            "intent_msft",
            state="partial",
            filled=2,
            price=300,
            broker_order_id="B2",
            symbol="MSFT",
        ),
    )
    msft = BrokerPosition(symbol="MSFT", quantity=2, market_price=300)
    recon = reconcile_views(
        two_intent_ledger(),
        make_broker(positions=(aapl(), msft), orders=orders, cash=8_400.0),
        NOW,
    )
    assert recon.clean
    assert recon.positions_match
    assert recon.breaks == ()

    without_fill = reconcile_views(
        two_intent_ledger(),
        make_broker(positions=(aapl(),), orders=orders, cash=8_400.0),
        NOW,
    )
    assert not without_fill.positions_match


def test_durable_historical_fill_projects_holdings() -> None:
    intent = make_intent()
    ledger = owned_ledger(
        intent,
        submissions=(make_submission(intent, age=timedelta(minutes=30)),),
        broker_orders=(make_order(state="cancelled", filled=2, price=250),),
        fills=(
            FillRecord(
                broker_order_id="B1",
                intent_id=intent.intent_id,
                cumulative_quantity=2,
                cumulative_notional=500.0,
                observed_at=NOW - timedelta(minutes=5),
            ),
        ),
    )
    recon = reconcile_views(
        ledger,
        make_broker(
            positions=(BrokerPosition(symbol="AAPL", quantity=2, market_price=250),),
            cash=9_500.0,
        ),
        NOW,
    )
    assert recon.clean
    assert ReconBreakType.FILL_MISSING not in break_types(recon)


def test_position_drift_breaks() -> None:
    intent = make_intent()
    recon = reconcile_views(
        owned_ledger(intent),
        make_broker(
            positions=(BrokerPosition(symbol="AAPL", quantity=3, market_price=250),),
            orders=(make_order(state="working", filled=2, price=250),),
            cash=9_500.0,
        ),
        NOW,
    )
    assert not recon.positions_match
    assert not recon.clean and recon.requires_suspend
    assert ReconBreakType.POSITION_MISMATCH in break_types(recon)
    assert not recon.requires_kill_switch


def _one_fill_cash(cash: float) -> Reconciliation:
    """2 AAPL filled at 250 from a projected 9,500 cash, with broker cash as given."""

    return reconcile_views(
        owned_ledger(make_intent()),
        make_broker(
            positions=(BrokerPosition(symbol="AAPL", quantity=2, market_price=250),),
            orders=(make_order(state="working", filled=2, price=250),),
            cash=cash,
        ),
        NOW,
    )


def test_cash_drift_is_not_forgiven() -> None:
    # Previously 9,500.01 broke under the 1e-6 tolerance. One fill's cent-rounding
    # allowance is 0.025, so the drift must exceed that to break.
    recon = _one_fill_cash(9_500.50)
    assert recon.positions_match
    assert ReconBreakType.CASH_MISMATCH in break_types(recon)
    assert not recon.clean


def test_cent_rounding_above_projection_is_clean() -> None:
    recon = _one_fill_cash(9_500.004)
    assert recon.positions_match
    assert recon.clean, break_types(recon)


def test_cash_above_projection_beyond_cent_rounding_breaks() -> None:
    recon = _one_fill_cash(9_500.50)
    assert break_types(recon) == {ReconBreakType.CASH_MISMATCH}


def test_cash_rounding_allowance_grows_with_fills_and_is_a_few_cents() -> None:
    assert cash_rounding_allowance(0) == Decimal("0.02")
    assert cash_rounding_allowance(1) == Decimal("0.025")
    assert cash_rounding_allowance(10) == Decimal("0.07")


def _ten_fills(cash_offset: float) -> Reconciliation:
    """Ten 1-share AAPL fills at 250 from 10,000; broker cash is projected + offset."""

    intents = tuple(
        replace(make_intent(), intent_id=f"intent_{i}", target_qty=1, delta_qty=1)
        for i in range(10)
    )
    approved = tuple(PaperOrder.from_intent(intent) for intent in intents)
    submissions = tuple(make_submission(intent) for intent in intents)
    orders = tuple(
        make_order(
            intent.intent_id,
            state="filled",
            filled=1,
            price=250,
            broker_order_id=f"B{i}",
            quantity=1,
        )
        for i, intent in enumerate(intents)
    )
    ledger = make_ledger(intents=intents, approved=approved, submissions=submissions)
    broker = make_broker(
        positions=(BrokerPosition(symbol="AAPL", quantity=10, market_price=250),),
        orders=orders,
        cash=Decimal("7500") + cash_offset,
    )
    return reconcile_views(ledger, broker, NOW)


def test_many_fills_allow_proportionally_more_rounding() -> None:
    limit = cash_rounding_allowance(10)  # 0.07
    assert _ten_fills(limit - Decimal("0.005")).clean
    assert ReconBreakType.CASH_MISMATCH in break_types(_ten_fills(limit + Decimal("0.005")))


def test_claim_absent_at_nine_fifty_nine_is_quiet() -> None:
    intent = make_intent()
    ledger = owned_ledger(
        intent, submissions=(make_submission(intent, age=timedelta(minutes=9, seconds=59)),)
    )
    recon = reconcile_views(ledger, make_broker(), NOW)
    assert recon.clean
    assert ReconBreakType.FILL_MISSING not in break_types(recon)


def test_claim_absent_at_ten_minutes_is_fill_missing() -> None:
    intent = make_intent()
    ledger = owned_ledger(intent, submissions=(make_submission(intent, age=timedelta(minutes=10)),))
    recon = reconcile_views(ledger, make_broker(), NOW)
    assert not recon.orders_match
    assert ReconBreakType.FILL_MISSING in break_types(recon)
    assert not recon.clean


def test_foreign_order_requires_kill_switch() -> None:
    ledger = owned_ledger(make_intent())
    recon = reconcile_views(
        ledger,
        make_broker(orders=(make_order("intent_intruder", broker_order_id="B9"),)),
        NOW,
    )
    assert recon.requires_kill_switch
    assert recon.unmatched_broker_orders == ("B9",)
    assert ReconBreakType.UNMATCHED_BROKER_ORDER in break_types(recon)
    assert not recon.clean


def test_unclaimed_known_intent_is_unmatched() -> None:
    intent = make_intent()
    ledger = owned_ledger(intent, submissions=())
    recon = reconcile_views(ledger, make_broker(orders=(make_order(broker_order_id="B7"),)), NOW)
    assert recon.requires_kill_switch
    assert recon.unmatched_broker_orders == ("B7",)
    assert ReconBreakType.UNMATCHED_BROKER_ORDER in break_types(recon)


def test_recorded_terminal_order_absent_later_does_not_fill_missing() -> None:
    intent = make_intent()
    recorded = make_order(state="cancelled", filled=2, price=250)
    ledger = owned_ledger(
        intent,
        submissions=(make_submission(intent, age=timedelta(minutes=30)),),
        broker_orders=(recorded,),
        fills=(
            FillRecord(
                broker_order_id="B1",
                intent_id=intent.intent_id,
                cumulative_quantity=2,
                cumulative_notional=500.0,
                observed_at=NOW - timedelta(minutes=20),
            ),
        ),
    )
    recon = reconcile_views(
        ledger,
        make_broker(
            positions=(BrokerPosition(symbol="AAPL", quantity=2, market_price=250),),
            cash=9_500.0,
        ),
        NOW,
    )
    assert recon.clean
    assert ReconBreakType.FILL_MISSING not in break_types(recon)
    assert ReconBreakType.ORDER_ORPHAN not in break_types(recon)


def test_invalid_metadata_is_orphan_or_unmatched() -> None:
    intent = make_intent()
    inconsistent = make_order(
        state="filled", filled=4, price=250, status=BrokerOrderStatus.ACCEPTED
    )
    recon = reconcile_views(owned_ledger(intent), make_broker(orders=(inconsistent,)), NOW)
    assert ReconBreakType.ORDER_ORPHAN in break_types(recon)
    assert not recon.clean

    wrong_qty = make_order(state="working", quantity=7)
    recon = reconcile_views(owned_ledger(intent), make_broker(orders=(wrong_qty,)), NOW)
    assert ReconBreakType.ORDER_ORPHAN in break_types(recon)

    no_remark = BrokerOrderResult(
        intent_id="unknown",
        status=BrokerOrderStatus.ACCEPTED,
        broker_order_id="B3",
        raw_metadata="not-a-mapping",
        received_at=NOW,
    )
    recon = reconcile_views(owned_ledger(intent), make_broker(orders=(no_remark,)), NOW)
    assert recon.requires_kill_switch
    assert ReconBreakType.UNMATCHED_BROKER_ORDER in break_types(recon)


def test_fill_regressions_conflicts_duplicates_and_overfills() -> None:
    intent = make_intent()
    stored = FillRecord(
        broker_order_id="B1",
        intent_id=intent.intent_id,
        cumulative_quantity=4,
        cumulative_notional=1_000.0,
        observed_at=NOW - timedelta(minutes=3),
    )
    regressed = reconcile_views(
        owned_ledger(intent, fills=(stored,)),
        make_broker(orders=(make_order(state="working", filled=2, price=250),)),
        NOW,
    )
    assert ReconBreakType.ORDER_ORPHAN in break_types(regressed)

    repriced = reconcile_views(
        owned_ledger(
            intent,
            fills=(
                FillRecord(
                    broker_order_id="B1",
                    intent_id=intent.intent_id,
                    cumulative_quantity=2,
                    cumulative_notional=500.0,
                    observed_at=NOW - timedelta(minutes=3),
                ),
            ),
        ),
        make_broker(orders=(make_order(state="working", filled=2, price=260),)),
        NOW,
    )
    assert ReconBreakType.ORDER_ORPHAN in break_types(repriced)

    duplicate = reconcile_views(
        owned_ledger(intent),
        make_broker(
            orders=(
                make_order(state="working"),
                make_order(state="working", broker_order_id="B1"),
            )
        ),
        NOW,
    )
    assert ReconBreakType.ORDER_ORPHAN in break_types(duplicate)

    overfill = reconcile_views(
        owned_ledger(intent),
        make_broker(orders=(make_order(state="filled", filled=6, price=250, quantity=6),)),
        NOW,
    )
    assert ReconBreakType.ORDER_ORPHAN in break_types(overfill)

    uncertain = make_order(state="working", filled=1, price=250, status=BrokerOrderStatus.UNCERTAIN)
    recon = reconcile_views(owned_ledger(intent), make_broker(orders=(uncertain,)), NOW)
    assert ReconBreakType.ORDER_ORPHAN in break_types(recon)


def test_recorded_broker_id_reassignment_is_orphan() -> None:
    intent = make_intent()
    ledger = owned_ledger(
        intent, broker_orders=(make_order(state="working", broker_order_id="B1"),)
    )
    recon = reconcile_views(
        ledger,
        make_broker(orders=(make_order(state="working", broker_order_id="B2"),)),
        NOW,
    )
    assert ReconBreakType.ORDER_ORPHAN in break_types(recon)


def test_snapshot_hashes_are_order_independent() -> None:
    aapl = make_intent("AAPL")
    msft = make_intent("MSFT")
    fills = (
        FillRecord(
            broker_order_id="B1",
            intent_id=aapl.intent_id,
            cumulative_quantity=4,
            cumulative_notional=1_000.0,
            observed_at=NOW - timedelta(minutes=2),
        ),
        FillRecord(
            broker_order_id="B2",
            intent_id=msft.intent_id,
            cumulative_quantity=2,
            cumulative_notional=1_000.0,
            observed_at=NOW - timedelta(minutes=2),
        ),
    )
    intents = (aapl, msft)
    approved = (PaperOrder.from_intent(aapl), PaperOrder.from_intent(msft))
    submissions = (make_submission(aapl), make_submission(msft))
    broker = make_broker(
        positions=(
            BrokerPosition(symbol="AAPL", quantity=4, market_price=250),
            BrokerPosition(symbol="MSFT", quantity=2, market_price=500),
        ),
        orders=(),
        cash=8_000.0,
    )
    first = reconcile_views(
        make_ledger(
            intents=intents,
            approved=approved,
            submissions=submissions,
            fills=fills,
            positions=(),
            cash=10_000.0,
        ),
        broker,
        NOW,
    )
    second = reconcile_views(
        make_ledger(
            intents=tuple(reversed(intents)),
            approved=tuple(reversed(approved)),
            submissions=tuple(reversed(submissions)),
            fills=tuple(reversed(fills)),
            positions=(),
            cash=10_000.0,
        ),
        broker,
        NOW,
    )
    assert first.ledger_snapshot_sha256 == second.ledger_snapshot_sha256
    assert first.broker_snapshot_sha256 == second.broker_snapshot_sha256
    assert first.clean and second.clean
    changed = reconcile_views(
        make_ledger(
            intents=intents,
            approved=approved,
            submissions=submissions,
            fills=fills,
            cash=10_000.0,
        ),
        make_broker(orders=(), cash=8_000.01),
        NOW,
    )
    assert changed.broker_snapshot_sha256 != first.broker_snapshot_sha256
    assert changed.ledger_snapshot_sha256 == first.ledger_snapshot_sha256


def test_invalid_inputs_fail_closed() -> None:
    with pytest.raises(TypeError):
        reconcile_views(None, make_broker(), NOW)  # type: ignore[arg-type]

    missing_cash = SimpleNamespace(
        account=ACCOUNT,
        intents=(),
        approved_orders=(),
        submissions=(),
        broker_orders=(),
        fills=(),
        positions=(),
        snapshot_at=NOW,
    )
    with pytest.raises(TypeError):
        reconcile_views(missing_cash, make_broker(), NOW)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        reconcile_views(make_ledger(cash=float("nan")), make_broker(), NOW)

    with pytest.raises(ValueError):
        reconcile_views(make_ledger(), make_broker(), NOW.replace(tzinfo=None))

    with pytest.raises(ValueError):
        reconcile_views(make_ledger(), make_broker(account=OTHER), NOW)


# ----------------------------------------------------------------- class


class FakeStore:
    def __init__(self, view: LedgerView, events: list[str]) -> None:
        self._view = view
        self._events = events

    def view(self) -> LedgerView:
        self._events.append("view")
        return self._view

    def record_snapshot(self, **kwargs) -> None:
        pass

    def record_event(self, **kwargs) -> None:
        pass

    def record_broker_order(self, *args, **kwargs) -> None:
        pass

    def record_fill(self, *args, **kwargs) -> None:
        pass


class RecordingBroker:
    def __init__(self, *, view: BrokerView, events: list[str]) -> None:
        self.view = view
        self.events = events

    def account(self) -> PaperAccountContext:
        self.events.append("account")
        return self.view.account

    def positions(self) -> tuple[BrokerPosition, ...]:
        self.events.append("positions")
        return self.view.positions

    def orders(self, session: date) -> tuple[BrokerOrderResult, ...]:
        self.events.append(f"orders:{session.isoformat()}")
        return self.view.orders

    def cash(self) -> float:
        self.events.append("cash")
        return self.view.cash


def test_class_satisfies_protocol_and_checks_account_first() -> None:
    intent = make_intent()
    ledger = owned_ledger(intent)
    events: list[str] = []
    store = FakeStore(ledger, events)
    broker = RecordingBroker(view=make_broker(), events=events)
    reconciler = LedgerReconciler(store, account=ACCOUNT, now=lambda: NOW)
    assert isinstance(reconciler, Reconciler)

    recon = reconciler.reconcile(run=run_stamp(), broker=broker)
    assert recon.clean
    assert events[0] == "account"
    assert events[1] == "view"
    assert events[2:] == ["positions", "orders:2026-11-18", "cash"]
    assert store._view is ledger


def test_class_sync_hook_runs_before_ledger_view() -> None:
    intent = make_intent()
    ledger = owned_ledger(intent)
    events: list[str] = []

    def sync(run: RunStamp) -> None:
        events.append(f"sync:{run.cycle_date.isoformat()}")

    store = FakeStore(ledger, events)
    broker = RecordingBroker(view=make_broker(), events=events)
    reconciler = LedgerReconciler(store, account=ACCOUNT, now=lambda: NOW, sync=sync)
    assert reconciler.reconcile(run=run_stamp(), broker=broker).clean
    assert events[:2] == ["account", "sync:2026-11-18"]


def test_class_stops_before_other_reads_on_account_mismatch() -> None:
    intent = make_intent()
    events: list[str] = []
    store = FakeStore(owned_ledger(intent), events)
    broker = RecordingBroker(view=make_broker(account=OTHER), events=events)
    reconciler = LedgerReconciler(store, account=ACCOUNT, now=lambda: NOW)
    with pytest.raises(ValueError):
        reconciler.reconcile(run=run_stamp(), broker=broker)
    assert events == ["account"]
    assert "view" not in events

    events.clear()
    view = owned_ledger(intent)
    ledger_mismatch = FakeStore(
        make_ledger(
            intents=view.intents,
            approved=view.approved_orders,
            submissions=view.submissions,
            broker_orders=view.broker_orders,
            fills=view.fills,
            positions=view.positions,
            cash=view.cash,
            account=OTHER,
        ),
        events,
    )
    reconciler = LedgerReconciler(ledger_mismatch, account=ACCOUNT, now=lambda: NOW)
    broker = RecordingBroker(view=make_broker(), events=events)
    with pytest.raises(ValueError):
        reconciler.reconcile(run=run_stamp(), broker=broker)
    assert events == ["account", "view"]
    assert "positions" not in events


def test_working_order_after_the_close_breaks() -> None:
    # Placement orders are intraday-only; one still working after the close means the
    # expiry assumption failed, so reconciliation must stop the next cycle.
    intent = make_intent()
    after = datetime.combine(CYCLE, time(16, 5), ET_ZONE)
    broker = make_broker(
        positions=(BrokerPosition(symbol="AAPL", quantity=2, market_price=250),),
        orders=(make_order(state="working", filled=2, price=250),),
        cash=9_500.0,
        observed_at=after,
    )
    during = reconcile_views(
        owned_ledger(intent), replace(broker, observed_at=NOW), NOW, run=run_stamp()
    )
    assert ReconBreakType.ORDER_ORPHAN not in break_types(during)
    late = reconcile_views(owned_ledger(intent), broker, after, run=run_stamp())
    assert ReconBreakType.ORDER_ORPHAN in break_types(late)
    assert any("still working after the close" in b.detail for b in late.breaks)
    assert late.requires_suspend


# ------------------------------------------------------------------ fees


def _filled(cash: float, *, fees: tuple[FeeRecord, ...] = (), **order: object):
    """4 AAPL bought at 250 from 10,000: cash projects to 9,000 before any fee."""

    intent = make_intent()
    ledger = replace(owned_ledger(intent), fees=fees)
    broker = make_broker(
        positions=(aapl(),),
        orders=(make_order(state="filled", filled=4, price=250, **order),),
        cash=cash,
    )
    return ledger, broker


def test_shortfall_on_a_fresh_fill_is_inferred_as_its_fee() -> None:
    ledger, broker = _filled(8_999.01)
    assert break_types(reconcile_views(ledger, broker, NOW)) == {ReconBreakType.CASH_MISMATCH}
    fee = infer_fee(ledger, broker, NOW)
    assert fee is not None
    assert (fee.broker_order_ids, fee.amount, fee.source) == (
        ("B1",),
        Decimal("0.99"),
        "cash_delta",
    )
    assert reconcile_views(replace(ledger, fees=(fee,)), broker, NOW).clean


def test_recorded_fee_is_subtracted_and_not_inferred_again() -> None:
    fee = FeeRecord(broker_order_ids=("B1",), amount=0.99, observed_at=NOW)
    ledger, broker = _filled(8_999.01, fees=(fee,))
    assert reconcile_views(ledger, broker, NOW).clean
    assert infer_fee(ledger, broker, NOW) is None


@pytest.mark.parametrize(
    ("cash", "why"),
    [
        (9_000.50, "cash above the projection is never a fee"),
        (
            Decimal("9000") - fee_cap(Decimal("1000")) - Decimal("0.01"),
            "shortfall above the per-fill cap",
        ),
    ],
)
def test_cash_breaks_that_are_not_fees_stay_breaks(cash: float, why: str) -> None:
    ledger, broker = _filled(cash)
    assert infer_fee(ledger, broker, NOW) is None, why
    assert ReconBreakType.CASH_MISMATCH in break_types(reconcile_views(ledger, broker, NOW))


def test_no_fee_is_inferred_alongside_another_break() -> None:
    intent = make_intent()
    broker = make_broker(
        positions=(aapl(3.0),),
        orders=(make_order(state="filled", filled=4, price=250),),
        cash=8_999.01,
    )
    assert infer_fee(owned_ledger(intent), broker, NOW) is None


def test_shortfall_with_every_fill_already_charged_stays_a_break() -> None:
    fee = FeeRecord(broker_order_ids=("B1",), amount=0.99, observed_at=NOW)
    ledger, broker = _filled(8_998.02, fees=(fee,))
    assert infer_fee(ledger, broker, NOW) is None
    assert not reconcile_views(ledger, broker, NOW).clean


def test_reconciler_records_the_inferred_fee_then_reconciles_clean() -> None:
    ledger, broker_view = _filled(8_999.01)
    recorded: list[tuple[FeeRecord, tuple[str, ...]]] = []

    class FeeStore(FakeStore):
        def record_fee(self, fee: FeeRecord, *, intent_ids: tuple[str, ...]) -> None:
            recorded.append((fee, intent_ids))
            self._view = replace(self._view, fees=(*self._view.fees, fee))

    store = FeeStore(ledger, [])
    broker = RecordingBroker(view=broker_view, events=[])
    recon = LedgerReconciler(store, account=ACCOUNT, now=lambda: NOW).reconcile(
        run=run_stamp(), broker=broker
    )
    assert recon.clean
    ((fee, intents),) = recorded
    assert fee.amount == Decimal("0.99") and intents == ("intent_aapl",)


def _topped_up(cash: float, *, filled: float = 4, stored: float = 2):
    """2 of 4 AAPL already costed with a $0.99 fee; the broker now reports ``filled``."""

    intent = make_intent()
    fee = FeeRecord(broker_order_ids=("B1",), amount=0.99, observed_at=NOW)
    ledger = replace(
        owned_ledger(
            intent,
            fills=(FillRecord("B1", intent.intent_id, stored, stored * 250.0, NOW),),
        ),
        fees=(fee,),
    )
    state = "filled" if filled == 4 else "working"
    broker = make_broker(
        positions=(aapl(filled),),
        orders=(make_order(state=state, filled=filled, price=250),),
        cash=cash,
    )
    return ledger, broker


def test_further_fee_is_inferred_when_a_charged_order_fills_more() -> None:
    ledger, broker = _topped_up(8_998.02)
    assert break_types(reconcile_views(ledger, broker, NOW)) == {ReconBreakType.CASH_MISMATCH}
    fee = infer_fee(ledger, broker, NOW)
    assert fee is not None
    assert (fee.broker_order_ids, fee.amount) == (("B1",), Decimal("0.99"))
    assert reconcile_views(replace(ledger, fees=(*ledger.fees, fee)), broker, NOW).clean


def test_further_fee_is_capped_on_the_newly_filled_notional_only() -> None:
    intent = make_intent(target=4_000)
    order = make_order(state="filled", filled=4_000, price=250, quantity=4_000)
    fee = FeeRecord(broker_order_ids=("B1",), amount=0.99, observed_at=NOW)
    ledger = replace(
        owned_ledger(
            intent, fills=(FillRecord("B1", intent.intent_id, 2_000, 500_000.0, NOW),), cash=2e6
        ),
        fees=(fee,),
    )
    projected = Decimal("2000000") - Decimal("1000000") - Decimal("0.99")
    new_cap = fee_cap(500_000.0)
    assert fee_cap(1_000_000.0) > new_cap + Decimal("1")

    def view(cash: float) -> BrokerView:
        return make_broker(positions=(aapl(4_000.0),), orders=(order,), cash=cash)

    assert infer_fee(ledger, view(projected - new_cap + Decimal("0.5")), NOW) is not None
    assert infer_fee(ledger, view(projected - new_cap - Decimal("0.5")), NOW) is None


def test_charged_order_without_a_new_fill_is_never_charged_again() -> None:
    ledger, broker = _topped_up(9_498.02, filled=2)
    assert break_types(reconcile_views(ledger, broker, NOW)) == {ReconBreakType.CASH_MISMATCH}
    assert infer_fee(ledger, broker, NOW) is None


def test_reconciler_keeps_the_cash_break_when_the_ledger_rejects_a_further_fee() -> None:
    ledger, broker_view = _topped_up(8_998.02)
    attempted: list[FeeRecord] = []

    class RejectingStore(FakeStore):
        def record_fee(self, fee: FeeRecord, *, intent_ids: tuple[str, ...]) -> None:
            attempted.append(fee)
            raise LedgerConflictError("event 'fee:B1' already exists with different content")

    recon = LedgerReconciler(
        RejectingStore(ledger, []), account=ACCOUNT, now=lambda: NOW
    ).reconcile(run=run_stamp(), broker=RecordingBroker(view=broker_view, events=[]))
    assert len(attempted) == 1
    assert break_types(recon) == {ReconBreakType.CASH_MISMATCH}


def test_reconciler_does_not_swallow_a_conflict_on_a_first_fee() -> None:
    ledger, broker_view = _filled(8_999.01)

    class RejectingStore(FakeStore):
        def record_fee(self, fee: FeeRecord, *, intent_ids: tuple[str, ...]) -> None:
            raise LedgerConflictError("conflict")

    reconciler = LedgerReconciler(RejectingStore(ledger, []), account=ACCOUNT, now=lambda: NOW)
    with pytest.raises(LedgerConflictError):
        reconciler.reconcile(run=run_stamp(), broker=RecordingBroker(view=broker_view, events=[]))


def test_reconciler_records_a_further_fee_when_the_ledger_accepts_it() -> None:
    ledger, broker_view = _topped_up(8_998.02)

    class FeeStore(FakeStore):
        def record_fee(self, fee: FeeRecord, *, intent_ids: tuple[str, ...]) -> None:
            self._view = replace(self._view, fees=(*self._view.fees, fee))

    store = FeeStore(ledger, [])
    recon = LedgerReconciler(store, account=ACCOUNT, now=lambda: NOW).reconcile(
        run=run_stamp(), broker=RecordingBroker(view=broker_view, events=[])
    )
    assert recon.clean
    assert [f.amount for f in store.view().fees] == [Decimal("0.99"), Decimal("0.99")]


def real_store(tmp_path: Path, intent: OrderIntent, *, cash: float = 10_000.0) -> LedgerStore:
    """A durable ledger seeded through the public writers, baseline included."""

    store = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    store.record_snapshot(
        positions=(),
        cash=cash,
        observed_at=NOW - timedelta(minutes=30),
        run_id="run-1",
    )
    store.record_intent(intent, run_id="run-1")
    store.record_approval(
        ApprovedList(
            orders=(
                ApprovedOrder(
                    order=PaperOrder.from_intent(intent),
                    planned_qty=intent.quantity,
                    auditor_verdict="approve",
                    engine=RiskDecision(
                        intent_id=intent.intent_id,
                        allowed=True,
                        checks=(),
                        blocked_reason=None,
                    ),
                ),
            )
        ),
        run_id="run-1",
        now=NOW - timedelta(minutes=20),
    )
    store.record_submission(
        intent.intent_id, run_id="run-1", claimed_at=NOW - timedelta(minutes=15)
    )
    return store


def test_multi_fill_order_records_a_fee_per_fill_and_stays_clean(tmp_path: Path) -> None:
    # A marketable limit order filled in parts is charged per execution: each new
    # cumulative fill generation carries its own fee event, so cash reconciles
    # exactly instead of breaking on the second charge (Finding #10).
    intent = make_intent()
    store = real_store(tmp_path, intent)
    clock = [NOW]
    reconciler = LedgerReconciler(store, account=ACCOUNT, now=lambda: clock[0])
    broker = RecordingBroker(
        view=make_broker(
            positions=(aapl(2.0),),
            orders=(make_order(state="working", filled=2, price=250),),
            cash=9_499.01,
        ),
        events=[],
    )
    first = reconciler.reconcile(run=run_stamp(), broker=broker)
    assert first.clean, first.breaks
    assert [fee.amount for fee in store.view().fees] == [Decimal("0.99")]
    assert [fill.cumulative_quantity for fill in store.view().fills] == [2.0]

    # The same order fills the remaining 2 shares and is charged a second $0.99:
    # a distinct fee event, not an append-only conflict, and cash reconciles.
    broker.view = make_broker(
        positions=(aapl(4.0),),
        orders=(make_order(state="filled", filled=4, price=250),),
        cash=8_998.02,
    )
    clock[0] = NOW + timedelta(minutes=2)
    second = reconciler.reconcile(run=run_stamp(), broker=broker)
    assert second.clean, second.breaks
    fees = store.view().fees
    assert [fee.amount for fee in fees] == [Decimal("0.99"), Decimal("0.99")]
    assert len({fee.event_id for fee in fees}) == 2
    assert [fill.cumulative_quantity for fill in store.view().fills] == [4.0]
    assert not second.requires_suspend

    # Re-observing identical broker truth is idempotent: no third charge.
    replay = reconciler.reconcile(run=run_stamp(), broker=broker)
    assert replay.clean
    assert len(store.view().fees) == 2

    # Cash short of every recorded fill and fee is still a real break: a further
    # unexplained delta is never absorbed as another fee.
    broker.view = make_broker(
        positions=(aapl(4.0),),
        orders=(make_order(state="filled", filled=4, price=250),),
        cash=8_997.0,
    )
    clock[0] = NOW + timedelta(minutes=3)
    broken = reconciler.reconcile(run=run_stamp(), broker=broker)
    assert break_types(broken) == {ReconBreakType.CASH_MISMATCH}
    assert broken.requires_suspend
    assert len(store.view().fees) == 2


def test_eod_run_id_matches_the_cycle_runs_claims_only_in_session_scope() -> None:
    # 11-24: EOD reconciles under "eod-<date>" while every claim belongs to the cycle
    # run. Run-scoped matching made all 69 orders "unmatched" and tripped the kill
    # switch on a clean day; session scope matches the session's claims.
    intent = make_intent()
    ledger = owned_ledger(intent)
    broker = make_broker(
        positions=(aapl(),),
        orders=(make_order(state="filled", filled=4, price=250),),
        cash=9_000.0,
    )
    eod = run_stamp().model_copy(update={"run_id": "eod-2026-11-18"})
    strict = reconcile_views(ledger, broker, NOW, run=eod)
    assert strict.requires_kill_switch  # the old behaviour, still right inside S8
    scoped = reconcile_views(ledger, broker, NOW, run=eod, session_scope=True)
    assert scoped.clean and not scoped.requires_kill_switch
    # Session scope still refuses an order planned for another session.
    other_day = eod.model_copy(update={"cycle_date": eod.cycle_date + timedelta(days=1)})
    assert not reconcile_views(ledger, broker, NOW, run=other_day, session_scope=True).clean


def test_absent_claim_after_the_close_is_not_a_missing_fill() -> None:
    # 11-24: four REIT shorts were refused by the broker before any order existed.
    # After the close an intraday claim with no order can no longer execute.
    intent = make_intent()
    ledger = owned_ledger(intent, submissions=(make_submission(intent, age=timedelta(hours=7)),))
    after_close = datetime.combine(CYCLE, time(16, 30), ZoneInfo("America/New_York"))
    run = run_stamp()
    recon = reconcile_views(ledger, make_broker(observed_at=after_close), after_close, run=run)
    assert ReconBreakType.FILL_MISSING not in break_types(recon)
    # Before the close the same absence still breaks once the grace has passed.
    assert ReconBreakType.FILL_MISSING in break_types(reconcile_views(ledger, make_broker(), NOW))


def test_absent_claim_from_a_closed_earlier_session_is_quiet_before_todays_close() -> None:
    # 11-27: the 07:33 pre-trade guard re-raised the four refused 11-24 REIT shorts as
    # fill_missing, because the after-close rule looked at the guard run's session (not
    # yet closed) rather than the claim's own session (closed three days earlier).
    intent = make_intent()  # planned for CYCLE (11-18)
    ledger = owned_ledger(intent, submissions=(make_submission(intent, age=timedelta(days=1)),))
    next_morning = datetime.combine(date(2026, 11, 19), time(7, 33), ET_ZONE)
    guard = run_stamp().model_copy(update={"run_id": "run-2", "cycle_date": date(2026, 11, 19)})
    recon = reconcile_views(ledger, make_broker(observed_at=next_morning), next_morning, run=guard)
    assert ReconBreakType.FILL_MISSING not in break_types(recon)
    assert recon.clean, recon.breaks
    # Without a run the claim's own session still decides.
    assert reconcile_views(ledger, make_broker(observed_at=next_morning), next_morning).clean
    # A claim of the guard's own, still-open session still breaks after the grace.
    today = replace(intent, planned_execution_date=date(2026, 11, 19))
    same_day = owned_ledger(
        today, submissions=(make_submission(today, age=timedelta(minutes=-60)),)
    )
    later = next_morning + timedelta(hours=3)
    assert ReconBreakType.FILL_MISSING in break_types(
        reconcile_views(same_day, make_broker(observed_at=later), later, run=guard)
    )


def test_decimal_stored_fill_and_cash_reconcile_without_float_division() -> None:
    intent = make_intent()
    fill = FillRecord(
        broker_order_id="B1",
        intent_id=intent.intent_id,
        cumulative_quantity=Decimal("3"),
        cumulative_notional=Decimal("0.3"),
        observed_at=NOW - timedelta(minutes=1),
    )
    ledger = owned_ledger(intent, fills=(fill,))
    broker = make_broker(
        positions=(BrokerPosition(symbol="AAPL", quantity=3, market_price=Decimal("0.1")),),
        orders=(make_order(state="working", filled=3, price=0.1),),
        cash=Decimal("9999.7"),
    )

    recon = reconcile_views(ledger, broker, NOW)

    assert recon.clean, recon.breaks
    assert isinstance(broker.cash, Decimal)
    assert broker.cash == Decimal("9999.7")


def test_inferred_fee_is_decimal_and_exact() -> None:
    ledger, broker = _filled(Decimal("8999.01"))

    fee = infer_fee(ledger, broker, NOW)

    assert fee is not None
    assert isinstance(fee.amount, Decimal)
    assert fee.amount == Decimal("0.99")
