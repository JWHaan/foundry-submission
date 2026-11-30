"""SignalFoundry's original cost/template defaults, pinned for the ported tests.

Foundry's defaults are the competition values (fees, $100k, 600 bps borrow,
weekly, 0.25 quantiles). The ported SignalFoundry tests assert numbers derived
from the old bps-only defaults, so they build their models through these
helpers; Foundry-specific behaviour is tested in ``test_foundry_costs.py``.
"""

from __future__ import annotations

from typing import Any

from foundry.backtest import CostModel, StrategyTemplate

LEGACY_COST: dict[str, Any] = {
    "spread_bps": None,
    "slippage_bps": None,
    "borrow_bps_annual": 50.0,
    "gross_notional": 1_000_000.0,
    "per_order_fee": 0.0,
    "per_share_sell_fee": 0.0,
    "sell_fee_cap_per_order": 0.0,
    "min_order_notional": 0.0,
}
LEGACY_TEMPLATE: dict[str, Any] = {
    "rebalance": "daily",
    "long_quantile": 0.20,
    "short_quantile": 0.20,
    **LEGACY_COST,
}


def legacy_cost(**overrides: Any) -> CostModel:
    return CostModel(**{**LEGACY_COST, **overrides})


def legacy_template(**overrides: Any) -> StrategyTemplate:
    return StrategyTemplate(**{**LEGACY_TEMPLATE, **overrides})
