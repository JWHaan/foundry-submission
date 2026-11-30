from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from legacy import legacy_template

from foundry.backtest import DailyCrossSectionalBacktester
from foundry.evaluation import calculate_portfolio_metrics

FIXTURES = Path(__file__).parent / "fixtures"


def test_fixed_input_produces_fixed_costed_backtest() -> None:
    market = pd.read_csv(FIXTURES / "backtest_market.csv", parse_dates=["date"])
    expected = pd.read_csv(
        FIXTURES / "backtest_expected.csv", parse_dates=["session"], index_col="session"
    )
    template = legacy_template(
        long_quantile=0.25,
        short_quantile=0.25,
        max_position_weight=0.50,
    )

    result = DailyCrossSectionalBacktester(template).run(market, {"field": "close"})

    # Foundry adds fee_cost / total_cost / order_count; with legacy (zero) fees
    # the original columns must still match the SignalFoundry golden values.
    pd.testing.assert_frame_equal(
        result.daily[expected.columns], expected, check_freq=False, atol=1e-12
    )
    assert (result.daily["fee_cost"] == 0.0).all()
    metrics = calculate_portfolio_metrics(
        result.net_returns,
        turnover=result.daily["turnover"],
        gross_returns=result.gross_returns,
        costs=result.daily["transaction_cost"],
    )
    # Generation-2 buy-and-hold drift accounting: drifted pre-trade weights
    # make restoration trades cost-visible even under daily rebalancing.
    assert np.isclose(metrics.cumulative_return, 0.015810163)


def test_repeat_run_is_bitwise_deterministic() -> None:
    market = pd.read_csv(FIXTURES / "backtest_market.csv", parse_dates=["date"])
    template = legacy_template(
        long_quantile=0.25,
        short_quantile=0.25,
        max_position_weight=0.50,
    )
    engine = DailyCrossSectionalBacktester(template)

    first = engine.run(market, {"field": "close"})
    second = engine.run(market.sample(frac=1.0, random_state=7), {"field": "close"})

    pd.testing.assert_frame_equal(first.daily, second.daily)
    pd.testing.assert_frame_equal(first.execution_weights, second.execution_weights)


def _golden_engine() -> tuple[pd.DataFrame, DailyCrossSectionalBacktester]:
    market = pd.read_csv(FIXTURES / "backtest_market.csv", parse_dates=["date"])
    template = legacy_template(
        long_quantile=0.25,
        short_quantile=0.25,
        max_position_weight=0.50,
    )
    return market, DailyCrossSectionalBacktester(template)


def test_split_from_a_prepared_context_matches_split_from_the_frame() -> None:
    """The context entry point must price exactly like the frame entry point.

    ``run_split_with_context`` exists so a family sweep can prepare one panel
    and reuse it across variants. Previously the same context was passed to
    ``run_split(..., context=...)`` alongside a frame, which let the two
    disagree silently: the frame argument was ignored whenever a context was
    supplied.
    """

    market, engine = _golden_engine()
    context = engine.prepare_context(market)

    from_frame = engine.run_split(market, {"field": "close"})
    from_context = engine.run_split_with_context(context, {"field": "close"})

    pd.testing.assert_frame_equal(from_frame.train.daily, from_context.train.daily)
    pd.testing.assert_frame_equal(from_frame.validation.daily, from_context.validation.daily)
    pd.testing.assert_frame_equal(
        from_frame.train.execution_weights, from_context.train.execution_weights
    )
    pd.testing.assert_frame_equal(
        from_frame.validation.execution_weights, from_context.validation.execution_weights
    )
    assert from_frame.split == from_context.split


def test_run_split_rejects_an_ambiguous_context_argument() -> None:
    """A frame and a prepared context must never be accepted together.

    Whoever calls the engine should have exactly one source of truth for the
    panel; accepting both is how a stale context silently replaces the frame.
    """

    market, engine = _golden_engine()

    with pytest.raises(TypeError):
        engine.run_split(  # type: ignore[call-arg]
            market, {"field": "close"}, context=engine.prepare_context(market)
        )
