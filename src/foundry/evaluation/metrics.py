"""High-level deterministic evaluation entry point."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from foundry.backtest import BacktestResult

from .ic import ICMetrics, calculate_rank_ic
from .portfolio_metrics import PortfolioMetrics, calculate_portfolio_metrics


@dataclass(frozen=True, slots=True)
class EvaluationSummary:
    portfolio: PortfolioMetrics
    predictive: ICMetrics | None = None


def evaluate_backtest(
    result: BacktestResult,
    *,
    forward_returns: pd.Series | None = None,
    signal_sessions: pd.Series | None = None,
    annualization: int = 252,
) -> EvaluationSummary:
    portfolio = calculate_portfolio_metrics(
        result.daily["net_return"],
        turnover=result.daily["turnover"],
        gross_returns=result.daily["gross_return"],
        costs=result.daily["total_cost"],
        annualization=annualization,
    )
    predictive = None
    if forward_returns is not None or signal_sessions is not None:
        if forward_returns is None or signal_sessions is None:
            raise ValueError("forward returns and signal sessions must be supplied together")
        predictive = calculate_rank_ic(
            result.signals.reset_index(drop=True),
            forward_returns.reset_index(drop=True),
            signal_sessions.reset_index(drop=True),
            annualization=annualization,
        )
    return EvaluationSummary(portfolio=portfolio, predictive=predictive)
