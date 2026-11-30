"""The fixed strategy wrapper used to compare signal quality.

Defaults are Foundry's competition values (BUILD.md §4): weekly rebalance,
0.25 quantiles (12 names per side on the 50-name universe), $100k NAV, the
Moomoo fee schedule, $500 minimum order and 600 bps/yr short borrow.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from foundry.backtest.costs import CostModel
from foundry.domain.portfolio_rules import selection_count


class InsufficientUniverseError(ValueError):
    """The configured exposure cannot fit under the per-name cap."""


@dataclass(frozen=True, slots=True)
class StrategyTemplate:
    rebalance: str = "weekly"
    signal_lag_days: int = 1
    long_quantile: float = 0.25
    short_quantile: float = 0.25
    weighting: str = "equal"
    max_position_weight: float = 0.05
    gross_exposure: float = 1.0
    transaction_cost_bps: float = 5.0
    commission_bps: float = 0.0
    spread_bps: float | None = 2.0
    slippage_bps: float | None = 3.0
    impact_coefficient: float = 0.10
    sqrt_impact_coefficient: float = 0.0
    gross_notional: float = 100_000.0
    borrow_bps_annual: float = 600.0
    per_order_fee: float = 0.99
    per_share_sell_fee: float = 0.000166
    sell_fee_cap_per_order: float = 8.30
    min_order_notional: float = 500.0
    annualization: int = 252
    delisting_terminal_return: float = -0.30

    def __post_init__(self) -> None:
        if self.rebalance not in ("daily", "weekly", "monthly"):
            raise ValueError("rebalance must be daily, weekly, or monthly")
        if self.signal_lag_days < 1:
            raise ValueError("signal lag must be at least one session")
        if not 0 < self.long_quantile <= 0.5 or not 0 < self.short_quantile <= 0.5:
            raise ValueError("long and short quantiles must be in (0, 0.5]")
        if self.long_quantile + self.short_quantile > 1:
            raise ValueError("long and short selections cannot overlap")
        if self.weighting != "equal":
            raise ValueError("V1 implements equal weighting only")
        if not 0 < self.max_position_weight <= 1:
            raise ValueError("max position weight must be in (0, 1]")
        if not 0 < self.gross_exposure <= 2:
            raise ValueError("gross exposure must be in (0, 2]")
        self.cost_model()
        if self.annualization < 1:
            raise ValueError("annualization must be positive")
        if not -1.0 <= self.delisting_terminal_return < float("inf"):
            raise ValueError("delisting_terminal_return must be >= -1")

    def cost_model(self) -> CostModel:
        """The single cost model for research, gates and paper (every term passed)."""

        return CostModel(
            transaction_cost_bps=self.transaction_cost_bps,
            commission_bps=self.commission_bps,
            spread_bps=self.spread_bps,
            slippage_bps=self.slippage_bps,
            borrow_bps_annual=self.borrow_bps_annual,
            impact_coefficient=self.impact_coefficient,
            sqrt_impact_coefficient=self.sqrt_impact_coefficient,
            gross_notional=self.gross_notional,
            per_order_fee=self.per_order_fee,
            per_share_sell_fee=self.per_share_sell_fee,
            sell_fee_cap_per_order=self.sell_fee_cap_per_order,
            min_order_notional=self.min_order_notional,
        )


def _leg_sizes(universe_size: int, template: StrategyTemplate) -> tuple[int, int, float]:
    """Validate the universe against the template and return leg sizes/exposure."""

    long_count = selection_count(universe_size, template.long_quantile)
    short_count = selection_count(universe_size, template.short_quantile)
    if long_count + short_count > universe_size:
        raise InsufficientUniverseError("long and short selections would overlap")
    leg_exposure = template.gross_exposure / 2.0
    if long_count * template.max_position_weight + 1e-12 < leg_exposure:
        raise InsufficientUniverseError(
            "long leg cannot meet gross exposure under max_position_weight"
        )
    if short_count * template.max_position_weight + 1e-12 < leg_exposure:
        raise InsufficientUniverseError(
            "short leg cannot meet gross exposure under max_position_weight"
        )
    return long_count, short_count, leg_exposure


def equal_weight_targets_from_arrays(
    signals: np.ndarray,
    symbols: np.ndarray,
    template: StrategyTemplate,
) -> np.ndarray:
    """Numpy core for one cross-section: weights aligned to the input order.

    ``signals`` is a float array of per-symbol scores (NaN excludes a name) and
    ``symbols`` is the parallel string array used for the deterministic
    tie-break. This is the single selection implementation; the pandas-facing
    :func:`equal_weight_targets` wraps it so the engine can build every
    session's targets without constructing a DataFrame per rebalance.
    """

    result = np.zeros(signals.shape[0], dtype=float)
    finite = np.isfinite(signals)
    if not finite.any():
        return result
    eligible = signals[finite]
    # Stable ascending sort by signal, ties broken by symbol (lexsort keys are
    # primary-last), matching the previous sort_values(..., kind="mergesort").
    order = np.lexsort((symbols[finite].astype(str), eligible))
    long_count, short_count, leg_exposure = _leg_sizes(order.size, template)
    positions = np.flatnonzero(finite)
    result[positions[order[:short_count]]] = -leg_exposure / short_count
    result[positions[order[-long_count:]]] = leg_exposure / long_count
    return result


def equal_weight_targets(signals: pd.Series, template: StrategyTemplate) -> pd.Series:
    """Construct deterministic high-signal long / low-signal short weights."""

    values = equal_weight_targets_from_arrays(
        signals.to_numpy(dtype=float),
        np.asarray(signals.index, dtype=object),
        template,
    )
    return pd.Series(values, index=signals.index, dtype=float)
