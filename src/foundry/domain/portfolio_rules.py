"""Shared deterministic portfolio-selection rules for research and paper paths."""

from __future__ import annotations

import math


def selection_count(universe_size: int, quantile: float) -> int:
    """Select the same minimum-one, floor-quantile count everywhere."""

    if universe_size < 1 or not math.isfinite(quantile) or quantile < 0:
        raise ValueError("selection count inputs are invalid")
    if quantile == 0:
        return 0
    return min(universe_size, max(1, math.floor(universe_size * quantile)))
