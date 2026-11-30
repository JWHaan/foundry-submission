"""Immutable-by-convention backtest result boundary."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd


@dataclass(frozen=True, slots=True)
class BacktestResult:
    daily: pd.DataFrame
    signals: pd.Series
    target_weights: pd.DataFrame
    execution_weights: pd.DataFrame
    metadata: dict[str, Any]

    @property
    def net_returns(self) -> pd.Series:
        return self.daily["net_return"].copy()

    @property
    def gross_returns(self) -> pd.Series:
        return self.daily["gross_return"].copy()

    @property
    def equity_curve(self) -> pd.Series:
        return (1.0 + self.net_returns).cumprod().rename("equity")

    def for_sessions(self, sessions: tuple[pd.Timestamp, ...]) -> BacktestResult:
        session_index = pd.Index(sessions)
        return BacktestResult(
            daily=self.daily.loc[self.daily.index.intersection(session_index)].copy(),
            signals=self.signals.copy(),
            target_weights=self.target_weights.loc[
                self.target_weights.index.intersection(session_index)
            ].copy(),
            execution_weights=self.execution_weights.loc[
                self.execution_weights.index.intersection(session_index)
            ].copy(),
            metadata={**self.metadata, "partition_sessions": tuple(sessions)},
        )
