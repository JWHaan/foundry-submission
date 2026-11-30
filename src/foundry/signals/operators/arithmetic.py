"""Pure arithmetic operators with project-wide numerical safety semantics."""

from __future__ import annotations

import numpy as np
import pandas as pd


def safe_divide(numerator: pd.Series, denominator: pd.Series, *, eps: float = 1e-12) -> pd.Series:
    """Divide aligned series, returning NaN for effectively-zero denominators."""

    left = numerator.astype(float)
    right = denominator.astype(float)
    valid = np.isfinite(left) & np.isfinite(right) & (right.abs() > eps)
    result = pd.Series(np.nan, index=left.index, dtype=float)
    result.loc[valid] = left.loc[valid] / right.loc[valid]
    return result
