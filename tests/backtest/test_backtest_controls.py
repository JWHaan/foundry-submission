from __future__ import annotations

import numpy as np
import pandas as pd
from legacy import legacy_template

from foundry.backtest import DailyCrossSectionalBacktester
from foundry.evaluation import calculate_portfolio_metrics


def _predictable_market(periods: int = 24) -> pd.DataFrame:
    """Build a deterministic positive-control panel with a known one-day edge."""

    bases = {"US.A": 400.0, "US.B": 300.0, "US.C": 200.0, "US.D": 100.0}
    forward_returns = {"US.A": 0.01, "US.B": 0.002, "US.C": -0.002, "US.D": -0.01}
    rows: list[dict[str, object]] = []
    for day, timestamp in enumerate(pd.bdate_range("2024-01-02", periods=periods)):
        for symbol, base in bases.items():
            realized = 0.0 if day == 0 else forward_returns[symbol]
            open_price = base
            close_price = open_price * (1.0 + realized)
            rows.append(
                {
                    "symbol": symbol,
                    "date": timestamp,
                    "open": open_price,
                    "high": max(open_price, close_price),
                    "low": min(open_price, close_price),
                    "close": close_price,
                    "volume": 1_000_000.0,
                }
            )
    return pd.DataFrame(rows)


def test_positive_control_survives_the_backtest_and_metric_pipeline() -> None:
    template = legacy_template(
        long_quantile=0.25,
        short_quantile=0.25,
        max_position_weight=0.50,
    )
    result = DailyCrossSectionalBacktester(template).run(
        _predictable_market(),
        {"field": "close"},
    )
    metrics = calculate_portfolio_metrics(
        result.net_returns,
        turnover=result.daily["turnover"],
        gross_returns=result.gross_returns,
        costs=result.daily["transaction_cost"],
    )

    assert metrics.gross_cumulative_return > 0.0
    assert metrics.cumulative_return > 0.0
    assert metrics.gross_sharpe_ratio > 0.0


def test_null_control_cannot_create_return_or_turnover() -> None:
    market = _predictable_market()
    market["open"] = 100.0
    market["high"] = 100.0
    market["low"] = 100.0
    market["close"] = 100.0

    def signal(frame: pd.DataFrame) -> pd.Series:
        return pd.Series(np.nan, index=frame.index, dtype=float)

    result = DailyCrossSectionalBacktester(
        legacy_template(
            long_quantile=0.25,
            short_quantile=0.25,
            max_position_weight=0.50,
        )
    ).run(market, signal)

    assert result.daily["gross_return"].eq(0.0).all()
    assert result.daily["net_return"].eq(0.0).all()
    assert result.daily["turnover"].eq(0.0).all()
