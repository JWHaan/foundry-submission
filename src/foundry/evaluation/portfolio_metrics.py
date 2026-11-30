"""Hand-auditable portfolio metric formulas."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

_EPSILON = 1e-12


def _finite_series(values: pd.Series | Sequence[float], name: str) -> pd.Series:
    array = pd.Series(values, dtype=float).to_numpy(dtype=np.float64)
    finite_values = array[np.isfinite(array)]
    result: pd.Series = pd.Series(finite_values, dtype=float, name=name)
    return result


@dataclass(frozen=True, slots=True)
class PortfolioMetrics:
    cumulative_return: float
    annualized_return: float
    annualized_volatility: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    max_drawdown: float
    average_turnover: float
    annualized_turnover: float
    hit_rate: float
    number_of_rebalance_periods: int
    cost_adjusted_return: float
    gross_cumulative_return: float
    gross_annualized_return: float
    gross_sharpe_ratio: float
    total_cost: float
    cost_drag: float
    trade_count: int | None
    average_holding_period: float | None
    average_gross_exposure: float | None
    average_net_exposure: float | None
    max_gross_exposure: float | None
    max_abs_net_exposure: float | None

    @property
    def turnover(self) -> float:
        return self.average_turnover

    @property
    def annualized_turnover_multiple(self) -> float:
        """Annualized one-way turnover as a decimal multiple.

        The backtest cost model defines turnover as half of the absolute
        portfolio-weight change. Therefore ``1.0`` means 100% one-way
        portfolio turnover over the annualized horizon.
        """

        return self.annualized_turnover

    @property
    def annualized_turnover_percent(self) -> float:
        """Display form of annualized one-way turnover (for example, 100.0)."""

        return self.annualized_turnover_multiple * 100.0

    def to_dict(self) -> dict[str, float | int | str | None]:
        payload: dict[str, float | int | str | None] = asdict(self)
        # Preserve the original decimal field for compatibility while making
        # the unit explicit for reports and persisted experiment evidence.
        payload.update(
            {
                "annualized_turnover_multiple": self.annualized_turnover_multiple,
                "annualized_turnover_percent": self.annualized_turnover_percent,
                "turnover_definition": (
                    "annualized one-way half-notional portfolio turnover; 1.0 equals 100%"
                ),
            }
        )
        return payload


def _exposure_summary(
    values: pd.Series | Sequence[float] | None,
    *,
    name: str,
    absolute_max: bool = False,
) -> tuple[float | None, float | None]:
    if values is None:
        return None, None
    series = pd.Series(values, dtype=float)
    if len(series) == 0 or not np.isfinite(series.to_numpy(dtype=float)).all():
        raise ValueError(f"{name} must contain finite periods")
    maximum = float(series.abs().max()) if absolute_max else float(series.max())
    return float(series.mean()), maximum


def _execution_statistics(weights: pd.DataFrame | None) -> tuple[int | None, float | None]:
    if weights is None:
        return None, None
    if weights.empty:
        return 0, 0.0
    numeric = weights.apply(pd.to_numeric, errors="raise").astype(float)
    if not np.isfinite(numeric.to_numpy(dtype=float)).all():
        raise ValueError("execution weights must be finite")
    previous = numeric.shift(1, fill_value=0.0)
    trade_count = int(((numeric - previous).abs() > _EPSILON).to_numpy().sum())
    holding_periods: list[int] = []
    for column in numeric.columns:
        run = 0
        for active in (numeric[column].abs() > _EPSILON).to_numpy(dtype=bool):
            if active:
                run += 1
            elif run:
                holding_periods.append(run)
                run = 0
        if run:
            holding_periods.append(run)
    average_holding = float(np.mean(holding_periods)) if holding_periods else 0.0
    return trade_count, average_holding


def calculate_portfolio_metrics(
    net_returns: pd.Series | Sequence[float],
    *,
    turnover: pd.Series | Sequence[float] | None = None,
    gross_returns: pd.Series | Sequence[float] | None = None,
    costs: pd.Series | Sequence[float] | None = None,
    execution_weights: pd.DataFrame | None = None,
    gross_exposure: pd.Series | Sequence[float] | None = None,
    net_exposure: pd.Series | Sequence[float] | None = None,
    annualization: int = 252,
    risk_free_rate: float = 0.0,
    minimum_acceptable_return: float = 0.0,
) -> PortfolioMetrics:
    """Calculate V1 metrics from finite per-period decimal returns.

    Annualized return is geometric CAGR; volatility and Sharpe use sample standard
    deviation. Maximum drawdown is stored as a positive loss magnitude.
    """

    if annualization < 1:
        raise ValueError("annualization must be positive")
    returns = _finite_series(net_returns, "net_return")
    if returns.empty:
        raise ValueError("at least one finite return is required")
    if (returns <= -1.0).any():
        raise ValueError("period returns cannot be less than or equal to -100%")

    equity = (1.0 + returns).cumprod()
    cumulative_return = float(equity.iloc[-1] - 1.0)
    annualized_return = float(equity.iloc[-1] ** (annualization / len(returns)) - 1.0)

    excess = returns - risk_free_rate / annualization
    standard_deviation = float(excess.std(ddof=1)) if len(excess) > 1 else float("nan")
    annualized_volatility = (
        standard_deviation * math.sqrt(annualization)
        if math.isfinite(standard_deviation)
        else float("nan")
    )
    sharpe = (
        float(excess.mean()) / standard_deviation * math.sqrt(annualization)
        if math.isfinite(standard_deviation) and standard_deviation > _EPSILON
        else float("nan")
    )

    mar_per_period = minimum_acceptable_return / annualization
    downside = np.minimum(returns.to_numpy(dtype=float) - mar_per_period, 0.0)
    annualized_downside_deviation = float(
        math.sqrt(float(np.mean(np.square(downside)))) * math.sqrt(annualization)
    )
    sortino = (
        float((returns - mar_per_period).mean()) * annualization / annualized_downside_deviation
        if annualized_downside_deviation > _EPSILON
        else float("nan")
    )

    drawdown = equity / equity.cummax() - 1.0
    max_drawdown = float(-drawdown.min())
    calmar = annualized_return / max_drawdown if max_drawdown > _EPSILON else float("nan")
    hit_rate = float((returns > 0).mean())

    turnover_values = (
        _finite_series(turnover, "turnover")
        if turnover is not None
        else pd.Series(0.0, index=returns.index, dtype=float)
    )
    average_turnover = float(turnover_values.mean()) if not turnover_values.empty else 0.0
    annualized_turnover = average_turnover * annualization

    gross_annualized_return = annualized_return
    gross_sharpe_ratio = sharpe
    if gross_returns is None:
        gross_cumulative_return = cumulative_return
    else:
        gross = _finite_series(gross_returns, "gross_return")
        if len(gross) != len(returns):
            raise ValueError("gross and net returns must contain the same finite periods")
        if (gross <= -1.0).any():
            raise ValueError("gross period returns cannot be less than or equal to -100%")
        gross_equity = (1.0 + gross).cumprod()
        gross_cumulative_return = float(gross_equity.iloc[-1] - 1.0)
        gross_annualized_return = float(gross_equity.iloc[-1] ** (annualization / len(gross)) - 1.0)
        gross_excess = gross - risk_free_rate / annualization
        gross_standard_deviation = (
            float(gross_excess.std(ddof=1)) if len(gross_excess) > 1 else float("nan")
        )
        gross_sharpe_ratio = (
            float(gross_excess.mean()) / gross_standard_deviation * math.sqrt(annualization)
            if math.isfinite(gross_standard_deviation) and gross_standard_deviation > _EPSILON
            else float("nan")
        )

    total_cost = 0.0
    if costs is not None:
        cost_values = _finite_series(costs, "cost")
        if (cost_values < 0).any():
            raise ValueError("costs cannot be negative")
        total_cost = float(cost_values.sum())
    average_gross, max_gross = _exposure_summary(gross_exposure, name="gross exposure")
    average_net, max_abs_net = _exposure_summary(
        net_exposure,
        name="net exposure",
        absolute_max=True,
    )
    trade_count, average_holding = _execution_statistics(execution_weights)

    return PortfolioMetrics(
        cumulative_return=cumulative_return,
        annualized_return=annualized_return,
        annualized_volatility=annualized_volatility,
        sharpe_ratio=sharpe,
        sortino_ratio=sortino,
        calmar_ratio=calmar,
        max_drawdown=max_drawdown,
        average_turnover=average_turnover,
        annualized_turnover=annualized_turnover,
        hit_rate=hit_rate,
        number_of_rebalance_periods=len(returns),
        cost_adjusted_return=cumulative_return,
        gross_cumulative_return=gross_cumulative_return,
        gross_annualized_return=gross_annualized_return,
        gross_sharpe_ratio=gross_sharpe_ratio,
        total_cost=total_cost,
        cost_drag=gross_cumulative_return - cumulative_return,
        trade_count=trade_count,
        average_holding_period=average_holding,
        average_gross_exposure=average_gross,
        average_net_exposure=average_net,
        max_gross_exposure=max_gross,
        max_abs_net_exposure=max_abs_net,
    )
