"""Deterministic, explainable pre-trade risk evaluation.

Ported from SignalFoundry ``risk/engine.py`` (17 checks) and extended with:

- five competition checks: position count, minimum price, minimum market cap,
  daily order cap, US-listed only;
- the reduce-only rule (BUILD.md section 5). The borrowed engine blocked every
  order once a strategy was suspended or the kill switch was active, exits
  included. Here an order that only shrinks an existing position may pass a
  halt, but only when the caller has put the cycle in ``reduce_only_mode``.
  Such an order is also exempt from the sizing and funding limits (per-name
  weight, gross and net exposure, buying power), which exist to stop new risk.

Every check is always evaluated and reported; any failure blocks the order.
"""

from __future__ import annotations

import math

from foundry.core.enums import OrderSide, RiskCheckCode, StrategyStatus
from foundry.domain.order import OrderIntent
from foundry.domain.risk import (
    COMPETITION_MAX_EXECUTED_ORDERS_PER_DAY,
    RiskCheckResult,
    RiskContext,
    RiskDecision,
    RiskLimits,
)

_EXEMPT = " (reduce-only exemption applied)"


def _valid_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class RiskEngine:
    """Evaluate every hard limit and fail closed on malformed context."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        self.limits = limits or RiskLimits()

    @staticmethod
    def _result(
        code: RiskCheckCode,
        passed: bool,
        message: str,
        *,
        observed: object = None,
        limit: object = None,
    ) -> RiskCheckResult:
        return RiskCheckResult(
            code=code,
            passed=passed,
            message=message,
            observed=observed,
            limit=limit,
        )

    def evaluate(self, intent: OrderIntent, context: RiskContext) -> RiskDecision:
        expected_side = OrderSide.BUY if intent.delta_qty > 0 else OrderSide.SELL
        quantity_valid = (
            math.isfinite(intent.delta_qty)
            and abs(intent.delta_qty) > 0
            and math.isfinite(intent.reference_price)
            and intent.reference_price > 0
            and intent.side is expected_side
            and intent.delta_is_consistent
        )

        # Reduce-only is a property of the order alone. The halt exemption
        # additionally needs the caller to have declared reduce-only mode.
        reduce_only = intent.is_reduce_only
        halt_exempt = reduce_only and context.reduce_only_mode

        portfolio_value_valid = (
            math.isfinite(context.portfolio_value) and context.portfolio_value > 0
        )
        position_notional = context.projected_position_notionals.get(intent.symbol, math.nan)
        position_weight = (
            abs(position_notional) / context.portfolio_value
            if portfolio_value_valid and math.isfinite(position_notional)
            else math.inf
        )
        order_notional = (
            abs(intent.delta_qty) * intent.reference_price if quantity_valid else math.inf
        )
        # Sizing limits stop the book from opening or growing exposure. A
        # reduction only shrinks its own name, so they never trap an exit.
        position_within = position_weight <= self.limits.max_position_weight
        gross_within = math.isfinite(context.projected_gross_exposure) and (
            context.projected_gross_exposure <= self.limits.max_gross_exposure
        )
        net_within = math.isfinite(context.projected_net_exposure) and (
            abs(context.projected_net_exposure) <= self.limits.max_net_exposure
        )
        # The per-cycle turnover cap governs rebalance churn; the ramp toward
        # the frozen target book (initial deployment or catch-up) trades more
        # than the cap by construction and is exempt until the book is built.
        # A flatten trades the whole book and is exempt for the same reason.
        turnover_ok = (
            context.deployment_phase
            or halt_exempt
            or (
                math.isfinite(context.cycle_turnover)
                and context.cycle_turnover <= self.limits.max_turnover_per_cycle
            )
        )
        # Funding checks bind only the orders that consume the capacity: cash
        # for a BUY that adds risk, short capacity for a SELL that adds risk.
        buying_power_within = (
            math.isfinite(context.available_buying_power)
            and context.available_buying_power >= 0
            and math.isfinite(context.projected_buy_notional)
            and context.projected_buy_notional >= 0
            and context.projected_buy_notional <= context.available_buying_power
        )
        short_buying_power_within = (
            math.isfinite(context.available_short_buying_power)
            and context.available_short_buying_power >= 0
            and math.isfinite(context.projected_short_notional)
            and context.projected_short_notional >= 0
            and context.projected_short_notional <= context.available_short_buying_power
        )
        uses_buying_power = intent.delta_qty > 0 and not reduce_only
        uses_short_buying_power = intent.delta_qty < 0 and not reduce_only

        status = context.strategy_status
        strategy_active_ok = status in {StrategyStatus.ACTIVE, StrategyStatus.WATCH} or (
            halt_exempt and status is StrategyStatus.SUSPENDED
        )
        not_suspended_ok = status is not StrategyStatus.SUSPENDED or halt_exempt
        kill_switch_ok = (not context.kill_switch_active) or halt_exempt

        # Eligibility rules (count, price, market cap, listing) stop the book
        # from opening or growing exposure. They never trap an exit.
        position_count = context.projected_position_count
        positions_ok = reduce_only or (
            _valid_count(position_count) and position_count <= self.limits.max_positions
        )
        price_ok = reduce_only or (
            math.isfinite(intent.reference_price)
            and intent.reference_price >= self.limits.min_price
        )
        market_cap = context.market_caps.get(intent.symbol, math.nan)
        market_cap_value = (
            float(market_cap)
            if isinstance(market_cap, int | float) and not isinstance(market_cap, bool)
            else math.nan
        )
        market_cap_ok = reduce_only or (
            math.isfinite(market_cap_value) and market_cap_value >= self.limits.min_market_cap
        )
        us_listed_ok = reduce_only or intent.symbol in context.us_listed_symbols
        # Exits may use the room between the own cap and the competition's cap.
        order_cap = (
            COMPETITION_MAX_EXECUTED_ORDERS_PER_DAY
            if reduce_only
            else self.limits.max_orders_per_day
        )
        orders_today = context.orders_submitted_today
        order_cap_ok = _valid_count(orders_today) and orders_today < order_cap
        reduce_only_mode_ok = (not context.reduce_only_mode) or reduce_only

        checks = (
            self._result(
                RiskCheckCode.STRATEGY_ACTIVE,
                strategy_active_ok,
                "strategy must be ACTIVE or WATCH"
                + (_EXEMPT if halt_exempt and status is StrategyStatus.SUSPENDED else ""),
                observed=status,
                limit=(StrategyStatus.ACTIVE, StrategyStatus.WATCH),
            ),
            self._result(
                RiskCheckCode.PAPER_ENVIRONMENT,
                context.is_paper_environment,
                "execution adapter must be simulation-only",
                observed=context.is_paper_environment,
                limit=True,
            ),
            self._result(
                RiskCheckCode.DATA_FRESH,
                context.data_is_fresh,
                "paper input data must be fresh",
                observed=context.data_is_fresh,
                limit=True,
            ),
            self._result(
                RiskCheckCode.MARKET_SESSION_VALID,
                context.market_session_valid,
                "market/session state must be valid",
                observed=context.market_session_valid,
                limit=True,
            ),
            self._result(
                RiskCheckCode.ORDER_QUANTITY_VALID,
                quantity_valid,
                "quantity and reference price must be finite, side-consistent, "
                "and delta must equal target minus current",
                observed=intent.delta_qty,
            ),
            self._result(
                RiskCheckCode.SYMBOL_IN_UNIVERSE,
                intent.symbol in context.universe,
                "order symbol must belong to the frozen universe",
                observed=intent.symbol,
            ),
            self._result(
                RiskCheckCode.POSITION_LIMIT,
                reduce_only or position_within,
                "projected per-name weight exceeds limit"
                + (_EXEMPT if reduce_only and not position_within else ""),
                observed=position_weight,
                limit=self.limits.max_position_weight,
            ),
            self._result(
                RiskCheckCode.GROSS_EXPOSURE,
                reduce_only or gross_within,
                "projected gross exposure exceeds limit"
                + (_EXEMPT if reduce_only and not gross_within else ""),
                observed=context.projected_gross_exposure,
                limit=self.limits.max_gross_exposure,
            ),
            self._result(
                RiskCheckCode.NET_EXPOSURE,
                reduce_only or net_within,
                "projected net exposure exceeds limit"
                + (_EXEMPT if reduce_only and not net_within else ""),
                observed=context.projected_net_exposure,
                limit=self.limits.max_net_exposure,
            ),
            self._result(
                RiskCheckCode.SINGLE_ORDER_NOTIONAL,
                math.isfinite(order_notional)
                and order_notional <= self.limits.max_single_order_notional,
                "single-order notional exceeds limit",
                observed=order_notional,
                limit=self.limits.max_single_order_notional,
            ),
            self._result(
                RiskCheckCode.BUYING_POWER,
                buying_power_within or not uses_buying_power,
                "projected cycle purchases exceed simulated-account cash buying power"
                + (_EXEMPT if reduce_only and not buying_power_within else ""),
                observed=context.projected_buy_notional,
                limit=context.available_buying_power,
            ),
            self._result(
                RiskCheckCode.SHORT_BUYING_POWER,
                short_buying_power_within or not uses_short_buying_power,
                "projected cycle shorts exceed simulated-account short buying power"
                + (_EXEMPT if reduce_only and not short_buying_power_within else ""),
                observed=context.projected_short_notional,
                limit=context.available_short_buying_power,
            ),
            self._result(
                RiskCheckCode.TURNOVER_LIMIT,
                turnover_ok,
                "projected cycle turnover exceeds limit" + (_EXEMPT if halt_exempt else ""),
                observed=context.cycle_turnover,
                limit=self.limits.max_turnover_per_cycle,
            ),
            self._result(
                RiskCheckCode.NO_DUPLICATE_INTENT,
                intent.intent_id not in context.pending_intent_ids,
                "duplicate pending order intent",
                observed=intent.intent_id,
            ),
            self._result(
                RiskCheckCode.STRATEGY_NOT_SUSPENDED,
                not_suspended_ok,
                "suspended strategy cannot create orders"
                + (_EXEMPT if halt_exempt and status is StrategyStatus.SUSPENDED else ""),
                observed=status,
            ),
            self._result(
                RiskCheckCode.KILL_SWITCH_CLEAR,
                kill_switch_ok,
                "global kill switch blocks new orders"
                + (_EXEMPT if halt_exempt and context.kill_switch_active else ""),
                observed=context.kill_switch_active,
                limit=False,
            ),
            self._result(
                RiskCheckCode.RECONCILIATION_HEALTHY,
                context.reconciliation_ok,
                "broker reconciliation must be healthy",
                observed=context.reconciliation_ok,
                limit=True,
            ),
            self._result(
                RiskCheckCode.MAX_POSITIONS,
                positions_ok,
                "projected position count exceeds limit",
                observed=position_count,
                limit=self.limits.max_positions,
            ),
            self._result(
                RiskCheckCode.MIN_PRICE,
                price_ok,
                "stock price is below the minimum eligible price",
                observed=intent.reference_price,
                limit=self.limits.min_price,
            ),
            self._result(
                RiskCheckCode.MIN_MARKET_CAP,
                market_cap_ok,
                "market capitalisation is missing or below the minimum",
                observed=market_cap_value,
                limit=self.limits.min_market_cap,
            ),
            self._result(
                RiskCheckCode.DAILY_ORDER_CAP,
                order_cap_ok,
                "daily order cap reached for this ET session",
                observed=orders_today,
                limit=order_cap,
            ),
            self._result(
                RiskCheckCode.US_LISTED_ONLY,
                us_listed_ok,
                "symbol is not confirmed as a US-listed stock or ETF",
                observed=intent.symbol,
            ),
            self._result(
                RiskCheckCode.REDUCE_ONLY_MODE,
                reduce_only_mode_ok,
                "reduce-only mode blocks any order that opens, grows or flips a position",
                observed=reduce_only,
                limit=context.reduce_only_mode,
            ),
        )
        failed = tuple(check for check in checks if not check.passed)
        return RiskDecision(
            intent_id=intent.intent_id,
            allowed=not failed,
            checks=checks,
            blocked_reason="; ".join(f"{check.code}: {check.message}" for check in failed) or None,
        )
