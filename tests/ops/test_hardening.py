"""Adversarial wire-input, WAL-concurrency and numeric-determinism tests.

Phase-3 hardening coverage: every malformed order must produce a typed
per-order rejection while valid companions still yield instructions — a
single bad wire value must never abort the batch (the BF.B incident class).
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts.records import ApprovedList, ApprovedOrder
from foundry.cloud.execution_contract import (
    PaperAccountContext,
    build_instructions,
)
from foundry.core.enums import OrderSide
from foundry.domain.order import PaperOrder, deterministic_intent_id
from foundry.domain.risk import RiskDecision
from foundry.ledger.store import FeeRecord
from foundry.ops.progress import ProgressError, ProgressStore

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 24, 9, 36, tzinfo=ET)
ACCOUNT = PaperAccountContext(acc_id="fuzz-paper", market=100, verified_paper=True)


def _order(intent_id: str, *, symbol="AAPL", qty=10.0, price=200.0,
           side=OrderSide.BUY) -> ApprovedOrder:
    order = PaperOrder(
        intent_id=intent_id,
        strategy_id="s",
        symbol=symbol,
        side=side,
        quantity=qty,
        reference_price=price,
        remark=intent_id,
    )
    return ApprovedOrder(
        order=order,
        planned_qty=qty,
        auditor_verdict="approve",
        engine=RiskDecision(
            intent_id=intent_id, allowed=True, checks=(), blocked_reason=None
        ),
    )


def _poison(order: ApprovedOrder, field: str, value) -> ApprovedOrder:
    """Inject a hostile wire value the way a corrupted artifact could deliver it."""
    poisoned = PaperOrder(
        intent_id=order.order.intent_id,
        strategy_id=order.order.strategy_id,
        symbol=order.order.symbol,
        side=order.order.side,
        quantity=order.order.quantity,
        reference_price=order.order.reference_price,
        remark=order.order.remark,
    )
    object.__setattr__(poisoned, field, value)
    return ApprovedOrder(
        order=poisoned,
        planned_qty=order.planned_qty,
        auditor_verdict=order.auditor_verdict,
        engine=order.engine,
    )


HOSTILE_PRICES = [
    1e300,                    # quantize() -> InvalidOperation (not ValueError)
    -1e300,
    0.0,
    -5.0,
    float("nan"),
    float("inf"),
    float("-inf"),
    1e-400,                   # underflow to 0.0
]
HOSTILE_QTYS = [
    1e300,                    # int() -> OverflowError
    float("nan"),
    float("inf"),
    0.0,
    -10.0,                    # negative BUY qty
    3.5,                      # fractional shares rejected
]
HOSTILE_SYMBOLS = [
    "US.US.AAPL",             # double venue prefix -> mutates to ticker 'US'
    "",
    "AAPL..B",
    "ＡＡＰＬ",              # unicode fullwidth homoglyph
    "AAPL\x00DROP",
]


@pytest.mark.parametrize("bad_price", HOSTILE_PRICES)
def test_hostile_price_rejects_only_that_order(bad_price) -> None:
    bad = _poison(_order("intent_bad"), "reference_price", bad_price)
    book = ApprovedList(orders=(bad, _order("intent_good")))
    batch = build_instructions(book, ACCOUNT)
    assert bad.order.intent_id in batch.rejected
    assert [i.text for i in batch.instructions] == ["intent_good"]


@pytest.mark.parametrize("bad_qty", HOSTILE_QTYS)
def test_hostile_quantity_rejects_only_that_order(bad_qty) -> None:
    bad = _poison(_order("intent_bad"), "quantity", bad_qty)
    book = ApprovedList(orders=(bad, _order("intent_good")))
    batch = build_instructions(book, ACCOUNT)
    assert bad.order.intent_id in batch.rejected
    assert [i.text for i in batch.instructions] == ["intent_good"]


@pytest.mark.parametrize("bad_symbol", HOSTILE_SYMBOLS)
def test_hostile_symbol_rejects_only_that_order(bad_symbol) -> None:
    bad = _poison(_order("intent_bad"), "symbol", bad_symbol)
    book = ApprovedList(orders=(bad, _order("intent_good")))
    batch = build_instructions(book, ACCOUNT)
    assert bad.order.intent_id in batch.rejected
    assert [i.text for i in batch.instructions] == ["intent_good"]


def test_double_venue_prefix_never_mutates_ticker() -> None:
    """'US.US.AAPL' must not silently become a 'US' order."""
    bad = _poison(_order("intent_bad"), "symbol", "US.US.AAPL")
    batch = build_instructions(ApprovedList(orders=(bad,)), ACCOUNT)
    assert batch.instructions == ()
    assert "intent_bad" in batch.rejected
    assert "US" not in {i.symbol for i in batch.instructions}


def test_hostile_limit_price_wire_rejects_only_that_order() -> None:
    book = ApprovedList(orders=(_order("intent_bad"), _order("intent_good")))
    batch = build_instructions(
        book, ACCOUNT, limit_prices={"intent_bad": "1e300", "intent_good": "199.99"}
    )
    assert "intent_bad" in batch.rejected
    assert [i.text for i in batch.instructions] == ["intent_good"]
    assert batch.instructions[0].price == "199.99"


def test_every_order_bad_still_returns_batch() -> None:
    """A fully-poisoned batch returns empty instructions — never raises."""
    bad1 = _poison(_order("intent_b1"), "reference_price", float("nan"))
    bad2 = _poison(_order("intent_b2"), "quantity", 1e300)
    batch = build_instructions(ApprovedList(orders=(bad1, bad2)), ACCOUNT)
    assert batch.instructions == ()
    assert set(batch.rejected) == {"intent_b1", "intent_b2"}


def test_intent_id_stable_under_float_jitter() -> None:
    kwargs = dict(
        strategy_id="strat", strategy_hash="a" * 64, symbol="AAPL",
        planned_execution_date=date(2026, 11, 24), current_qty=0.0,
    )
    assert deterministic_intent_id(target_qty=100.0, **kwargs) == (
        deterministic_intent_id(target_qty=100.00000000000001, **kwargs))
    assert deterministic_intent_id(target_qty=4, **kwargs) == (
        deterministic_intent_id(target_qty=4.0, **kwargs))


def test_intent_id_changes_with_economics_not_repr() -> None:
    kwargs = dict(
        strategy_id="strat", strategy_hash="a" * 64, symbol="AAPL",
        planned_execution_date=date(2026, 11, 24), current_qty=0.0,
    )
    assert deterministic_intent_id(target_qty=100.0, **kwargs) != (
        deterministic_intent_id(target_qty=100.000001, **kwargs))


def test_fee_amount_type_normalizes() -> None:
    kw = dict(broker_order_ids=("BO1",), observed_at=NOW)
    assert FeeRecord(amount=2, **kw) == FeeRecord(amount=2.0, **kw)


def test_fee_rejects_delimiter_injection_and_nonfinite() -> None:
    with pytest.raises(ValueError):
        FeeRecord(broker_order_ids=("BO+inj",), amount=1.0, observed_at=NOW)
    for amount in (float("nan"), float("inf"), 0.0, -1.0):
        with pytest.raises(ValueError):
            FeeRecord(broker_order_ids=("BO1",), amount=amount, observed_at=NOW)


def _writer(store: ProgressStore, errors: list[BaseException], n: int) -> None:
    try:
        for i in range(n):
            store.get_or_create_run(
                session=date(2026, 11, 20 + (i % 4)),
                strategy_id="s",
                strategy_hash="b" * 64,
                data_cutoff=date(2026, 11, 20),
            )
    except BaseException as exc:  # noqa: BLE001 - surface any escape to the test
        errors.append(exc)


def test_progress_store_survives_concurrent_writer_and_readers(tmp_path) -> None:
    """WAL mode: a live writer plus concurrent readers must never hit
    'database is locked' escaping as a raw OperationalError."""
    path = tmp_path / "progress.sqlite"
    store = ProgressStore(path)
    store.get_or_create_run(
        session=date(2026, 11, 24), strategy_id="s",
        strategy_hash="b" * 64, data_cutoff=date(2026, 11, 24),
    )
    mode = sqlite3.connect(path).execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"

    errors: list[BaseException] = []
    stop = threading.Event()

    def reader() -> None:
        conn = sqlite3.connect(path, timeout=5)
        try:
            while not stop.is_set():
                conn.execute("SELECT count(*) FROM cycle_runs").fetchone()
        except sqlite3.OperationalError as exc:
            errors.append(exc)
        finally:
            conn.close()

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [
        threading.Thread(target=_writer, args=(store, errors, 12))
        for _ in range(2)
    ]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join(timeout=30)
    stop.set()
    for t in readers:
        t.join(timeout=30)
    assert not errors, f"concurrent access leaked errors: {errors!r}"
    assert not any(t.is_alive() for t in writers)


def test_progress_get_or_create_idempotent_under_same_pins(tmp_path) -> None:
    store = ProgressStore(tmp_path / "p.sqlite")
    a = store.get_or_create_run(
        session=date(2026, 11, 24), strategy_id="s",
        strategy_hash="b" * 64, data_cutoff=date(2026, 11, 24),
    )
    b = store.get_or_create_run(
        session=date(2026, 11, 24), strategy_id="s",
        strategy_hash="b" * 64, data_cutoff=date(2026, 11, 24),
    )
    assert a.run_id == b.run_id
    with pytest.raises(ProgressError, match="pinned to strategy"):
        store.get_or_create_run(
            session=date(2026, 11, 24), strategy_id="s",
            strategy_hash="c" * 64, data_cutoff=date(2026, 11, 24),
        )
