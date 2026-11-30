"""Average-cost P&L over hand-built ledger projections (no database, no broker)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from foundry.telemetry.pnl import build_cost_book, position_pnl
from foundry.telemetry.reader import FeeRow, FillRow, IntentRow, LedgerData

T0 = datetime(2026, 11, 19, 14, 0, tzinfo=UTC)


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def _intent(intent_id: str, symbol: str, side: str) -> IntentRow:
    return IntentRow(
        intent_id=intent_id,
        run_id="run-1",
        symbol=symbol,
        side=side,
        current_qty=0.0,
        delta_qty=0.0,
        reference_price=0.0,
    )


def _fill(
    order: str,
    intent_id: str,
    quantity: float,
    price: float,
    minutes: float = 0.0,
    observed: bool = True,
) -> FillRow:
    return FillRow(
        broker_order_id=order,
        intent_id=intent_id,
        cumulative_quantity=quantity,
        cumulative_notional=quantity * price,
        observed_at=_at(minutes) if observed else None,
    )


def _ledger(
    intents: list[IntentRow], fills: list[FillRow], fees: tuple[FeeRow, ...] = ()
) -> LedgerData:
    return LedgerData(
        observed_at=None,
        snapshot=None,
        navs=(),
        intents=tuple(intents),
        approvals=(),
        submitted=frozenset(),
        broker_latest=(),
        fills=tuple(fills),
        events=(),
        fees=fees,
    )


def test_no_ledger_gives_no_book() -> None:
    assert build_cost_book(None) is None
    assert position_pnl(None, "XYZ", 100.0, 12.0) == (None, None)


def test_empty_ledger_has_zero_realised_and_no_books() -> None:
    book = build_cost_book(_ledger([], []))
    assert book is not None
    assert book.books == {}
    assert book.realized_total == 0.0
    assert book.fees_total is None
    assert book.unattributed_fills is False


def test_long_build_up_at_two_prices_uses_average_cost() -> None:
    intents = [_intent("i1", "XYZ", "buy"), _intent("i2", "XYZ", "buy")]
    fills = [_fill("o1", "i1", 100, 10.0, 0), _fill("o2", "i2", 100, 12.0, 1)]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    entry = book.books["XYZ"]
    assert entry.qty == pytest.approx(200.0)
    assert entry.avg_cost == pytest.approx(11.0)
    assert entry.attributable is True
    assert book.realized_by_order == {"o1": None, "o2": None}
    assert book.realized_total == 0.0


def test_partial_sell_realises_against_average_cost() -> None:
    intents = [
        _intent("i1", "XYZ", "buy"),
        _intent("i2", "XYZ", "buy"),
        _intent("i3", "XYZ", "sell"),
    ]
    fills = [
        _fill("o1", "i1", 100, 10.0, 0),
        _fill("o2", "i2", 100, 12.0, 1),
        _fill("o3", "i3", 50, 15.0, 2),
    ]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    entry = book.books["XYZ"]
    assert entry.qty == pytest.approx(150.0)
    assert entry.avg_cost == pytest.approx(11.0)
    assert book.realized_by_order["o3"] == pytest.approx(200.0)
    assert book.realized_by_order["o1"] is None
    assert book.realized_total == pytest.approx(200.0)


def test_short_then_cover_is_the_mirror_image() -> None:
    intents = [_intent("i1", "XYZ", "sell"), _intent("i2", "XYZ", "buy")]
    fills = [_fill("o1", "i1", 100, 20.0, 0), _fill("o2", "i2", 40, 15.0, 1)]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    entry = book.books["XYZ"]
    assert entry.qty == pytest.approx(-60.0)
    assert entry.avg_cost == pytest.approx(20.0)
    assert book.realized_by_order["o2"] == pytest.approx(200.0)
    assert book.realized_total == pytest.approx(200.0)

    # Mark rises from 20 to 25 on a short of 60: the position loses money.
    avg, pnl = position_pnl(book, "XYZ", -60.0, 25.0)
    assert avg == pytest.approx(20.0)
    assert pnl == pytest.approx(-300.0)


def test_crossing_through_zero_opens_remainder_at_fill_price() -> None:
    intents = [_intent("i1", "XYZ", "buy"), _intent("i2", "XYZ", "sell")]
    fills = [_fill("o1", "i1", 100, 10.0, 0), _fill("o2", "i2", 150, 12.0, 1)]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    entry = book.books["XYZ"]
    assert entry.qty == pytest.approx(-50.0)
    assert entry.avg_cost == pytest.approx(12.0)
    assert book.realized_by_order["o2"] == pytest.approx(200.0)


def test_fill_without_intent_sets_flag_and_is_not_attributed() -> None:
    intents = [_intent("i1", "XYZ", "buy")]
    fills = [_fill("o1", "ghost", 100, 10.0, 0), _fill("o2", "i1", 100, 12.0, 1)]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    assert book.unattributed_fills is True
    assert set(book.books) == {"XYZ"}
    assert book.books["XYZ"].qty == pytest.approx(100.0)
    assert book.books["XYZ"].avg_cost == pytest.approx(12.0)
    assert book.books["XYZ"].attributable is True


def test_fill_without_observed_at_makes_symbol_non_attributable() -> None:
    intents = [
        _intent("i1", "XYZ", "buy"),
        _intent("i2", "XYZ", "buy"),
        _intent("i3", "XYZ", "sell"),
    ]
    fills = [
        _fill("o1", "i1", 100, 10.0, observed=False),
        _fill("o2", "i2", 100, 12.0, 1),
        _fill("o3", "i3", 50, 13.0, 2),
    ]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    assert book.unattributed_fills is True
    assert book.books["XYZ"].attributable is False
    assert book.realized_by_order["o3"] is None  # closing cost is unknown
    assert book.realized_total is None
    assert position_pnl(book, "XYZ", 150.0, 12.0) == (None, None)


def test_holding_older_than_ledger_is_not_explained() -> None:
    intents = [_intent("i1", "XYZ", "buy")]
    book = build_cost_book(_ledger(intents, [_fill("o1", "i1", 100, 10.0, 0)]))
    assert book is not None
    assert position_pnl(book, "XYZ", 150.0, 12.0) == (None, None)
    assert position_pnl(book, "XYZ", 100.0 + 1e-7, 12.0) == (
        pytest.approx(10.0),
        pytest.approx(200.0),
    )
    assert position_pnl(book, "XYZ", 100.0, 12.0) == (pytest.approx(10.0), pytest.approx(200.0))
    assert position_pnl(book, "ABC", 100.0, 12.0) == (None, None)


def test_non_finite_mark_keeps_average_but_no_pnl() -> None:
    intents = [_intent("i1", "XYZ", "buy")]
    book = build_cost_book(_ledger(intents, [_fill("o1", "i1", 100, 10.0, 0)]))
    assert position_pnl(book, "XYZ", 100.0, float("nan")) == (pytest.approx(10.0), None)


def test_fees_total_is_none_without_fee_rows_and_summed_with_them() -> None:
    intents = [_intent("i1", "XYZ", "buy"), _intent("i2", "XYZ", "buy")]
    fills = [_fill("o1", "i1", 100, 10.0, 0), _fill("o2", "i2", 100, 12.0, 1)]
    assert build_cost_book(_ledger(intents, fills)).fees_total is None  # type: ignore[union-attr]

    fees = (FeeRow(("o1",), 1.5), FeeRow(("o2",), 2.0))
    book = build_cost_book(_ledger(intents, fills, fees))
    assert book is not None
    assert book.fees_total == pytest.approx(3.5)


def test_ordering_follows_observed_at_not_input_order() -> None:
    intents = [_intent("i1", "XYZ", "buy"), _intent("i2", "XYZ", "sell")]
    # The sell is listed first but happened later; the buy must be applied first.
    fills = [
        _fill("o2", "i2", 50, 15.0, minutes=5),
        _fill("o1", "i1", 100, 10.0, minutes=0),
    ]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    assert book.realized_by_order["o2"] == pytest.approx(250.0)
    assert book.realized_by_order["o1"] is None
    assert book.books["XYZ"].qty == pytest.approx(50.0)
    assert book.books["XYZ"].avg_cost == pytest.approx(10.0)


def test_non_positive_fills_are_skipped() -> None:
    intents = [_intent("i1", "XYZ", "buy")]
    fills = [_fill("o0", "i1", 0.0, 10.0, 0), _fill("o1", "i1", 100, 10.0, 1)]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    assert "o0" not in book.realized_by_order
    assert book.unattributed_fills is False
    assert book.books["XYZ"].qty == pytest.approx(100.0)


def _with_snapshot(ledger: LedgerData, holdings: dict[str, float]) -> LedgerData:
    from dataclasses import replace

    from foundry.telemetry.reader import PositionRow, SnapshotRow

    snapshot = SnapshotRow(
        observed_at=_at(60),
        run_id="run-1",
        cash=0.0,
        positions=tuple(PositionRow(s, q, 10.0) for s, q in holdings.items()),
    )
    return replace(ledger, snapshot=snapshot)


def _with_baseline(ledger: LedgerData, holdings: dict[str, tuple[float, float]]) -> LedgerData:
    """Attach a baseline snapshot; ``holdings`` maps symbol -> (quantity, market_price)."""

    from dataclasses import replace

    from foundry.telemetry.reader import PositionRow, SnapshotRow

    baseline = SnapshotRow(
        observed_at=_at(-60),
        run_id="run-0",
        cash=0.0,
        positions=tuple(PositionRow(s, q, p) for s, (q, p) in holdings.items()),
    )
    return replace(ledger, baseline=baseline)


def test_untimed_fill_makes_every_order_on_the_symbol_unknown() -> None:
    # The untimed buy is not replayed, so the timed sell would look like an opening short.
    intents = [_intent("i1", "XYZ", "buy"), _intent("i2", "XYZ", "sell")]
    fills = [_fill("o1", "i1", 100, 10.0, observed=False), _fill("o2", "i2", 40, 12.0, 5)]
    book = build_cost_book(_ledger(intents, fills))
    assert book is not None
    assert book.realized_by_order == {"o1": None, "o2": None}
    assert book.realized_total is None


def test_pre_ledger_holding_hides_realised_pnl_instead_of_reporting_zero() -> None:
    # The broker holds 60 after a 40-share sell: 100 shares predate the ledger.
    ledger = _with_snapshot(
        _ledger([_intent("i1", "XYZ", "sell")], [_fill("o1", "i1", 40, 12.0)]), {"XYZ": 60.0}
    )
    book = build_cost_book(ledger)
    assert book is not None
    assert book.realized_by_order["o1"] is None
    assert book.realized_total is None
    assert position_pnl(book, "XYZ", 60.0, 12.0) == (None, None)


def test_baseline_snapshot_seeds_cost_for_pre_ledger_shares() -> None:
    # Two shares held before the ledger, marked 342.56 at the baseline, then sold at 350:
    # realised is measured from the baseline mark, not the true broker cost.
    ledger = _with_baseline(
        _ledger([_intent("i1", "AAPL", "sell")], [_fill("o1", "i1", 2, 350.0)]),
        {"AAPL": (2.0, 342.56)},
    )
    book = build_cost_book(ledger)
    assert book is not None
    assert book.realized_by_order["o1"] == pytest.approx(14.88)  # (350 - 342.56) * 2
    assert book.realized_total == pytest.approx(14.88)
    assert book.books["AAPL"].qty == pytest.approx(0.0)


def test_baseline_seed_does_not_explain_holdings_it_does_not_cover() -> None:
    # The baseline covers XYZ only. The snapshot also holds ABC (no baseline row, no
    # fills) and more DEF than its recorded buy explains; both stay unexplained.
    intents = [_intent("i1", "DEF", "buy")]
    ledger = _with_baseline(
        _with_snapshot(
            _ledger(intents, [_fill("o1", "i1", 20, 5.0, 0)]),
            {"XYZ": 10.0, "ABC": 50.0, "DEF": 30.0},
        ),
        {"XYZ": (10.0, 10.0)},
    )
    book = build_cost_book(ledger)
    assert book is not None
    # XYZ is fully explained by the baseline alone and reports since-baseline P&L.
    assert book.books["XYZ"].attributable is True
    assert position_pnl(book, "XYZ", 10.0, 12.0) == (pytest.approx(10.0), pytest.approx(20.0))
    # ABC never enters the book: no cost basis, no P&L.
    assert "ABC" not in book.books
    assert position_pnl(book, "ABC", 50.0, 12.0) == (None, None)
    # DEF's buy explains only 20 of the 30 held: the symbol is not attributable.
    assert book.books["DEF"].attributable is False
    assert book.realized_by_order == {"o1": None}
    assert book.realized_total is None


def test_snapshot_matching_the_replay_keeps_realised_and_cost() -> None:
    intents = [_intent("i1", "XYZ", "buy"), _intent("i2", "XYZ", "sell")]
    fills = [_fill("o1", "i1", 100, 10.0, 0), _fill("o2", "i2", 40, 12.0, 5)]
    book = build_cost_book(_with_snapshot(_ledger(intents, fills), {"XYZ": 60.0}))
    assert book is not None
    assert book.realized_by_order["o2"] == pytest.approx(80.0)
    assert book.realized_total == pytest.approx(80.0)
    assert position_pnl(book, "XYZ", 60.0, 11.0) == (pytest.approx(10.0), pytest.approx(60.0))
