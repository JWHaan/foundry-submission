"""Deterministic daily cross-sectional backtesting."""

from .costs import CostBreakdown, CostModel
from .engine import DailyCrossSectionalBacktester, SplitBacktestResult
from .result import BacktestResult
from .template import InsufficientUniverseError, StrategyTemplate
from .timeline import BacktestTimeline, TimelinePoint
from .validation_split import ChronologicalSplit, chronological_split

BacktestEngine = DailyCrossSectionalBacktester

__all__ = [
    "BacktestEngine",
    "BacktestResult",
    "BacktestTimeline",
    "ChronologicalSplit",
    "CostBreakdown",
    "CostModel",
    "DailyCrossSectionalBacktester",
    "InsufficientUniverseError",
    "SplitBacktestResult",
    "StrategyTemplate",
    "TimelinePoint",
    "chronological_split",
]
