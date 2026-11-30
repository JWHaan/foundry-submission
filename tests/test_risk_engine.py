"""Risk engine: 17 ported checks, 5 competition checks, reduce-only rule."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime

import pytest

from foundry.core.enums import OrderSide, RiskCheckCode, StrategyStatus
from foundry.domain.order import OrderIntent
from foundry.domain.risk import RiskContext, RiskDecision, RiskLimits
from foundry.risk.engine import RiskEngine

NOW = datetime(2026, 11, 18, 14, 35, tzinfo=UTC)


def make_intent(
    *,
    symbol: str = "AAPL",
    current: float = 0.0,
    target: float = 20.0,
    price: float = 200.0,
    delta: float | None = None,
    side: OrderSide | None = None,
    intent_id: str = "intent_test",
) -> OrderIntent:
    resolved_delta = target - current if delta is None else delta
    resolved_side = side or (OrderSide.BUY if resolved_delta > 0 else OrderSide.SELL)
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="strategy_test",
        symbol=symbol,
        side=resolved_side,
        target_qty=target,
        current_qty=current,
        delta_qty=resolved_delta,
        reference_price=price,
        decision_timestamp=NOW,
        planned_execution_date=date(2026, 11, 18),
        reason="test",
    )


def make_context(**overrides: object) -> RiskContext:
    base: dict[str, object] = {
        "strategy_status": StrategyStatus.ACTIVE,
        "is_paper_environment": True,
        "data_is_fresh": True,
        "market_session_valid": True,
        "universe": frozenset({"AAPL", "MSFT"}),
        "portfolio_value": 100_000.0,
        "projected_position_notionals": {"AAPL": 4_000.0, "MSFT": -4_000.0},
        "projected_gross_exposure": 0.90,
        "projected_net_exposure": 0.05,
        "cycle_turnover": 0.20,
        "available_buying_power": 50_000.0,
        "projected_buy_notional": 4_000.0,
        "available_short_buying_power": 50_000.0,
        "projected_short_notional": 4_000.0,
        "projected_position_count": 24,
        "orders_submitted_today": 0,
        "market_caps": {"AAPL": 3.0e12, "MSFT": 3.0e12},
        "us_listed_symbols": frozenset({"AAPL", "MSFT"}),
    }
    base.update(overrides)
    return RiskContext(**base)  # type: ignore[arg-type]


def failed_codes(decision: RiskDecision) -> set[RiskCheckCode]:
    return {check.code for check in decision.checks if not check.passed}


def test_clean_order_passes_all_23_checks() -> None:
    decision = RiskEngine().evaluate(make_intent(), make_context())
    assert decision.allowed
    assert decision.blocked_reason is None
    assert len(decision.checks) == 23
    assert {check.code for check in decision.checks} == set(RiskCheckCode)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"strategy_status": StrategyStatus.FROZEN}, RiskCheckCode.STRATEGY_ACTIVE),
        ({"is_paper_environment": False}, RiskCheckCode.PAPER_ENVIRONMENT),
        ({"data_is_fresh": False}, RiskCheckCode.DATA_FRESH),
        ({"market_session_valid": False}, RiskCheckCode.MARKET_SESSION_VALID),
        ({"universe": frozenset({"MSFT"})}, RiskCheckCode.SYMBOL_IN_UNIVERSE),
        ({"projected_position_notionals": {"AAPL": 5_100.0}}, RiskCheckCode.POSITION_LIMIT),
        ({"projected_position_notionals": {}}, RiskCheckCode.POSITION_LIMIT),
        ({"projected_gross_exposure": 1.01}, RiskCheckCode.GROSS_EXPOSURE),
        ({"projected_gross_exposure": math.nan}, RiskCheckCode.GROSS_EXPOSURE),
        ({"projected_net_exposure": -0.21}, RiskCheckCode.NET_EXPOSURE),
        ({"projected_buy_notional": 60_000.0}, RiskCheckCode.BUYING_POWER),
        ({"cycle_turnover": 0.51}, RiskCheckCode.TURNOVER_LIMIT),
        ({"pending_intent_ids": frozenset({"intent_test"})}, RiskCheckCode.NO_DUPLICATE_INTENT),
        ({"kill_switch_active": True}, RiskCheckCode.KILL_SWITCH_CLEAR),
        ({"reconciliation_ok": False}, RiskCheckCode.RECONCILIATION_HEALTHY),
        ({"projected_position_count": 101}, RiskCheckCode.MAX_POSITIONS),
        ({"projected_position_count": -1}, RiskCheckCode.MAX_POSITIONS),
        ({"market_caps": {"AAPL": 4.99e8}}, RiskCheckCode.MIN_MARKET_CAP),
        ({"market_caps": {}}, RiskCheckCode.MIN_MARKET_CAP),
        ({"market_caps": {"AAPL": math.nan}}, RiskCheckCode.MIN_MARKET_CAP),
        ({"orders_submitted_today": 150}, RiskCheckCode.DAILY_ORDER_CAP),
        ({"orders_submitted_today": -1}, RiskCheckCode.DAILY_ORDER_CAP),
        ({"us_listed_symbols": frozenset({"MSFT"})}, RiskCheckCode.US_LISTED_ONLY),
    ],
)
def test_each_breach_blocks_with_its_own_code(
    overrides: dict[str, object], expected: RiskCheckCode
) -> None:
    decision = RiskEngine().evaluate(make_intent(), make_context(**overrides))
    assert not decision.allowed
    assert expected in failed_codes(decision)
    assert decision.blocked_reason is not None and str(expected) in decision.blocked_reason


def test_suspended_strategy_fails_both_status_checks() -> None:
    decision = RiskEngine().evaluate(
        make_intent(), make_context(strategy_status=StrategyStatus.SUSPENDED)
    )
    assert {
        RiskCheckCode.STRATEGY_ACTIVE,
        RiskCheckCode.STRATEGY_NOT_SUSPENDED,
    } <= failed_codes(decision)


def test_price_below_one_dollar_is_blocked() -> None:
    intent = make_intent(target=1_000.0, price=0.99)
    context = make_context(projected_position_notionals={"AAPL": 990.0})
    assert RiskCheckCode.MIN_PRICE in failed_codes(RiskEngine().evaluate(intent, context))


def test_single_order_over_ten_thousand_is_blocked() -> None:
    intent = make_intent(target=60.0, price=200.0)  # $12,000
    decision = RiskEngine().evaluate(intent, make_context())
    assert RiskCheckCode.SINGLE_ORDER_NOTIONAL in failed_codes(decision)


def test_delta_that_disagrees_with_target_minus_current_is_blocked() -> None:
    intent = make_intent(current=0.0, target=20.0, delta=25.0)
    decision = RiskEngine().evaluate(intent, make_context())
    assert RiskCheckCode.ORDER_QUANTITY_VALID in failed_codes(decision)


def test_side_inconsistent_with_delta_is_blocked() -> None:
    intent = make_intent(side=OrderSide.SELL)
    decision = RiskEngine().evaluate(intent, make_context())
    assert RiskCheckCode.ORDER_QUANTITY_VALID in failed_codes(decision)


def test_turnover_cap_is_exempt_during_initial_build() -> None:
    context = make_context(cycle_turnover=1.0, deployment_phase=True)
    assert RiskEngine().evaluate(make_intent(), context).allowed


# --- reduce-only geometry ---------------------------------------------------


@pytest.mark.parametrize(
    ("current", "target", "expected"),
    [
        (20.0, 5.0, True),  # trim a long
        (20.0, 0.0, True),  # close a long
        (-20.0, -5.0, True),  # cover part of a short
        (-20.0, 0.0, True),  # cover a short fully
        (0.0, 20.0, False),  # open
        (20.0, 25.0, False),  # grow
        (-20.0, -25.0, False),  # grow a short
        (20.0, -5.0, False),  # cross zero
        (-20.0, 5.0, False),  # cross zero from short
        (20.0, 20.0, False),  # no change
    ],
)
def test_reduce_only_geometry(current: float, target: float, expected: bool) -> None:
    delta = target - current if target != current else -1.0
    intent = make_intent(current=current, target=target, delta=delta)
    assert intent.is_reduce_only is expected


def test_inconsistent_delta_is_never_reduce_only() -> None:
    intent = make_intent(current=20.0, target=5.0, delta=-40.0)
    assert not intent.is_reduce_only


# --- reduce-only rule in the engine -----------------------------------------


def trim() -> OrderIntent:
    return make_intent(current=20.0, target=0.0)  # sell 20 @ 200 = $4,000


def flat_context(**overrides: object) -> RiskContext:
    values: dict[str, object] = {
        "projected_position_notionals": {"AAPL": 0.0},
        "projected_gross_exposure": 0.0,
        "projected_net_exposure": 0.0,
        "projected_buy_notional": 0.0,
        "projected_short_notional": 0.0,
        "projected_position_count": 0,
        "cycle_turnover": 1.0,
    }
    values.update(overrides)
    return make_context(**values)


def test_exit_is_blocked_when_suspended_without_reduce_only_mode() -> None:
    context = flat_context(strategy_status=StrategyStatus.SUSPENDED, cycle_turnover=0.1)
    decision = RiskEngine().evaluate(trim(), context)
    assert not decision.allowed
    assert RiskCheckCode.STRATEGY_NOT_SUSPENDED in failed_codes(decision)


def test_exit_passes_a_suspension_in_reduce_only_mode() -> None:
    context = flat_context(strategy_status=StrategyStatus.SUSPENDED, reduce_only_mode=True)
    decision = RiskEngine().evaluate(trim(), context)
    assert decision.allowed, decision.blocked_reason


def test_exit_passes_the_kill_switch_in_reduce_only_mode() -> None:
    context = flat_context(kill_switch_active=True, reduce_only_mode=True)
    decision = RiskEngine().evaluate(trim(), context)
    assert decision.allowed, decision.blocked_reason
    kill_check = next(c for c in decision.checks if c.code is RiskCheckCode.KILL_SWITCH_CLEAR)
    assert "reduce-only exemption" in kill_check.message


def test_reduce_only_mode_blocks_orders_that_add_risk() -> None:
    decision = RiskEngine().evaluate(make_intent(), make_context(reduce_only_mode=True))
    assert not decision.allowed
    assert RiskCheckCode.REDUCE_ONLY_MODE in failed_codes(decision)


def test_new_risk_is_still_blocked_under_kill_switch_in_reduce_only_mode() -> None:
    context = make_context(kill_switch_active=True, reduce_only_mode=True)
    decision = RiskEngine().evaluate(make_intent(), context)
    assert {
        RiskCheckCode.KILL_SWITCH_CLEAR,
        RiskCheckCode.REDUCE_ONLY_MODE,
    } <= failed_codes(decision)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"reconciliation_ok": False}, RiskCheckCode.RECONCILIATION_HEALTHY),
        ({"data_is_fresh": False}, RiskCheckCode.DATA_FRESH),
        ({"is_paper_environment": False}, RiskCheckCode.PAPER_ENVIRONMENT),
        ({"market_session_valid": False}, RiskCheckCode.MARKET_SESSION_VALID),
    ],
)
def test_reduce_only_never_overrides_integrity_checks(
    overrides: dict[str, object], expected: RiskCheckCode
) -> None:
    context = flat_context(
        strategy_status=StrategyStatus.SUSPENDED, reduce_only_mode=True, **overrides
    )
    decision = RiskEngine().evaluate(trim(), context)
    assert not decision.allowed
    assert expected in failed_codes(decision)


def test_reduce_only_does_not_revive_a_retired_strategy() -> None:
    context = flat_context(strategy_status=StrategyStatus.RETIRED, reduce_only_mode=True)
    decision = RiskEngine().evaluate(trim(), context)
    assert RiskCheckCode.STRATEGY_ACTIVE in failed_codes(decision)


def test_exit_is_not_trapped_by_eligibility_rules() -> None:
    # The held name fell under $1 and under the cap floor and lost its listing
    # confirmation; the account also holds too many names. Selling must still pass.
    intent = make_intent(current=5_000.0, target=0.0, price=0.80)
    context = flat_context(
        market_caps={},
        us_listed_symbols=frozenset(),
        projected_position_count=101,
        cycle_turnover=0.1,
    )
    decision = RiskEngine().evaluate(intent, context)
    assert decision.allowed, decision.blocked_reason


def test_exits_may_use_the_room_above_the_own_order_cap() -> None:
    engine = RiskEngine()
    at_own_cap = flat_context(orders_submitted_today=150, cycle_turnover=0.1)
    assert engine.evaluate(trim(), at_own_cap).allowed
    at_competition_cap = flat_context(orders_submitted_today=200, cycle_turnover=0.1)
    decision = engine.evaluate(trim(), at_competition_cap)
    assert RiskCheckCode.DAILY_ORDER_CAP in failed_codes(decision)


def test_turnover_cap_still_applies_to_exits_outside_reduce_only_mode() -> None:
    decision = RiskEngine().evaluate(trim(), flat_context(cycle_turnover=1.0))
    assert RiskCheckCode.TURNOVER_LIMIT in failed_codes(decision)


# --- reductions are never trapped by sizing or funding checks ----------------


def check(decision: RiskDecision, code: RiskCheckCode):
    return next(c for c in decision.checks if c.code is code)


def test_sliced_exit_is_not_trapped_by_the_position_limit() -> None:
    # 160 shares at $100 on $100k; the planner slices the exit to SELL 100,
    # leaving 60 shares = 6% of the book, above the 5% per-name limit.
    intent = make_intent(current=160.0, target=60.0, price=100.0)
    context = make_context(projected_position_notionals={"AAPL": 6_000.0})
    decision = RiskEngine().evaluate(intent, context)
    assert decision.allowed, decision.blocked_reason
    result = check(decision, RiskCheckCode.POSITION_LIMIT)
    assert result.passed and "reduce-only exemption" in result.message
    assert result.observed == pytest.approx(0.06)


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"projected_gross_exposure": 1.30}, RiskCheckCode.GROSS_EXPOSURE),
        ({"projected_gross_exposure": math.nan}, RiskCheckCode.GROSS_EXPOSURE),
        ({"projected_net_exposure": 0.40}, RiskCheckCode.NET_EXPOSURE),
        ({"projected_net_exposure": -0.40}, RiskCheckCode.NET_EXPOSURE),
        ({"projected_buy_notional": 60_000.0}, RiskCheckCode.BUYING_POWER),
        ({"available_buying_power": -1.0}, RiskCheckCode.BUYING_POWER),
        ({"projected_short_notional": 60_000.0}, RiskCheckCode.SHORT_BUYING_POWER),
        ({"available_short_buying_power": math.nan}, RiskCheckCode.SHORT_BUYING_POWER),
    ],
)
@pytest.mark.parametrize(("current", "target"), [(20.0, 0.0), (20.0, 5.0), (-20.0, 0.0)])
def test_reductions_are_not_trapped_by_book_level_or_funding_breaches(
    overrides: dict[str, object], code: RiskCheckCode, current: float, target: float
) -> None:
    intent = make_intent(current=current, target=target)
    decision = RiskEngine().evaluate(intent, make_context(**overrides))
    assert decision.allowed, decision.blocked_reason
    result = check(decision, code)
    assert result.passed and "reduce-only exemption" in result.message


def test_exemptions_are_only_flagged_when_they_change_the_outcome() -> None:
    decision = RiskEngine().evaluate(trim(), flat_context(cycle_turnover=0.1))
    assert decision.allowed
    assert len(decision.checks) == 23
    assert not any("reduce-only exemption" in c.message for c in decision.checks)


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"projected_position_notionals": {"AAPL": 5_100.0}}, RiskCheckCode.POSITION_LIMIT),
        ({"projected_gross_exposure": 1.01}, RiskCheckCode.GROSS_EXPOSURE),
        ({"projected_net_exposure": 0.21}, RiskCheckCode.NET_EXPOSURE),
    ],
)
@pytest.mark.parametrize(
    ("current", "target"),
    [(0.0, 20.0), (10.0, 20.0), (0.0, -20.0), (-10.0, -20.0), (10.0, -10.0), (-10.0, 10.0)],
)
def test_sizing_limits_still_bind_orders_that_open_grow_or_flip(
    overrides: dict[str, object], expected: RiskCheckCode, current: float, target: float
) -> None:
    decision = RiskEngine().evaluate(
        make_intent(current=current, target=target), make_context(**overrides)
    )
    assert not decision.allowed
    assert failed_codes(decision) == {expected}
    assert "reduce-only exemption" not in check(decision, expected).message


@pytest.mark.parametrize(("current", "target"), [(0.0, 20.0), (10.0, 20.0), (-10.0, 10.0)])
@pytest.mark.parametrize(
    "overrides",
    [
        {"projected_buy_notional": 60_000.0},
        {"projected_buy_notional": math.nan},
        {"projected_buy_notional": -1.0},
        {"available_buying_power": math.inf},
        {"available_buying_power": -1.0},
    ],
)
def test_buying_power_binds_buys_that_add_risk(
    overrides: dict[str, object], current: float, target: float
) -> None:
    decision = RiskEngine().evaluate(
        make_intent(current=current, target=target), make_context(**overrides)
    )
    assert failed_codes(decision) == {RiskCheckCode.BUYING_POWER}


@pytest.mark.parametrize(("current", "target"), [(0.0, -20.0), (-10.0, -20.0), (10.0, -10.0)])
@pytest.mark.parametrize(
    "overrides",
    [
        {"projected_short_notional": 60_000.0},
        {"projected_short_notional": math.nan},
        {"projected_short_notional": -1.0},
        {"available_short_buying_power": math.inf},
        {"available_short_buying_power": -1.0},
    ],
)
def test_short_buying_power_binds_sells_that_add_risk(
    overrides: dict[str, object], current: float, target: float
) -> None:
    decision = RiskEngine().evaluate(
        make_intent(current=current, target=target), make_context(**overrides)
    )
    assert failed_codes(decision) == {RiskCheckCode.SHORT_BUYING_POWER}


def test_funding_checks_ignore_the_opposite_side() -> None:
    engine = RiskEngine()
    buy = engine.evaluate(make_intent(), make_context(projected_short_notional=60_000.0))
    assert buy.allowed, buy.blocked_reason
    short = engine.evaluate(
        make_intent(current=0.0, target=-20.0), make_context(projected_buy_notional=60_000.0)
    )
    assert short.allowed, short.blocked_reason
    for decision, code in (
        (buy, RiskCheckCode.SHORT_BUYING_POWER),
        (short, RiskCheckCode.BUYING_POWER),
    ):
        assert "reduce-only exemption" not in check(decision, code).message


def test_single_order_notional_still_binds_a_reduction() -> None:
    intent = make_intent(current=60.0, target=0.0)  # $12,000
    decision = RiskEngine().evaluate(intent, flat_context(cycle_turnover=0.1))
    assert failed_codes(decision) == {RiskCheckCode.SINGLE_ORDER_NOTIONAL}


# --- limits -----------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_position_weight": 0.41},
        {"max_positions": 101},
        {"min_price": 0.99},
        {"min_market_cap": 4.0e8},
        {"max_orders_per_day": 201},
        {"max_positions": 0},
        {"max_gross_exposure": math.inf},
        {"max_single_order_notional": -1.0},
    ],
)
def test_limits_cannot_be_looser_than_the_competition(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        RiskLimits(**overrides)  # type: ignore[arg-type]


def test_context_requires_the_competition_inputs() -> None:
    with pytest.raises(TypeError):
        RiskContext(  # type: ignore[call-arg]
            strategy_status=StrategyStatus.ACTIVE,
            is_paper_environment=True,
            data_is_fresh=True,
            market_session_valid=True,
            universe=frozenset({"AAPL"}),
            portfolio_value=100_000.0,
            projected_position_notionals={"AAPL": 4_000.0},
            projected_gross_exposure=0.9,
            projected_net_exposure=0.0,
            cycle_turnover=0.1,
            available_buying_power=50_000.0,
            projected_buy_notional=4_000.0,
        )
