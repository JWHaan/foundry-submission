"""Safe pointwise transforms."""

from __future__ import annotations

import numpy as np
import pandas as pd


def signed_log1p(values: pd.Series) -> pd.Series:
    array = values.to_numpy(dtype=np.float64)
    transformed = np.sign(array) * np.log1p(np.abs(array))
    result: pd.Series = pd.Series(transformed, index=values.index, dtype=float)
    return result
