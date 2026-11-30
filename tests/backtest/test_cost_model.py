from __future__ import annotations

import math

import pandas as pd
from legacy import legacy_cost


def test_initial_portfolio_costs_one_full_traded_notional() -> None:
    model = legacy_cost(transaction_cost_bps=5)
    target = pd.Series({"A": 0.5, "B": -0.5})

    cost = model.evaluate(target)

    assert cost.traded_fraction == 1.0
    assert cost.turnover == 0.5
    assert math.isclose(cost.transaction_cost, 0.0005)


def test_full_long_short_flip_costs_two_traded_notional() -> None:
    model = legacy_cost(transaction_cost_bps=5)
    previous = pd.Series({"A": 0.5, "B": -0.5})
    current = pd.Series({"A": -0.5, "B": 0.5})

    cost = model.evaluate(current, previous)

    assert cost.traded_fraction == 2.0
    assert cost.turnover == 1.0
    assert math.isclose(cost.transaction_cost, 0.001)


def test_cost_model_records_commission_spread_and_slippage_separately() -> None:
    model = legacy_cost(
        transaction_cost_bps=5,
        commission_bps=1,
        spread_bps=2,
        slippage_bps=3,
    )
    target = pd.Series({"A": 0.5, "B": -0.5})

    cost = model.evaluate(target)

    assert math.isclose(cost.commission_cost, 0.0001)
    assert math.isclose(cost.spread_cost, 0.0002)
    assert math.isclose(cost.slippage_cost, 0.0003)
    assert math.isclose(cost.transaction_cost, 0.0006)
