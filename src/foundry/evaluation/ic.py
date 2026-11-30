"""Cross-sectional Spearman Rank IC and inference summaries."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd
from scipy import stats

_EPSILON = 1e-12


@dataclass(frozen=True, slots=True)
class ICMetrics:
    mean_rank_ic: float
    ic_standard_deviation: float
    icir: float
    positive_ic_ratio: float
    t_statistic: float
    p_value: float
    coverage: float
    valid_observations: int
    eligible_observations: int
    valid_periods: int

    def to_dict(self) -> dict[str, float | int]:
        return asdict(self)


def aligned_forward_open_to_close_returns(
    frame: pd.DataFrame, *, lag_sessions: int = 1, time_column: str | None = None
) -> pd.Series:
    """Align session T with each symbol's T+lag open-to-close return."""

    if lag_sessions < 1:
        raise ValueError("forward-return lag must be at least one session")
    column = time_column or ("timestamp" if "timestamp" in frame.columns else "date")
    required = {"symbol", column, "open", "close"}
    missing = sorted(required.difference(frame.columns))
    if missing:
        raise ValueError(f"market frame is missing required columns: {', '.join(missing)}")
    working = frame.loc[:, ["symbol", column, "open", "close"]].copy()
    working["__position"] = np.arange(len(working), dtype=int)
    working[column] = pd.to_datetime(working[column])
    if working[column].isna().any():
        raise ValueError("market frame contains missing sessions")
    if working[["symbol", column]].duplicated().any():
        raise ValueError("market frame contains duplicate (symbol, session) rows")
    working = working.sort_values(["symbol", column], kind="mergesort").reset_index(drop=True)
    open_prices = pd.to_numeric(working["open"], errors="raise").astype(float)
    close_prices = pd.to_numeric(working["close"], errors="raise").astype(float)
    one_session_return = close_prices / open_prices - 1.0
    working["__session_position"] = working[column].rank(method="dense").astype("int64") - 1
    forward = one_session_return.groupby(working["symbol"], sort=False, observed=True).shift(
        -lag_sessions
    )
    forward_position = (
        working["__session_position"]
        .groupby(working["symbol"], sort=False, observed=True)
        .shift(-lag_sessions)
    )
    exact_horizon = forward_position.sub(working["__session_position"]).eq(lag_sessions)
    forward = forward.where(exact_horizon)
    restored = np.full(len(working), np.nan, dtype=float)
    restored[working["__position"].to_numpy(dtype=int)] = forward.to_numpy(dtype=float)
    return pd.Series(restored, index=frame.index, name="forward_return")


def calculate_rank_ic(
    signals: pd.Series,
    forward_returns: pd.Series,
    sessions: pd.Series,
    *,
    annualization: int = 252,
    min_cross_section: int = 2,
) -> ICMetrics:
    if not (len(signals) == len(forward_returns) == len(sessions)):
        raise ValueError("signals, forward returns, and sessions must have equal length")
    if annualization < 1 or min_cross_section < 2:
        raise ValueError("invalid IC evaluation configuration")

    evaluation = pd.DataFrame(
        {
            "signal": pd.to_numeric(signals.reset_index(drop=True), errors="coerce"),
            "forward_return": pd.to_numeric(
                forward_returns.reset_index(drop=True), errors="coerce"
            ),
            "session": pd.to_datetime(sessions.reset_index(drop=True)),
        }
    )
    eligible_observations = len(evaluation)
    pair_valid = np.isfinite(evaluation["signal"]) & np.isfinite(evaluation["forward_return"])
    valid_observations = int(pair_valid.sum())
    coverage = valid_observations / eligible_observations if eligible_observations else 0.0

    period_ics: list[float] = []
    for _, group in evaluation.loc[pair_valid].groupby("session", sort=True, observed=True):
        if len(group) < min_cross_section:
            continue
        if group["signal"].nunique() < 2 or group["forward_return"].nunique() < 2:
            continue
        coefficient = float(stats.spearmanr(group["signal"], group["forward_return"]).statistic)
        if math.isfinite(coefficient):
            period_ics.append(coefficient)

    if not period_ics:
        nan = float("nan")
        return ICMetrics(
            mean_rank_ic=nan,
            ic_standard_deviation=nan,
            icir=nan,
            positive_ic_ratio=nan,
            t_statistic=nan,
            p_value=nan,
            coverage=coverage,
            valid_observations=valid_observations,
            eligible_observations=eligible_observations,
            valid_periods=0,
        )

    values = np.asarray(period_ics, dtype=float)
    mean_ic = float(values.mean())
    standard_deviation = float(values.std(ddof=1)) if len(values) > 1 else float("nan")
    if math.isfinite(standard_deviation) and standard_deviation > _EPSILON:
        icir = mean_ic / standard_deviation * math.sqrt(annualization)
        t_statistic = mean_ic / (standard_deviation / math.sqrt(len(values)))
        p_value = float(2.0 * stats.t.sf(abs(t_statistic), df=len(values) - 1))
    else:
        icir = t_statistic = p_value = float("nan")

    return ICMetrics(
        mean_rank_ic=mean_ic,
        ic_standard_deviation=standard_deviation,
        icir=icir,
        positive_ic_ratio=float((values > 0).mean()),
        t_statistic=t_statistic,
        p_value=p_value,
        coverage=coverage,
        valid_observations=valid_observations,
        eligible_observations=eligible_observations,
        valid_periods=len(values),
    )
