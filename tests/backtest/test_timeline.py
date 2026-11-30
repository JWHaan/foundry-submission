from __future__ import annotations

import pandas as pd
import pytest

from foundry.backtest import BacktestTimeline, chronological_split


def test_signal_session_maps_to_next_execution_session() -> None:
    sessions = tuple(pd.to_datetime(["2024-01-05", "2024-01-08", "2024-01-09"]))
    timeline = BacktestTimeline(sessions)

    assert timeline.execution_session(sessions[0]) == sessions[1]
    assert timeline.execution_session(sessions[1]) == sessions[2]
    assert timeline.execution_session(sessions[2]) is None
    assert timeline.points()[0].return_start == sessions[1]


def test_same_session_execution_is_forbidden() -> None:
    timeline = BacktestTimeline(tuple(pd.to_datetime(["2024-01-01", "2024-01-02"])))

    with pytest.raises(ValueError, match="at least one"):
        timeline.execution_session("2024-01-01", lag_sessions=0)


def test_weight_lag_uses_market_sessions_not_calendar_days() -> None:
    sessions = tuple(pd.to_datetime(["2024-01-05", "2024-01-08"]))
    timeline = BacktestTimeline(sessions)
    targets = pd.DataFrame({"A": [0.5, -0.5]}, index=sessions)

    execution = timeline.lag_weights(targets)

    assert execution.iloc[0, 0] == 0.0
    assert execution.iloc[1, 0] == 0.5


def test_chronological_split_never_overlaps() -> None:
    sessions = tuple(pd.date_range("2024-01-01", periods=10))
    split = chronological_split(sessions, train_fraction=0.7)

    assert len(split.train_sessions) == 7
    assert len(split.validation_sessions) == 3
    assert split.train_end < split.validation_start
