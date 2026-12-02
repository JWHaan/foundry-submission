"""Offline ledger tests: durable facts, append-only conflicts, baseline integrity."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    BlockedOrder,
    BlockReason,
)
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus, OrderSide
from foundry.core.errors import PersistenceError
from foundry.domain.order import BrokerOrderResult, BrokerPosition, OrderIntent, PaperOrder
from foundry.domain.risk import RiskDecision
from foundry.ledger import (
    FeeCover,
    FeeRecord,
    FillRecord,
    LedgerConflictError,
    LedgerStore,
    Submission,
    snapshot_digest,
)

ACCOUNT = PaperAccountContext(acc_id="paper-ledger-test", market=100, verified_paper=True)
OTHER_ACCOUNT = PaperAccountContext(acc_id="paper-ledger-other", market=100, verified_paper=True)
T0 = datetime(2026, 11, 19, 14, 0, tzinfo=UTC)
T1 = T0 + timedelta(minutes=1)
T2 = T0 + timedelta(minutes=2)
SESSION = date(2026, 11, 19)


def make_intent(
    intent_id: str = "intent_alpha",
    *,
    symbol: str = "AAPL",
    target: float = 10.0,
    current: float = 0.0,
    price: float = 100.0,
) -> OrderIntent:
    buy = target >= current
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="strat_1",
        symbol=symbol,
        side=OrderSide.BUY if buy else OrderSide.SELL,
        target_qty=target,
        current_qty=current,
        delta_qty=target - current,
        reference_price=price,
        decision_timestamp=T0,
        planned_execution_date=SESSION,
        reason="rebalance",
    )


def make_approved(intent: OrderIntent, *, quantity: float | None = None) -> ApprovedList:
    order = PaperOrder(
        intent_id=intent.intent_id,
        strategy_id=intent.strategy_id,
        symbol=intent.symbol,
        side=intent.side,
        quantity=intent.quantity if quantity is None else quantity,
        reference_price=intent.reference_price,
        remark=intent.intent_id,
    )
    return ApprovedList(
        orders=(
            ApprovedOrder(
                order=order,
                planned_qty=intent.quantity,
                auditor_verdict="approve",
                engine=RiskDecision(
                    intent_id=intent.intent_id, allowed=True, checks=(), blocked_reason=None
                ),
            ),
        )
    )


def blocked_order(intent_id: str) -> BlockedOrder:
    return BlockedOrder(
        intent_id=intent_id,
        symbol="MSFT",
        planned_qty=5.0,
        reason=BlockReason.AUDITOR_REJECT,
        detail="auditor rejected",
    )


def new_store(tmp_path: Path, account: PaperAccountContext = ACCOUNT) -> LedgerStore:
    return LedgerStore(tmp_path / "ledger.sqlite", account=account)


def baselined(tmp_path: Path, *, cash: float = 10_000.0) -> LedgerStore:
    store = new_store(tmp_path)
    store.record_snapshot(positions=(), cash=cash, observed_at=T0, run_id="run-1")
    return store


def seeded(tmp_path: Path) -> tuple[LedgerStore, OrderIntent]:
    store = baselined(tmp_path)
    intent = make_intent()
    store.record_intent(intent, run_id="run-1")
    store.record_approval(make_approved(intent), run_id="run-1", now=T0)
    store.record_submission(intent.intent_id, run_id="run-1", claimed_at=T0)
    return store, intent


def accepted(intent_id: str, broker_order_id: str = "B-1") -> BrokerOrderResult:
    return BrokerOrderResult(
        intent_id=intent_id,
        status=BrokerOrderStatus.ACCEPTED,
        broker_order_id=broker_order_id,
    )


def sql(path: Path, statement: str, params: tuple[object, ...] = ()) -> None:
    with sqlite3.connect(path) as db:
        db.execute(statement, params)


def test_round_trip_survives_reopen(tmp_path: Path):
    store, intent = seeded(tmp_path)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    store.record_fill(FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1))
    store.record_event(
        event_id="confirm-1",
        kind="confirmations",
        intent_id=intent.intent_id,
        payload={"allow": True},
        occurred_at=T1,
    )
    store.record_nav(session=SESSION, nav=10_000.0, observed_at=T1)

    reopened = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    view = reopened.view()
    assert view.account == ACCOUNT
    assert view.intents == (intent,)
    assert [order.quantity for order in view.approved_orders] == [10.0]
    assert view.submissions == (Submission(intent.intent_id, "run-1", T0),)
    assert [(r.intent_id, r.status, r.broker_order_id) for r in view.broker_orders] == [
        (intent.intent_id, BrokerOrderStatus.ACCEPTED, "B-1")
    ]
    assert view.fills == (FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1),)
    assert view.positions == ()
    assert view.cash == 10_000.0
    assert view.snapshot_at == T0
    assert [event["kind"] for event in reopened.events()] == ["approvals", "confirmations"]


def test_identical_writes_are_noops_and_conflicts_reject(tmp_path: Path):
    store, intent = seeded(tmp_path)
    store.record_intent(intent, run_id="run-1")
    assert len(store.view().intents) == 1
    with pytest.raises(LedgerConflictError):
        store.record_intent(make_intent(target=11.0), run_id="run-1")

    with pytest.raises(LedgerConflictError):
        store.record_approval(make_approved(intent, quantity=9.0), run_id="run-1", now=T1)
    assert [order.quantity for order in store.view().approved_orders] == [10.0]

    store.record_submission(intent.intent_id, run_id="run-1", claimed_at=T0)
    with pytest.raises(LedgerConflictError):
        store.record_submission(intent.intent_id, run_id="run-2", claimed_at=T1)

    store.record_event(
        event_id="e-1",
        kind="confirmations",
        intent_id=intent.intent_id,
        payload={"allow": True},
        occurred_at=T1,
    )
    store.record_event(
        event_id="e-1",
        kind="confirmations",
        intent_id=intent.intent_id,
        payload={"allow": True},
        occurred_at=T1,
    )
    with pytest.raises(LedgerConflictError):
        store.record_event(
            event_id="e-1",
            kind="confirmations",
            intent_id=intent.intent_id,
            payload={"allow": False},
            occurred_at=T1,
        )
    with pytest.raises(LedgerConflictError):
        store.record_event(
            event_id="e-1",
            kind="confirmations",
            intent_id=intent.intent_id,
            payload={"allow": True},
            occurred_at=T2,
        )


def test_cumulative_fills_increase_and_reject_corrections(tmp_path: Path):
    store, intent = seeded(tmp_path)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    store.record_fill(FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1))
    store.record_fill(FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1))
    assert store.view().fills == (FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1),)

    store.record_fill(FillRecord("B-1", intent.intent_id, 6.0, 605.0, T2))
    assert store.view().fills == (FillRecord("B-1", intent.intent_id, 6.0, 605.0, T2),)

    with pytest.raises(LedgerConflictError):
        store.record_fill(FillRecord("B-1", intent.intent_id, 6.0, 606.0, T2))
    with pytest.raises(LedgerConflictError):
        store.record_fill(FillRecord("B-1", intent.intent_id, 5.0, 500.0, T2))
    assert store.view().fills == (FillRecord("B-1", intent.intent_id, 6.0, 605.0, T2),)


def test_partial_fill_survives_cancel_and_rejected_status(tmp_path: Path):
    store, intent = seeded(tmp_path)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    store.record_fill(FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1))
    store.record_broker_order(
        BrokerOrderResult(
            intent_id=intent.intent_id,
            status=BrokerOrderStatus.REJECTED,
            broker_order_id="B-1",
            filled_quantity=4.0,
            average_fill_price=100.0,
            message="cancelled remainder",
        ),
        observed_at=T2,
    )
    store.record_event(
        event_id="cancel-1",
        kind="cancels",
        intent_id=intent.intent_id,
        payload={"broker_order_id": "B-1"},
        occurred_at=T2,
    )
    view = store.view()
    assert view.fills == (FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1),)
    assert view.broker_orders[0].status is BrokerOrderStatus.REJECTED


def test_fill_bound_uses_final_approved_quantity(tmp_path: Path):
    store = baselined(tmp_path)
    intent = make_intent(target=10.0)
    store.record_intent(intent, run_id="run-1")
    store.record_approval(make_approved(intent, quantity=3.0), run_id="run-1", now=T0)
    store.record_submission(intent.intent_id, run_id="run-1", claimed_at=T0)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)

    store.record_fill(FillRecord("B-1", intent.intent_id, 3.0, 300.0, T1))
    with pytest.raises(ValueError):
        store.record_fill(FillRecord("B-1", intent.intent_id, 3.5, 350.0, T2))


def test_order_and_fill_require_approval_and_submission(tmp_path: Path):
    store = baselined(tmp_path)
    intent = make_intent()
    store.record_intent(intent, run_id="run-1")
    with pytest.raises(ValueError):
        store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    with pytest.raises(ValueError):
        store.record_fill(FillRecord("B-1", intent.intent_id, 1.0, 100.0, T1))

    store.record_approval(make_approved(intent), run_id="run-1", now=T0)
    with pytest.raises(ValueError):
        store.record_broker_order(accepted(intent.intent_id), observed_at=T1)

    store.record_submission(intent.intent_id, run_id="run-1", claimed_at=T0)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    store.record_fill(FillRecord("B-1", intent.intent_id, 1.0, 100.0, T1))


def test_broker_id_maps_one_intent(tmp_path: Path):
    store, alpha = seeded(tmp_path)
    beta = make_intent("intent_beta", symbol="MSFT", price=200.0)
    store.record_intent(beta, run_id="run-1")
    store.record_approval(make_approved(beta), run_id="run-1", now=T0)
    store.record_submission(beta.intent_id, run_id="run-1", claimed_at=T0)

    store.record_broker_order(accepted(alpha.intent_id), observed_at=T1)
    with pytest.raises(LedgerConflictError):
        store.record_broker_order(accepted(beta.intent_id), observed_at=T1)
    with pytest.raises(LedgerConflictError):
        store.record_fill(FillRecord("B-1", beta.intent_id, 1.0, 200.0, T1))


def test_baseline_is_required_and_never_reset(tmp_path: Path):
    store = new_store(tmp_path)
    with pytest.raises(PersistenceError):
        store.view()

    store.record_snapshot(positions=(), cash=100.0, observed_at=T0, run_id="run-1")
    position = BrokerPosition(symbol="AAPL", quantity=5.0, market_price=110.0)
    digest = store.record_snapshot(positions=(position,), cash=90.0, observed_at=T1, run_id="run-2")
    assert digest == snapshot_digest((position,), 90.0)
    view = store.view()
    assert view.positions == ()
    assert view.cash == 100.0
    assert view.snapshot_at == T0


def test_baseline_after_activity_rejects(tmp_path: Path):
    store = new_store(tmp_path)
    intent = make_intent()
    store.record_intent(intent, run_id="run-1")
    store.record_approval(make_approved(intent), run_id="run-1", now=T0)
    store.record_submission(intent.intent_id, run_id="run-1", claimed_at=T0)
    with pytest.raises(LedgerConflictError):
        store.record_snapshot(positions=(), cash=100.0, observed_at=T1, run_id="run-2")
    with pytest.raises(PersistenceError):
        store.view()


def test_account_binding_rejects_other_account(tmp_path: Path):
    baselined(tmp_path)
    with pytest.raises(ValueError):
        LedgerStore(tmp_path / "ledger.sqlite", account=OTHER_ACCOUNT)
    reopened = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    assert reopened.view().account == ACCOUNT


@pytest.mark.parametrize(
    ("statement", "params"),
    [
        (
            "UPDATE intents SET payload = ?",
            (json.dumps({"intent_id": "intent_alpha"}),),
        ),
        ("UPDATE positions_snapshot SET cash = cash + 1", ()),
        ("UPDATE fills SET cumulative_notional = 1", ()),
    ],
)
def test_tampered_rows_fail_integrity_checks(
    tmp_path: Path, statement: str, params: tuple[object, ...]
):
    store, intent = seeded(tmp_path)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    store.record_fill(FillRecord("B-1", intent.intent_id, 4.0, 400.0, T1))
    sql(tmp_path / "ledger.sqlite", statement, params)
    with pytest.raises(PersistenceError):
        store.view()


def test_tampered_event_payload_fails_integrity_check(tmp_path: Path):
    store, intent = seeded(tmp_path)
    store.record_event(
        event_id="confirm-1",
        kind="confirmations",
        intent_id=intent.intent_id,
        payload={"allow": True},
        occurred_at=T1,
    )
    sql(
        tmp_path / "ledger.sqlite",
        "UPDATE ledger_events SET payload = ? WHERE event_id = ?",
        (json.dumps({"allow": False}), "confirm-1"),
    )
    with pytest.raises(PersistenceError):
        store.events()


def test_approval_is_atomic_when_a_later_block_is_unknown(tmp_path: Path):
    store = baselined(tmp_path)
    intent = make_intent()
    store.record_intent(intent, run_id="run-1")
    mixed = ApprovedList(
        orders=make_approved(intent).orders,
        blocked=(blocked_order("intent_missing"),),
    )
    with pytest.raises(ValueError):
        store.record_approval(mixed, run_id="run-1", now=T0)
    assert store.view().approved_orders == ()
    assert store.events() == ()


def test_blocks_confirmations_and_cancels_are_recorded(tmp_path: Path):
    store = baselined(tmp_path)
    intent = make_intent()
    store.record_intent(intent, run_id="run-1")
    blocks = ApprovedList(orders=(), blocked=(blocked_order(intent.intent_id),))
    store.record_approval(blocks, run_id="run-1", now=T0)
    store.record_approval(blocks, run_id="run-1", now=T1)
    store.record_event(
        event_id="confirm-1",
        kind="confirmations",
        intent_id=intent.intent_id,
        payload={"allow": False, "reason": "no_matching_order"},
        occurred_at=T1,
    )
    store.record_event(
        event_id="cancel-1",
        kind="cancels",
        intent_id=intent.intent_id,
        payload={"broker_order_id": "B-1"},
        occurred_at=T2,
    )
    events = store.events()
    assert [event["kind"] for event in events] == ["blocks", "confirmations", "cancels"]
    assert events[0]["payload"]["reason"] == BlockReason.AUDITOR_REJECT.value
    assert isinstance(events[0]["occurred_at"], str)


def test_nav_daily_is_idempotent(tmp_path: Path):
    store = baselined(tmp_path)
    store.record_nav(session=SESSION, nav=10_000.0, observed_at=T0)
    store.record_nav(session=SESSION, nav=10_000.0, observed_at=T1)
    with pytest.raises(LedgerConflictError):
        store.record_nav(session=SESSION, nav=10_001.0, observed_at=T1)
    with pytest.raises(ValueError):
        store.record_nav(session=datetime(2026, 11, 19), nav=1.0, observed_at=T0)


def test_strict_numeric_and_time_validation(tmp_path: Path):
    store, intent = seeded(tmp_path)
    with pytest.raises(ValueError):
        store.record_submission(
            intent.intent_id, run_id="run-2", claimed_at=T1.replace(tzinfo=None)
        )
    with pytest.raises(ValueError):
        store.record_snapshot(
            positions=(), cash=1.0, observed_at=T1.replace(tzinfo=None), run_id="run-2"
        )
    with pytest.raises(ValueError):
        store.record_snapshot(positions=(), cash=float("nan"), observed_at=T1, run_id="run-2")
    with pytest.raises(ValueError):
        store.record_event(
            event_id="e-1",
            kind="confirmations",
            intent_id=intent.intent_id,
            payload={},
            occurred_at=T1.replace(tzinfo=None),
        )
    with pytest.raises(ValueError):
        store.record_nav(session=SESSION, nav=float("inf"), observed_at=T1)
    with pytest.raises(ValueError):
        FillRecord("B-1", intent.intent_id, float("inf"), 100.0, T1)
    assert store.view().submissions == (Submission(intent.intent_id, "run-1", T0),)


@pytest.mark.parametrize(
    "field,value",
    [("quantity", 11), ("quantity", -1), ("symbol", "MSFT"), ("side", OrderSide.SELL)],
)
def test_approval_cannot_expand_or_change_intent(tmp_path, field, value):
    store = baselined(tmp_path)
    intent = make_intent()
    store.record_intent(intent, run_id="run-1")
    approval = make_approved(intent).orders[0]
    changed = replace(approval, order=replace(approval.order, **{field: value}))
    with pytest.raises(ValueError, match="approval exceeds"):
        store.record_approval(ApprovedList(orders=(changed,)), run_id="run-1", now=T0)
    assert not store.view().approved_orders


def test_one_intent_cannot_accumulate_two_broker_orders(tmp_path):
    store, intent = seeded(tmp_path)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    store.record_fill(FillRecord("B-1", intent.intent_id, 6, 600, T1))
    with pytest.raises(LedgerConflictError, match="another broker order"):
        store.record_fill(FillRecord("B-2", intent.intent_id, 6, 600, T2))


def test_snapshot_retry_is_idempotent_and_conflict_is_refused(tmp_path):
    store = baselined(tmp_path)
    store.record_snapshot(positions=(), cash=10000, observed_at=T0, run_id="run-1")
    with sqlite3.connect(tmp_path / "ledger.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM positions_snapshot").fetchone()[0] == 1
    with pytest.raises(LedgerConflictError):
        store.record_snapshot(positions=(), cash=9999, observed_at=T0, run_id="run-1")


def test_same_intent_cannot_change_owning_run(tmp_path):
    store, intent = seeded(tmp_path)
    with pytest.raises(LedgerConflictError):
        store.record_intent(intent, run_id="another-run")


def test_nonfinite_event_payload_is_refused(tmp_path: Path):
    store = baselined(tmp_path)
    with pytest.raises(ValueError):
        store.record_event(
            event_id="bad-json",
            kind="confirmations",
            intent_id=None,
            payload={"value": float("nan")},
            occurred_at=T0,
        )
    assert not store.events()


def test_concurrent_identical_intents_commit_once(tmp_path: Path):
    store = baselined(tmp_path)
    intent = make_intent()

    def record(_: int) -> None:
        store.record_intent(intent, run_id="run-1")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(16)))
    assert store.view().intents == (intent,)


def test_fee_events_persist_project_and_never_double_charge(tmp_path: Path):
    store = baselined(tmp_path)
    fee = FeeRecord(broker_order_ids=("B2", "B1"), amount=1.98, observed_at=T1)
    assert fee.broker_order_ids == ("B1", "B2") and fee.event_id == "fee:B1+B2"
    store.record_fee(fee, intent_ids=("intent_a", "intent_b"))
    store.record_fee(fee, intent_ids=("intent_a", "intent_b"))  # identical: no-op
    reopened = LedgerStore(store._path, account=ACCOUNT)
    assert reopened.view().fees == (fee,)
    (event,) = [e for e in reopened.events() if e["kind"] == "fees"]
    assert event["payload"]["amount"] == "1.98"
    with pytest.raises(LedgerConflictError):
        reopened.record_fee(
            FeeRecord(broker_order_ids=("B1",), amount=0.5, observed_at=T1), intent_ids=("a",)
        )


def test_further_fees_per_fill_generation_are_durable_and_idempotent(tmp_path: Path):
    store = baselined(tmp_path)
    first = FeeRecord(
        broker_order_ids=("B1",),
        amount=0.99,
        observed_at=T1,
        covers=(FeeCover("B1", 2.0, 500.0),),
    )
    assert first.event_id == "fee:B1@2.0:500.0"
    store.record_fee(first, intent_ids=("a",))
    store.record_fee(first, intent_ids=("a",))  # identical replay: no-op

    grown = FeeRecord(
        broker_order_ids=("B1",),
        amount=0.99,
        observed_at=T2,
        covers=(FeeCover("B1", 4.0, 1000.0),),
    )
    store.record_fee(grown, intent_ids=("a",))
    reopened = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    assert reopened.view().fees == (first, grown)
    (event,) = [
        e for e in reopened.events() if e["kind"] == "fees" and e["event_id"] != first.event_id
    ]
    assert event["payload"]["covers"] == [
        {"broker_order_id": "B1", "cumulative_quantity": "4", "cumulative_notional": "1000"}
    ]

    # The same covered fill under a different amount conflicts on the event id.
    with pytest.raises(LedgerConflictError):
        store.record_fee(
            FeeRecord(
                broker_order_ids=("B1",),
                amount=0.50,
                observed_at=T2,
                covers=(FeeCover("B1", 4.0, 1000.0),),
            ),
            intent_ids=("a",),
        )
    # A different bundle re-covering a fill a prior event already paid for.
    with pytest.raises(LedgerConflictError, match="covers no fill"):
        store.record_fee(
            FeeRecord(
                broker_order_ids=("B1", "B2"),
                amount=1.20,
                observed_at=T2,
                covers=(FeeCover("B1", 4.0, 1000.0), FeeCover("B2", 1.0, 250.0)),
            ),
            intent_ids=("a", "b"),
        )
    # A watermark below the recorded one is a backfill, not a new charge.
    with pytest.raises(LedgerConflictError, match="covers no fill"):
        store.record_fee(
            FeeRecord(
                broker_order_ids=("B1",),
                amount=0.50,
                observed_at=T2,
                covers=(FeeCover("B1", 3.0, 750.0),),
            ),
            intent_ids=("a",),
        )
    # An unattributed fee on an already-charged order still conflicts.
    with pytest.raises(LedgerConflictError):
        store.record_fee(
            FeeRecord(broker_order_ids=("B1",), amount=0.50, observed_at=T2),
            intent_ids=("a",),
        )
    assert [f.amount for f in store.view().fees] == [Decimal("0.99"), Decimal("0.99")]


def test_covered_fee_follows_a_legacy_unattributed_fee(tmp_path: Path):
    # A ledger written before fill attribution holds a bare fee:B1 event; a grown
    # fill's further fee must still record rather than false-positive a conflict.
    store = baselined(tmp_path)
    legacy = FeeRecord(broker_order_ids=("B1",), amount=0.99, observed_at=T1)
    store.record_fee(legacy, intent_ids=("a",))
    grown = FeeRecord(
        broker_order_ids=("B1",),
        amount=0.99,
        observed_at=T2,
        covers=(FeeCover("B1", 4.0, 1000.0),),
    )
    store.record_fee(grown, intent_ids=("a",))
    store.record_fee(grown, intent_ids=("a",))  # identical replay: no-op
    assert store.view().fees == (legacy, grown)


def test_fee_event_id_must_match_its_recorded_fill_identity(tmp_path: Path):
    store = baselined(tmp_path)
    store.record_event(
        event_id="fee:B1@2.0:500.0",
        kind="fees",
        intent_id=None,
        payload={
            "broker_order_ids": ["B1"],
            "intent_ids": ["a"],
            "amount": 0.99,
            "source": "cash_delta",
            "covers": [
                {
                    "broker_order_id": "B1",
                    "cumulative_quantity": 4.0,
                    "cumulative_notional": 1000.0,
                }
            ],
        },
        occurred_at=T1,
    )
    with pytest.raises(PersistenceError):
        store.view()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"broker_order_ids": (), "amount": 1.0},
        {"broker_order_ids": ("B1", "B1"), "amount": 1.0},
        {"broker_order_ids": ("B1",), "amount": 0.0},
        {"broker_order_ids": ("B1",), "amount": float("nan")},
        {"broker_order_ids": ("B1",), "amount": 1.0, "covers": (FeeCover("B2", 1.0, 250.0),)},
        {
            "broker_order_ids": ("B1", "B2"),
            "amount": 1.0,
            "covers": (FeeCover("B1", 1.0, 250.0),),
        },
        {
            "broker_order_ids": ("B1",),
            "amount": 1.0,
            "covers": (FeeCover("B1", 1.0, 250.0), FeeCover("B1", 2.0, 500.0)),
        },
        {
            "broker_order_ids": ("B1",),
            "amount": 1.0,
            "covers": (
                {"broker_order_id": "B1", "cumulative_quantity": 1.0, "cumulative_notional": 250.0},
            ),
        },
    ],
)
def test_invalid_fee_records_are_refused(kwargs: dict):
    with pytest.raises((TypeError, ValueError)):
        FeeRecord(observed_at=T1, **kwargs)


@pytest.mark.parametrize(
    ("quantity", "notional"),
    [(0.0, 250.0), (1.0, 0.0), (-1.0, 250.0), (float("nan"), 250.0), (1.0, float("inf"))],
)
def test_invalid_fee_covers_are_refused(quantity: float, notional: float):
    with pytest.raises(ValueError):
        FeeCover("B1", quantity, notional)


def test_fill_and_cash_decimal_values_round_trip_as_exact_text(tmp_path: Path):
    store, intent = seeded(tmp_path)
    store.record_broker_order(accepted(intent.intent_id), observed_at=T1)
    fill = FillRecord(
        "B-1",
        intent.intent_id,
        Decimal("4.1"),
        Decimal("400.25"),
        T1,
    )
    store.record_fill(fill)

    with sqlite3.connect(tmp_path / "ledger.sqlite") as db:
        row = db.execute(
            "SELECT cumulative_quantity, cumulative_notional, "
            "typeof(cumulative_quantity), typeof(cumulative_notional) FROM fills"
        ).fetchone()
        cash_row = db.execute("SELECT cash, typeof(cash) FROM positions_snapshot").fetchone()

    assert row == ("4.1", "400.25", "text", "text")
    assert cash_row == ("10000", "text")
    reopened = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    assert reopened.view().fills == (fill,)
    assert isinstance(reopened.view().fills[0].cumulative_notional, Decimal)
    assert isinstance(reopened.view().cash, Decimal)


def test_fee_amounts_and_cover_watermarks_serialize_as_decimal_text(tmp_path: Path):
    store = baselined(tmp_path)
    fee = FeeRecord(
        broker_order_ids=("B1",),
        amount=Decimal("0.99"),
        observed_at=T1,
        covers=(FeeCover("B1", Decimal("4.1"), Decimal("1000.25")),),
    )
    store.record_fee(fee, intent_ids=("a",))

    (event,) = [e for e in store.events() if e["kind"] == "fees"]
    assert event["payload"]["amount"] == "0.99"
    assert event["payload"]["covers"] == [
        {"broker_order_id": "B1", "cumulative_quantity": "4.1", "cumulative_notional": "1000.25"}
    ]
    reopened = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    assert reopened.view().fees == (fee,)
    assert isinstance(reopened.view().fees[0].amount, Decimal)
