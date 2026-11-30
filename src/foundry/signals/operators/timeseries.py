"""Per-symbol rolling operators."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import pandas as pd

from .arithmetic import safe_divide


def continuous_session_segments(symbols: pd.Series, sessions: pd.Series) -> pd.Series:
    """Identify per-symbol runs with no gaps in the observed market session sequence.

    The global sequence is derived from the sessions present in the supplied panel. A
    symbol that disappears for one of those sessions and later returns starts a new
    segment, so rolling calculations cannot carry state across a membership/data gap.
    """

    if len(symbols) != len(sessions):
        raise ValueError("symbols and sessions must have equal length")
    normalized = pd.Series(pd.to_datetime(sessions), index=sessions.index)
    if normalized.isna().any():
        raise ValueError("time-series operators require finite sessions")
    session_positions = normalized.rank(method="dense").astype("int64") - 1
    prior_positions = session_positions.groupby(symbols, sort=False, observed=True).shift(1)
    starts_segment = prior_positions.isna() | session_positions.sub(prior_positions).ne(1)
    return starts_segment.groupby(symbols, sort=False, observed=True).cumsum().astype("int64")


def _group_transform(
    values: pd.Series,
    symbols: pd.Series,
    transform: Callable[[pd.Series], pd.Series],
    sessions: pd.Series | None = None,
) -> pd.Series:
    if sessions is None:
        return values.groupby(symbols, sort=False, observed=True).transform(transform)
    segments = continuous_session_segments(symbols, sessions)
    return values.groupby([symbols, segments], sort=False, observed=True).transform(transform)


def ts_return(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    lagged = _group_transform(values, symbols, lambda group: group.shift(window), sessions)
    return safe_divide(values, lagged) - 1.0


def ts_delta(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    lagged = _group_transform(values, symbols, lambda group: group.shift(window), sessions)
    return values - lagged


def ts_mean(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    return _group_transform(
        values,
        symbols,
        lambda group: group.rolling(window, min_periods=window).mean(),
        sessions,
    )


def ts_std(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    return _group_transform(
        values,
        symbols,
        lambda group: group.rolling(window, min_periods=window).std(ddof=0),
        sessions,
    )


def ts_min(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    return _group_transform(
        values,
        symbols,
        lambda group: group.rolling(window, min_periods=window).min(),
        sessions,
    )


def ts_max(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    return _group_transform(
        values,
        symbols,
        lambda group: group.rolling(window, min_periods=window).max(),
        sessions,
    )


def _last_percentile_rank(window_values: np.ndarray) -> float:
    if not np.isfinite(window_values).all() or len(window_values) < 2:
        return float("nan")
    final = window_values[-1]
    less = float(np.sum(window_values < final))
    equal = float(np.sum(window_values == final))
    average_rank = less + (equal + 1.0) / 2.0
    return (average_rank - 1.0) / (len(window_values) - 1.0)


def ts_rank(
    values: pd.Series,
    symbols: pd.Series,
    window: int,
    sessions: pd.Series | None = None,
) -> pd.Series:
    return _group_transform(
        values,
        symbols,
        lambda group: group.rolling(window, min_periods=window).apply(
            _last_percentile_rank, raw=True
        ),
        sessions,
    )
