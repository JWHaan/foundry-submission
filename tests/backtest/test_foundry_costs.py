"""Foundry's competition cost model: Moomoo fees, $100k NAV, 600 bps borrow."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from foundry.backtest import (
    CostModel,
    DailyCrossSectionalBacktester,
    InsufficientUniverseError,
    StrategyTemplate,
)
from foundry.evaluation import evaluate_total_cost_sensitivity


def _book(longs: int = 12, shorts: int = 12, leg: float = 0.5) -> pd.Series:
    names = [f"L{i}" for i in range(longs)] + [f"S{i}" for i in range(shorts)]
    weights = [leg / longs] * longs + [-leg / shorts] * shorts
    return pd.Series(weights, index=names, dtype=float)


def test_defaults_are_the_competition_values() -> None:
    model = CostModel()
    assert model.gross_notional == 100_000.0
    assert model.borrow_bps_annual == 600.0
    assert (model.per_order_fee, model.per_share_sell_fee) == (0.99, 0.000166)
    assert (model.sell_fee_cap_per_order, model.min_order_notional) == (8.30, 500.0)
    assert (model.resolved_spread_bps, model.resolved_slippage_bps) == (2.0, 3.0)
    assert model.commission_bps == 0.0
    template = StrategyTemplate()
    assert (template.rebalance, template.long_quantile, template.short_quantile) == (
        "weekly",
        0.25,
        0.25,
    )


def test_template_passes_every_cost_term_through() -> None:
    template = StrategyTemplate(borrow_bps_annual=123.0, per_order_fee=1.5, gross_notional=50_000)
    model = template.cost_model()
    assert model.borrow_bps_annual == 123.0
    assert model.per_order_fee == 1.5
    assert model.gross_notional == 50_000
    assert DailyCrossSectionalBacktester(template).cost_model == model


def test_initial_build_charges_one_order_per_name_and_per_share_on_sells() -> None:
    book = _book()
    prices = pd.Series(50.0, index=book.index)
    cost = CostModel().evaluate(book, prices=prices)
    assert cost.order_count == 24
    # 12 short sales of $4,166.67 at $50 = 83.33 shares each.
    sell_fee = 12 * (100_000 * 0.5 / 12 / 50.0) * 0.000166
    assert cost.fee_cost == pytest.approx((24 * 0.99 + sell_fee) / 100_000)
    assert cost.total_cost == pytest.approx(
        cost.transaction_cost + cost.borrow_cost + cost.impact_cost + cost.fee_cost
    )


def test_trades_below_the_minimum_order_are_not_counted_as_orders() -> None:
    previous = pd.Series({"A": 0.10, "B": 0.10})
    current = pd.Series({"A": 0.104, "B": 0.12})  # $400 and $2,000 buys
    cost = CostModel().evaluate(current, previous)
    assert cost.order_count == 1
    assert cost.fee_cost == pytest.approx(0.99 / 100_000)


def test_per_share_sell_fee_is_capped_per_order() -> None:
    current = pd.Series({"A": 0.0})
    previous = pd.Series({"A": 1.0})  # sell $100k of a $1 stock = 100,000 shares
    cost = CostModel().evaluate(current, previous, prices=pd.Series({"A": 1.0}))
    assert cost.fee_cost == pytest.approx((0.99 + 8.30) / 100_000)


def test_sell_without_a_price_fails_closed() -> None:
    with pytest.raises(ValueError, match="price"):
        CostModel().evaluate(pd.Series({"A": 0.0}), pd.Series({"A": 0.05}))
    with pytest.raises(ValueError, match="finite positive"):
        CostModel().evaluate(
            pd.Series({"A": 0.0}), pd.Series({"A": 0.05}), prices=pd.Series({"A": np.nan})
        )


def test_buys_need_no_price() -> None:
    cost = CostModel().evaluate(pd.Series({"A": 0.05}))
    assert cost.order_count == 1


def test_short_borrow_is_600_bps_a_year_on_the_short_book() -> None:
    book = _book()
    cost = CostModel().evaluate(book, book)
    assert cost.borrow_cost == pytest.approx(0.5 * 0.06 / 252)
    assert cost.fee_cost == 0.0 and cost.order_count == 0


def test_batch_fees_match_scalar_fees() -> None:
    model = CostModel()
    current = pd.DataFrame([[0.05, -0.05], [0.02, -0.08]], columns=["A", "B"])
    previous = pd.DataFrame([[0.0, 0.0], [0.05, -0.05]], columns=["A", "B"])
    prices = pd.DataFrame([[10.0, 20.0], [11.0, 19.0]], columns=["A", "B"])
    batch = model.evaluate_many(current, previous, prices=prices)
    for row in range(2):
        scalar = model.evaluate(current.iloc[row], previous.iloc[row], prices=prices.iloc[row])
        assert batch["fee_cost"].iloc[row] == pytest.approx(scalar.fee_cost)
        assert batch["order_count"].iloc[row] == scalar.order_count


@pytest.mark.parametrize("names, ok", [(50, True), (40, True), (39, False)])
def test_sizing_rule_floor_n_times_q_times_cap_covers_half_gross(names: int, ok: bool) -> None:
    template = StrategyTemplate()
    signals = np.arange(names, dtype=float)
    symbols = np.array([f"S{i:02d}" for i in range(names)], dtype=object)
    from foundry.backtest.template import equal_weight_targets_from_arrays

    if ok:
        weights = equal_weight_targets_from_arrays(signals, symbols, template)
        assert weights[weights > 0].sum() == pytest.approx(0.5)
        assert np.abs(weights).max() <= template.max_position_weight + 1e-12
    else:
        with pytest.raises(InsufficientUniverseError):
            equal_weight_targets_from_arrays(signals, symbols, template)


def _panel(sessions: int = 60, names: int = 50, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2025-01-02", periods=sessions)
    rows = []
    for index in range(names):
        closes = 40.0 * np.cumprod(1 + rng.normal(0, 0.01, sessions))
        for day, close in zip(days, closes, strict=True):
            rows.append(
                {"date": day, "symbol": f"S{index:02d}", "open": close * 0.999, "close": close}
            )
    return pd.DataFrame(rows)


def test_engine_subtracts_fees_from_net_return() -> None:
    result = DailyCrossSectionalBacktester().run(_panel(), {"field": "close"})
    daily = result.daily
    assert daily["order_count"].max() == 24  # initial build: 12 longs + 12 shorts
    assert (daily["fee_cost"] > 0).sum() >= 1
    expected = daily["gross_return"] - daily["total_cost"]
    pd.testing.assert_series_equal(daily["net_return"], expected, check_names=False)
    rebalances = daily.index[daily["order_count"] > 0]
    assert len(rebalances) <= len(daily) / 4  # weekly, not daily


def test_total_cost_stress_scales_the_whole_cost_stack() -> None:
    gross = pd.Series([0.001] * 100)
    cost = pd.Series([0.0004] * 100)
    stressed = evaluate_total_cost_sensitivity(gross, cost)
    outcomes = dict(stressed.cumulative_returns)
    assert outcomes[0.0] > outcomes[1.0] > outcomes[3.0]
    assert not stressed.passed  # 3x cost = -0.0002/day
    assert evaluate_total_cost_sensitivity(gross, cost * 0.5).passed
    with pytest.raises(ValueError):
        evaluate_total_cost_sensitivity(gross, -cost)
