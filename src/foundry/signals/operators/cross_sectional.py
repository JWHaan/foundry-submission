"""Cross-sectional operators evaluated independently for each market session."""

from __future__ import annotations

import numpy as np
import pandas as pd


def _percentile_rank(group: pd.Series) -> pd.Series:
    valid_count = int(group.notna().sum())
    if valid_count < 2:
        return pd.Series(np.nan, index=group.index, dtype=float)
    ranks = group.rank(method="average", na_option="keep")
    return (ranks - 1.0) / (valid_count - 1.0)


def rank(values: pd.Series, sessions: pd.Series) -> pd.Series:
    return values.groupby(sessions, sort=False, observed=True).transform(_percentile_rank)


def _zscore(group: pd.Series, eps: float = 1e-12) -> pd.Series:
    mean = group.mean()
    standard_deviation = group.std(ddof=0)
    if not np.isfinite(standard_deviation) or standard_deviation <= eps:
        return pd.Series(np.nan, index=group.index, dtype=float)
    return (group - mean) / standard_deviation


def zscore(values: pd.Series, sessions: pd.Series) -> pd.Series:
    return values.groupby(sessions, sort=False, observed=True).transform(_zscore)


def demean(values: pd.Series, sessions: pd.Series) -> pd.Series:
    means = values.groupby(sessions, sort=False, observed=True).transform("mean")
    return values - means
