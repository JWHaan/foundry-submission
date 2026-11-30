"""Backtest metrics and the Foundry cost-stress check (ported from SignalFoundry).

Candidate selection (gates, tiers, PSR/DSR/PBO, attribution, walk-forward) was
removed: Foundry runs one frozen SignalFoundry signal and does not choose
between strategies. What remains serves the one-time cost check of the frozen
book under the Moomoo fee model.
"""

from .ic import ICMetrics, aligned_forward_open_to_close_returns, calculate_rank_ic
from .metrics import EvaluationSummary, evaluate_backtest
from .portfolio_metrics import PortfolioMetrics, calculate_portfolio_metrics
from .robustness import (
    CostSensitivityResult,
    SubperiodConsistencyResult,
    TrainValidationDecay,
    evaluate_cost_sensitivity,
    evaluate_subperiod_consistency,
    evaluate_total_cost_sensitivity,
    evaluate_train_validation_decay,
)

__all__ = [
    "CostSensitivityResult",
    "EvaluationSummary",
    "ICMetrics",
    "PortfolioMetrics",
    "SubperiodConsistencyResult",
    "TrainValidationDecay",
    "aligned_forward_open_to_close_returns",
    "calculate_portfolio_metrics",
    "calculate_rank_ic",
    "evaluate_backtest",
    "evaluate_cost_sensitivity",
    "evaluate_subperiod_consistency",
    "evaluate_total_cost_sensitivity",
    "evaluate_train_validation_decay",
]
