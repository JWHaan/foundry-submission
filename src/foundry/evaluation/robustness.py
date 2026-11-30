"""Small bounded robustness checks for V1 candidate assessment."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .portfolio_metrics import calculate_portfolio_metrics


@dataclass(frozen=True, slots=True)
class TrainValidationDecay:
    train_sharpe: float
    validation_sharpe: float
    validation_to_train_ratio: float
    decay: float
    passed: bool


def evaluate_train_validation_decay(
    train_sharpe: float, validation_sharpe: float, *, minimum_ratio: float = 0.60
) -> TrainValidationDecay:
    if minimum_ratio < 0:
        raise ValueError("minimum ratio cannot be negative")
    if not math.isfinite(train_sharpe) or train_sharpe <= 0:
        ratio = float("nan")
        passed = False
    else:
        ratio = validation_sharpe / train_sharpe
        passed = math.isfinite(ratio) and ratio >= minimum_ratio
    decay = 1.0 - ratio if math.isfinite(ratio) else float("nan")
    return TrainValidationDecay(train_sharpe, validation_sharpe, ratio, decay, passed)


@dataclass(frozen=True, slots=True)
class SubperiodConsistencyResult:
    passed: bool
    subperiod_sharpes: tuple[float, ...]
    positive_fraction: float


def evaluate_subperiod_consistency(
    returns: pd.Series,
    *,
    subperiods: int = 3,
    minimum_positive_fraction: float = 2 / 3,
    annualization: int = 252,
) -> SubperiodConsistencyResult:
    values = pd.Series(returns, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    if subperiods < 2 or not 0 < minimum_positive_fraction <= 1:
        raise ValueError("invalid subperiod configuration")
    if len(values) < subperiods * 2:
        return SubperiodConsistencyResult(False, (), 0.0)
    sharpes = tuple(
        calculate_portfolio_metrics(
            pd.Series(part, dtype=float), annualization=annualization
        ).sharpe_ratio
        for part in np.array_split(values.to_numpy(dtype=float), subperiods)
    )
    positive_fraction = sum(math.isfinite(value) and value > 0 for value in sharpes) / len(sharpes)
    return SubperiodConsistencyResult(
        passed=positive_fraction >= minimum_positive_fraction,
        subperiod_sharpes=sharpes,
        positive_fraction=positive_fraction,
    )


@dataclass(frozen=True, slots=True)
class CostSensitivityResult:
    passed: bool
    cumulative_returns: tuple[tuple[float, float], ...]
    worst_cumulative_return: float


def evaluate_cost_sensitivity(
    gross_returns: pd.Series,
    traded_fraction: pd.Series,
    *,
    base_cost_bps: float = 5.0,
    multipliers: tuple[float, ...] = (0.0, 1.0, 1.5, 2.0, 3.0),
) -> CostSensitivityResult:
    gross = pd.Series(gross_returns, dtype=float).reset_index(drop=True)
    traded = pd.Series(traded_fraction, dtype=float).reset_index(drop=True)
    if len(gross) != len(traded):
        raise ValueError("gross returns and traded fractions must align")
    if base_cost_bps < 0 or any(multiplier < 0 for multiplier in multipliers):
        raise ValueError("cost assumptions cannot be negative")
    outcomes: list[tuple[float, float]] = []
    for multiplier in multipliers:
        net = pd.Series(
            gross.to_numpy(dtype=np.float64)
            - traded.to_numpy(dtype=np.float64) * base_cost_bps * multiplier / 10_000.0,
            dtype=float,
        )
        cumulative = calculate_portfolio_metrics(net).cumulative_return
        outcomes.append((multiplier, cumulative))
    worst = min(value for _, value in outcomes) if outcomes else float("nan")
    return CostSensitivityResult(
        passed=math.isfinite(worst) and worst > 0,
        cumulative_returns=tuple(outcomes),
        worst_cumulative_return=worst,
    )


def evaluate_total_cost_sensitivity(
    gross_returns: pd.Series,
    total_cost: pd.Series,
    *,
    multipliers: tuple[float, ...] = (0.0, 1.0, 1.5, 2.0, 3.0),
) -> CostSensitivityResult:
    """Foundry cost stress: scale the whole per-session cost stack.

    ``evaluate_cost_sensitivity`` re-prices a flat bps rate only, which misses
    the Moomoo per-order and per-share fees and the 600 bps borrow. Here
    ``total_cost`` is the backtest's own per-session cost (transaction + impact
    + borrow + fees, as fractions of NAV), so every multiplier stresses exactly
    the model used for research, gates and paper. Passes when the worst
    cumulative net return over the grid stays positive.
    """

    gross = pd.Series(gross_returns, dtype=float).reset_index(drop=True)
    cost = pd.Series(total_cost, dtype=float).reset_index(drop=True)
    if len(gross) != len(cost):
        raise ValueError("gross returns and costs must align")
    if not multipliers or any(not math.isfinite(m) or m < 0 for m in multipliers):
        raise ValueError("cost multipliers must be finite and non-negative")
    if not np.isfinite(cost.to_numpy(dtype=float)).all() or bool((cost < 0).any()):
        raise ValueError("costs must be finite and non-negative")
    outcomes: list[tuple[float, float]] = []
    for multiplier in multipliers:
        net = pd.Series(
            gross.to_numpy(dtype=np.float64) - cost.to_numpy(dtype=np.float64) * multiplier,
            dtype=float,
        )
        outcomes.append((multiplier, calculate_portfolio_metrics(net).cumulative_return))
    worst = min(value for _, value in outcomes)
    return CostSensitivityResult(
        passed=math.isfinite(worst) and worst > 0,
        cumulative_returns=tuple(outcomes),
        worst_cumulative_return=worst,
    )
