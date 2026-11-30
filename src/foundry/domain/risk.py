"""Typed deterministic risk inputs and decisions.

Ported from SignalFoundry ``domain/risk.py`` and extended with the
competition limits. The competition ceilings below are the organiser's rules;
a ``RiskLimits`` looser than any of them cannot be constructed.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from foundry.core.enums import RiskCheckCode, StrategyStatus
from foundry.core.ids import new_id

# Moomoo x Qoder challenge terms, section 3 (handbook export 2026-11-16).
COMPETITION_MAX_POSITIONS = 100
COMPETITION_MAX_SINGLE_NAME_WEIGHT = 0.40
COMPETITION_MIN_PRICE = 1.0
COMPETITION_MIN_MARKET_CAP = 500_000_000.0
COMPETITION_MAX_EXECUTED_ORDERS_PER_DAY = 200


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskLimits:
    max_position_weight: float = 0.05
    max_gross_exposure: float = 1.0
    max_net_exposure: float = 0.20
    max_single_order_notional: float = 10_000.0
    max_turnover_per_cycle: float = 0.50
    block_on_stale_data: bool = True
    block_on_reconciliation_error: bool = True
    max_positions: int = COMPETITION_MAX_POSITIONS
    min_price: float = COMPETITION_MIN_PRICE
    min_market_cap: float = COMPETITION_MIN_MARKET_CAP
    #: Own cap on submissions per ET session date; reduce-only exits may use
    #: the remaining room up to the competition's 200.
    max_orders_per_day: int = 150

    def __post_init__(self) -> None:
        positive = (
            self.max_position_weight,
            self.max_gross_exposure,
            self.max_single_order_notional,
            self.min_price,
            self.min_market_cap,
        )
        nonnegative = (self.max_net_exposure, self.max_turnover_per_cycle)
        values = (*positive, *nonnegative)
        if any(isinstance(value, bool) or not math.isfinite(value) for value in values):
            raise ValueError("risk limits must be finite numbers")
        if any(value <= 0 for value in positive) or any(value < 0 for value in nonnegative):
            raise ValueError("risk limits must be positive or non-negative as appropriate")
        counts = (self.max_positions, self.max_orders_per_day)
        if any(isinstance(value, bool) or not isinstance(value, int) for value in counts):
            raise ValueError("position and order-count limits must be whole numbers")
        if any(value < 1 for value in counts):
            raise ValueError("position and order-count limits must be at least 1")
        if (
            self.max_position_weight > COMPETITION_MAX_SINGLE_NAME_WEIGHT
            or self.max_positions > COMPETITION_MAX_POSITIONS
            or self.min_price < COMPETITION_MIN_PRICE
            or self.min_market_cap < COMPETITION_MIN_MARKET_CAP
            or self.max_orders_per_day > COMPETITION_MAX_EXECUTED_ORDERS_PER_DAY
        ):
            raise ValueError("risk limits cannot be looser than the competition rules")


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskContext:
    strategy_status: StrategyStatus
    is_paper_environment: bool
    data_is_fresh: bool
    market_session_valid: bool
    universe: frozenset[str]
    portfolio_value: float
    projected_position_notionals: Mapping[str, float]
    projected_gross_exposure: float
    projected_net_exposure: float
    cycle_turnover: float
    available_buying_power: float
    projected_buy_notional: float
    # Competition inputs. Required on purpose: a caller that cannot supply
    # them cannot build a context, so the checks cannot be skipped by omission.
    #: Number of non-zero positions the account would hold after this cycle.
    projected_position_count: int
    #: Orders already submitted in the current ET session date (from the ledger).
    orders_submitted_today: int
    #: Market capitalisation in USD per symbol. A missing symbol fails the check.
    market_caps: Mapping[str, float]
    #: Symbols confirmed as US-listed stocks or ETFs. A missing symbol fails.
    us_listed_symbols: frozenset[str]
    available_short_buying_power: float = 0.0
    projected_short_notional: float = 0.0
    pending_intent_ids: frozenset[str] = frozenset()
    reconciliation_ok: bool = True
    kill_switch_active: bool = False
    # True while the strategy is still building toward its frozen target book:
    # the per-cycle turnover cap governs rebalance churn, and a ramp toward
    # target (including the one-time deployment from cash) would otherwise
    # exceed the cap and deadlock at a partial build.
    deployment_phase: bool = False
    # True when this cycle may only shrink positions: a drawdown-stop flatten,
    # a flatten instructed by Han or the Risk Auditor, the PM scaling the book
    # to zero, or the final half-day session. In this mode reduce-only orders
    # pass the halt and turnover checks and every other order is blocked.
    # It never overrides stale data or a failed reconciliation.
    reduce_only_mode: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "projected_position_notionals",
            MappingProxyType(dict(self.projected_position_notionals)),
        )
        object.__setattr__(self, "market_caps", MappingProxyType(dict(self.market_caps)))


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskCheckResult:
    code: RiskCheckCode
    passed: bool
    message: str
    observed: Any = None
    limit: Any = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskDecision:
    intent_id: str
    allowed: bool
    checks: tuple[RiskCheckResult, ...]
    blocked_reason: str | None
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    decision_id: str = field(default_factory=lambda: new_id("risk"))
