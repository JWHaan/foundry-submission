"""Non-trade cash adjustments (short financing) and permanent claim-session scoping.

11-27: the pre-trade guard suspended the strategy on four refused 11-24 claims and a
$5.82 cash drop booked by the broker with no order (short financing on $29.6k short).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry.artifacts.envelope import RunStamp
from foundry.broker.reconcile import (
    FINANCING_FLOOR,
    BrokerView,
    LedgerReconciler,
    financing_cap,
    infer_financing,
    reconcile_views,
)
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.domain.order import BrokerPosition
from foundry.domain.reconciliation import ReconBreakType
from foundry.ledger.store import (
    FinancingRecord,
    LedgerConflictError,
    LedgerStore,
    LedgerView,
    Submission,
)
from foundry.ops.schedule import ET

ACCOUNT = PaperAccountContext(acc_id="paper-001", market=100, verified_paper=True)
#: Last clean cash event: the 11-25 EOD. The guard reads the broker on 11-27 07:33 ET.
ANCHOR = datetime(2026, 11, 25, 16, 20, tzinfo=ET)
GUARD = datetime(2026, 11, 27, 7, 33, tzinfo=ET)
LEDGER_CASH = 85_084.523
#: 29,612.72 short notional, as the broker reported it on 11-27.
SHORT = BrokerPosition(symbol="ZBRA", quantity=-93.0, market_price=318.416344)
LONG = BrokerPosition(symbol="TJX", quantity=8.0, market_price=146.4)


def run(day: date | None = None) -> RunStamp:
    return RunStamp(
        run_id="run-guard",
        cycle_date=day or GUARD.date(),
        strategy_id="strat",
        strategy_hash="a" * 64,
        data_cutoff=date(2026, 11, 25),
    )


def ledger_view(*, financing: tuple[FinancingRecord, ...] = ()) -> LedgerView:
    return LedgerView(
        account=ACCOUNT,
        intents=(),
        approved_orders=(),
        submissions=(),
        broker_orders=(),
        fills=(),
        positions=(SHORT, LONG),
        cash=LEDGER_CASH,
        snapshot_at=ANCHOR,
        financing=financing,
    )


def broker(cash: float, *, at: datetime = GUARD, short: BrokerPosition = SHORT) -> BrokerView:
    return BrokerView(
        account=ACCOUNT, positions=(short, LONG), orders=(), cash=cash, observed_at=at
    )


def test_holiday_short_financing_is_inferred_within_the_cap() -> None:
    view, snap = ledger_view(), broker(85_078.704)
    assert reconcile_views(view, snap, GUARD).breaks[0].break_type is ReconBreakType.CASH_MISMATCH
    record = infer_financing(view, snap, GUARD, run=run())
    assert record is not None
    assert record.as_of == date(2026, 11, 27) and record.days == 2
    assert record.amount == Decimal("5.819")
    assert abs(record.short_notional - Decimal("29612.72")) <= Decimal("0.01")
    # Netting the adjustment makes the same observation clean.
    assert reconcile_views(ledger_view(financing=(record,)), snap, GUARD).clean


def test_cap_scales_with_short_notional_and_elapsed_days() -> None:
    one_day = financing_cap(29_612.72, 1)
    assert one_day == FINANCING_FLOOR + Decimal("29612.72") * Decimal("0.10") / Decimal(365)
    assert financing_cap(29_612.72, 2) - FINANCING_FLOOR == 2 * (one_day - FINANCING_FLOOR)
    assert financing_cap(0.0, 5) == FINANCING_FLOOR


def test_drift_beyond_the_cap_stays_a_break() -> None:
    cap = financing_cap(29_612.72, 2)
    assert (
        infer_financing(
            ledger_view(), broker(Decimal(str(LEDGER_CASH)) - cap - Decimal("0.05")), GUARD
        )
        is None
    )
    # Without shorts only the jitter floor is accepted.
    flat = BrokerPosition(symbol="ZBRA", quantity=0.0, market_price=318.0)
    no_short = broker(LEDGER_CASH - 5.82, short=flat)
    assert infer_financing(LedgerView(**_no_short_view()), no_short, GUARD) is None


def _no_short_view() -> dict:
    view = ledger_view()
    return {
        "account": view.account,
        "intents": (),
        "approved_orders": (),
        "submissions": (),
        "broker_orders": (),
        "fills": (),
        "positions": (BrokerPosition(symbol="ZBRA", quantity=0.0, market_price=318.0), LONG),
        "cash": view.cash,
        "snapshot_at": view.snapshot_at,
    }


def test_a_credit_is_inferred_as_a_negative_adjustment() -> None:
    record = infer_financing(ledger_view(), broker(LEDGER_CASH + 3.0), GUARD)
    assert record is not None and record.amount == pytest.approx(-3.0)


def test_rounding_alone_is_not_an_adjustment() -> None:
    assert infer_financing(ledger_view(), broker(LEDGER_CASH - 0.01), GUARD) is None


def test_one_adjustment_per_day() -> None:
    first = infer_financing(ledger_view(), broker(85_078.704), GUARD)
    assert first is not None
    later = GUARD + timedelta(hours=5)
    view = ledger_view(financing=(first,))
    # A further drift the same ET date is not inferred again: it stays a break.
    assert infer_financing(view, broker(85_078.704 - 1.0, at=later), later) is None
    assert not reconcile_views(view, broker(85_078.704 - 1.0, at=later), later).clean


def test_another_break_blocks_inference() -> None:
    moved = BrokerPosition(symbol="ZBRA", quantity=-94.0, market_price=318.416344)
    assert infer_financing(ledger_view(), broker(85_078.704, short=moved), GUARD) is None


# -- through the durable ledger --------------------------------------------------------


class Broker:
    def __init__(self, cash: float, at: datetime) -> None:
        self._cash, self.at = cash, at

    def account(self) -> PaperAccountContext:
        return ACCOUNT

    def positions(self) -> tuple[BrokerPosition, ...]:
        return (SHORT, LONG)

    def orders(self, session: date) -> tuple:
        return ()

    def cash(self) -> float:
        return self._cash


def store(tmp_path: Path) -> LedgerStore:
    ledger = LedgerStore(tmp_path / "ledger.sqlite", account=ACCOUNT)
    ledger.record_snapshot(
        positions=(SHORT, LONG), cash=LEDGER_CASH, observed_at=ANCHOR, run_id="eod-2026-11-25"
    )
    return ledger


def test_guard_records_financing_and_reconciles_clean(tmp_path: Path) -> None:
    ledger = store(tmp_path)
    reconciler = LedgerReconciler(ledger, account=ACCOUNT, now=lambda: GUARD)
    recon = reconciler.reconcile(run=run(), broker=Broker(85_078.704, GUARD))
    assert recon.clean, recon.breaks
    (record,) = ledger.view().financing
    assert record.event_id == "financing:2026-11-27" and record.amount == Decimal("5.819")
    # The same reading again (a re-run, the EOD) is a no-op and stays clean.
    later = GUARD + timedelta(minutes=30)
    again = LedgerReconciler(ledger, account=ACCOUNT, now=lambda: later)
    assert again.reconcile(run=run(), broker=Broker(85_078.704, later)).clean
    assert len(ledger.view().financing) == 1


def test_a_conflicting_same_day_adjustment_fails_closed(tmp_path: Path) -> None:
    ledger = store(tmp_path)
    first = FinancingRecord(
        as_of=GUARD.date(), amount=5.819, observed_at=GUARD, short_notional=29_612.72, days=2
    )
    ledger.record_financing(first)
    ledger.record_financing(first)  # idempotent
    with pytest.raises(LedgerConflictError):
        ledger.record_financing(
            FinancingRecord(
                as_of=GUARD.date(),
                amount=7.0,
                observed_at=GUARD + timedelta(hours=1),
                short_notional=29_612.72,
                days=2,
            )
        )


def test_a_large_unexplained_drop_still_suspends(tmp_path: Path) -> None:
    ledger = store(tmp_path)
    reconciler = LedgerReconciler(ledger, account=ACCOUNT, now=lambda: GUARD)
    recon = reconciler.reconcile(run=run(), broker=Broker(LEDGER_CASH - 100.0, GUARD))
    assert not recon.clean and recon.requires_suspend
    assert ledger.view().financing == ()


def test_financing_record_validation() -> None:
    with pytest.raises(ValueError):
        FinancingRecord(as_of=GUARD.date(), amount=0.0, observed_at=GUARD, short_notional=1, days=1)
    with pytest.raises(ValueError):
        FinancingRecord(as_of=GUARD.date(), amount=1.0, observed_at=GUARD, short_notional=1, days=0)
    with pytest.raises(ValueError):
        FinancingRecord(
            as_of=GUARD.date(), amount=1.0, observed_at=GUARD, short_notional=-1, days=1
        )


# -- claims stay in their own session ------------------------------------------------


def test_claim_without_a_recorded_intent_is_scoped_to_its_claim_date() -> None:
    claim = Submission(
        intent_id="intent_gone",
        run_id="run-11-24",
        claimed_at=datetime(2026, 11, 24, 14, 40, tzinfo=UTC),
    )
    view = LedgerView(**{**_no_short_view(), "submissions": (claim,)})
    snap = BrokerView(
        account=ACCOUNT, positions=(LONG,), orders=(), cash=LEDGER_CASH, observed_at=GUARD
    )
    recon = reconcile_views(view, snap, GUARD, run=run())
    assert ReconBreakType.FILL_MISSING not in {b.break_type for b in recon.breaks}


def test_claim_for_a_date_outside_the_calendar_expires_the_next_day() -> None:
    claim = Submission(
        intent_id="intent_late",
        run_id="run-12-01",
        claimed_at=datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
    )
    view = LedgerView(**{**_no_short_view(), "submissions": (claim,)})
    same_day = datetime(2026, 12, 1, 15, 30, tzinfo=ET)
    next_day = datetime(2026, 12, 2, 7, 0, tzinfo=ET)
    for at, missing in ((same_day, True), (next_day, False)):
        snap = BrokerView(
            account=ACCOUNT, positions=(LONG,), orders=(), cash=LEDGER_CASH, observed_at=at
        )
        types = {b.break_type for b in reconcile_views(view, snap, at).breaks}
        assert (ReconBreakType.FILL_MISSING in types) is missing
