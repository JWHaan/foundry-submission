"""End-to-end projection of P&L, the decision log and agent run history through the publisher."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_publisher import (
    CANARY,
    add_event,
    add_fill,
    add_intent,
    at,
    make_ledger,
    write_live_runtime,
)

from foundry.domain.order import BrokerPosition
from foundry.telemetry import publisher


@pytest.fixture
def runtime(tmp_path: Path) -> Path:
    root = tmp_path / "runtime"
    (root / "artifacts").mkdir(parents=True)
    return root


def _explained_ledger(root: Path, *, fee: float | None = 2.0) -> None:
    """Every share is explained by recorded fills: buy 100 @ 10, sell 40 @ 12, hold 60."""

    db = make_ledger(
        root / "ledger.sqlite",
        snapshots=[
            ([], 10_000.0, at(-1), "run_a"),
            (
                [BrokerPosition(symbol="XYZ", quantity=60, market_price=11.0)],
                9_480.0,
                at(2),
                "run_b",
            ),
        ],
    )
    add_intent(
        db,
        run_id="run_a",
        intent_id="intent_open",
        symbol="XYZ",
        side="BUY",
        current=0,
        delta=100,
        price=10.0,
    )
    add_intent(
        db,
        run_id="run_b",
        intent_id="intent_trim",
        symbol="XYZ",
        side="SELL",
        current=100,
        delta=-40,
        price=12.0,
    )
    add_fill(
        db,
        intent_id="intent_open",
        broker_order_id="bo_open",
        quantity=100,
        notional=1000.0,
        observed=at(0.5),
    )
    add_fill(
        db,
        intent_id="intent_trim",
        broker_order_id="bo_trim",
        quantity=40,
        notional=480.0,
        observed=at(1.5),
    )
    if fee is not None:
        add_event(
            db,
            kind="fees",
            intent_id=None,
            payload={"broker_order_ids": ["bo_open", "bo_trim"], "amount": fee},
        )
    db.commit()
    db.close()


def test_explained_holding_gets_average_cost_and_net_pnl(runtime: Path) -> None:
    _explained_ledger(runtime)
    snap = publisher.build_snapshot(runtime, now=at(3))
    (position,) = snap.portfolio.positions
    assert position.avg_price == pytest.approx(10.0)
    assert position.pnl == pytest.approx(60.0)  # (11 - 10) * 60
    assert snap.summary.unrealized_pnl == pytest.approx(60.0)
    assert snap.summary.realized_pnl == pytest.approx(80.0)  # (12 - 10) * 40
    assert snap.summary.fees == pytest.approx(2.0)
    assert snap.summary.net_pnl == pytest.approx(138.0)
    by_side = {t.side: t for t in snap.trades}
    assert by_side["sell"].realized_pnl == pytest.approx(80.0)
    assert by_side["buy"].realized_pnl is None  # an opening order realises nothing
    for code in ("cost_basis_unavailable", "pnl_unavailable", "realized_pnl_incomplete"):
        assert code not in snap.limitations


def test_missing_fees_leave_net_pnl_null(runtime: Path) -> None:
    _explained_ledger(runtime, fee=None)
    snap = publisher.build_snapshot(runtime, now=at(3))
    assert snap.summary.fees is None
    assert snap.summary.net_pnl is None
    assert snap.summary.realized_pnl == pytest.approx(80.0)
    assert "fees_unattributed" in snap.limitations


def _baseline_explained_ledger(root: Path) -> None:
    """Every share is explained by the baseline plus fills: 60 seeded @ 10, sell 40 @ 12."""

    db = make_ledger(
        root / "ledger.sqlite",
        snapshots=[
            (
                [BrokerPosition(symbol="XYZ", quantity=60, market_price=10.0)],
                10_000.0,
                at(-1),
                "run_a",
            ),  # baseline: the holding predates the ledger's fills
            (
                [BrokerPosition(symbol="XYZ", quantity=20, market_price=11.0)],
                9_480.0,
                at(2),
                "run_b",
            ),
        ],
    )
    add_intent(
        db,
        run_id="run_b",
        intent_id="intent_trim",
        symbol="XYZ",
        side="SELL",
        current=60,
        delta=-40,
        price=12.0,
    )
    add_fill(
        db,
        intent_id="intent_trim",
        broker_order_id="bo_trim",
        quantity=40,
        notional=480.0,
        observed=at(1.5),
    )
    add_event(
        db,
        kind="fees",
        intent_id=None,
        payload={"broker_order_ids": ["bo_trim"], "amount": 2.0},
    )
    db.commit()
    db.close()


def test_baseline_seeded_holding_reports_pnl_since_the_baseline_mark(runtime: Path) -> None:
    """Pre-ledger shares are costed at the baseline's market_price: the sell realises
    (12 - 10) * 40 and the remainder marks (11 - 10) * 20 — P&L since the baseline,
    not the true broker cost."""

    _baseline_explained_ledger(runtime)
    snap = publisher.build_snapshot(runtime, now=at(3))
    (position,) = snap.portfolio.positions
    assert position.avg_price == pytest.approx(10.0)  # the baseline mark, not a fill price
    assert position.pnl == pytest.approx(20.0)
    assert snap.summary.unrealized_pnl == pytest.approx(20.0)
    assert snap.summary.realized_pnl == pytest.approx(80.0)
    assert snap.summary.fees == pytest.approx(2.0)
    assert snap.summary.net_pnl == pytest.approx(98.0)
    (trade,) = snap.trades
    assert trade.realized_pnl == pytest.approx(80.0)
    for code in ("cost_basis_unavailable", "pnl_unavailable", "realized_pnl_incomplete"):
        assert code not in snap.limitations


def test_holdings_the_baseline_does_not_cover_leave_cost_and_pnl_null(
    runtime: Path,
) -> None:
    """Honesty check: the baseline seeds AAPL 10 @ 100 but the latest snapshot holds
    AAPL 40 and MSFT 50, so baseline plus fills still cannot explain either holding —
    cost and P&L stay null even though seeded realised values existed mid-replay."""

    write_live_runtime(runtime)  # MSFT absent from the baseline; AAPL under-covered
    snap = publisher.build_snapshot(runtime, now=at(1))
    assert all(p.avg_price is None and p.pnl is None for p in snap.portfolio.positions)
    assert snap.summary.unrealized_pnl is None
    assert snap.summary.realized_pnl is None
    assert snap.summary.net_pnl is None
    assert all(t.realized_pnl is None for t in snap.trades)
    for code in ("cost_basis_unavailable", "pnl_unavailable", "realized_pnl_incomplete"):
        assert code in snap.limitations


def test_decision_log_comes_from_durable_records_without_free_text(runtime: Path) -> None:
    write_live_runtime(runtime)
    snap = publisher.build_snapshot(runtime, now=at(1))
    rows = {row.symbol: row for row in snap.decisions.rows}
    blocked = rows["TSLA"]
    assert (blocked.stage, blocked.outcome) == ("risk_engine", "blocked")
    assert blocked.reason_code == "engine_block"
    assert rows["MSFT"].outcome == "filled" and rows["MSFT"].stage == "broker"
    assert rows["AAPL"].outcome == "filled"
    assert all(row.session == "2026-11-18" for row in snap.decisions.rows)
    text = publisher.snapshot_bytes(snap).decode("utf-8")
    for forbidden in (CANARY, "intent_blocked", "run_new_2", "bo_1", "detail "):
        assert forbidden not in text, forbidden


def test_run_history_reports_seats_credits_and_elapsed_time(runtime: Path) -> None:
    write_live_runtime(runtime)
    history = publisher.build_snapshot(runtime, now=at(1)).governance.run_history
    (cycle,) = history.cycles
    seats = {s.seat: s for s in cycle.seats}
    assert seats["researcher"].credits == pytest.approx(2.5)
    assert seats["researcher"].elapsed_s is None
    assert seats["pm"].outcome == "valid_after_retry" and seats["pm"].attempts == 2
    assert seats["pm"].elapsed_s == pytest.approx(720.0)
    assert seats["risk_auditor"].credits is None  # unknown, not zero
    assert cycle.credits is None
    (day,) = history.daily
    assert (day.session, day.cycles, day.credits, day.researcher) == ("2026-11-18", 1, None, 2.5)
    totals = {s.seat: s for s in history.seats}
    assert totals["executor"].credits == pytest.approx(0.5)
    assert totals["risk_auditor"].defaulted == 1


def test_missing_sources_mark_decisions_and_history_incomplete(runtime: Path) -> None:
    snap = publisher.build_snapshot(runtime, now=at(1))
    assert snap.decisions.rows == []
    assert snap.governance.run_history.cycles == []
    assert "decisions_incomplete" in snap.limitations
    assert "run_history_incomplete" in snap.limitations
    assert snap.summary.realized_pnl is None and snap.summary.net_pnl is None
