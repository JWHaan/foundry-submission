"""Rebalance-session detection and turnover reduction (roadmap Phase 2b)."""

from __future__ import annotations

import pandas as pd
import pytest
from legacy import legacy_template

from foundry.backtest.engine import DailyCrossSectionalBacktester
from foundry.backtest.timeline import BacktestTimeline


def _sessions() -> BacktestTimeline:
    # Spans two month boundaries, a Monday holiday (2024-01-15 MLK) so the
    # weekly boundary lands on Tuesday, and a mid-week start.
    dates = [
        "2024-01-03",  # Wed
        "2024-01-04",  # Thu
        "2024-01-05",  # Fri
        "2024-01-08",  # Mon — new ISO week
        "2024-01-16",  # Tue — new ISO week (Mon was a holiday)
        "2024-01-31",  # Wed
        "2024-02-01",  # Thu — new month, new ISO week
        "2024-02-15",  # Thu
        "2024-03-01",  # Fri — new month, same ISO week
    ]
    return BacktestTimeline(sessions=tuple(pd.Timestamp(d) for d in dates))


def test_daily_rebalance_returns_every_session() -> None:
    timeline = _sessions()
    assert timeline.rebalance_sessions("daily") == timeline.sessions


def test_monthly_rebalance_is_first_session_of_each_month() -> None:
    timeline = _sessions()
    assert timeline.rebalance_sessions("monthly") == (
        pd.Timestamp("2024-01-03"),
        pd.Timestamp("2024-02-01"),
        pd.Timestamp("2024-03-01"),
    )


def test_weekly_rebalance_is_first_session_of_each_iso_week() -> None:
    timeline = _sessions()
    # 2024-01-31 (Wed) and 2024-02-01 (Thu) share one ISO week: no boundary.
    assert timeline.rebalance_sessions("weekly") == (
        pd.Timestamp("2024-01-03"),
        pd.Timestamp("2024-01-08"),
        pd.Timestamp("2024-01-16"),
        pd.Timestamp("2024-01-31"),
        pd.Timestamp("2024-02-15"),
        pd.Timestamp("2024-03-01"),
    )


def test_unknown_rebalance_is_rejected() -> None:
    with pytest.raises(ValueError):
        _sessions().rebalance_sessions("hourly")
    with pytest.raises(ValueError):
        legacy_template(rebalance="hourly")


def _rebalancing_market(days: int = 63) -> pd.DataFrame:
    """One session per trading day, stable cross-sectional signal ordering.

    The signal is the symbol's level, so the SAME names are selected every
    session: daily rebalancing still re-trades the whole book each session
    (weights drift with prices), while monthly rebalancing trades rarely.
    """

    dates = pd.bdate_range("2024-01-01", periods=days)
    rows = []
    for session in dates:
        for index in range(20):
            price = 100.0 + index
            drift = 1.0 + 0.0002 * ((session - dates[0]).days + 1)
            rows.append(
                {
                    "symbol": f"US.S{index:02d}",
                    "date": session,
                    "open": price / drift,
                    "close": price,
                    "high": price * 1.001,
                    "low": price * 0.999,
                    "volume": 1_000_000.0,
                }
            )
    return pd.DataFrame(rows)


def test_monthly_book_is_held_between_rebalance_sessions() -> None:
    """A monthly target must carry forward, not go flat on non-rebalance days.

    Guards the engine's ffill of NaN-initialized targets: initializing the
    carry matrix with 0.0 instead of NaN silently flattens the book between
    month boundaries (caught by the research-pipeline integration suite).
    """

    result = DailyCrossSectionalBacktester(
        legacy_template(
            rebalance="monthly", long_quantile=0.25, short_quantile=0.25, max_position_weight=0.50
        )
    ).run(_rebalancing_market(), {"field": "close"})

    exposure = result.execution_weights.abs().sum(axis=1)
    # First session has no lagged position; every later session must be invested.
    assert (exposure.iloc[1:] > 0).all(), exposure.to_list()


@pytest.mark.parametrize("rebalance,expected_max", [("daily", 1.0), ("monthly", 0.05)])
def test_monthly_rebalance_structurally_reduces_turnover(
    rebalance: str,
    expected_max: float,
) -> None:
    result = DailyCrossSectionalBacktester(
        legacy_template(
            rebalance=rebalance, long_quantile=0.25, short_quantile=0.25, max_position_weight=0.50
        )
    ).run(_rebalancing_market(), {"field": "close"})
    # First session's execution is the only forced full rebalance; afterwards
    # the monthly book barely trades while the daily book turns over ~2x/day.
    average_turnover = float(result.daily["turnover"].iloc[1:].mean())
    assert average_turnover <= expected_max, (
        f"{rebalance} rebalancing averaged {average_turnover:.3f} half-notional turnover"
    )
    assert (result.daily["turnover"] >= 0.0).all()
