"""Mode, size and limit rules for planned orders (pure, settings-driven)."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from foundry.core.config import Settings
from foundry.core.enums import OrderSide
from foundry.domain.order import BrokerPosition, OrderIntent
from foundry.ops.cycle import CycleStop
from foundry.portfolio.rules import (
    DayMode,
    SliceRecord,
    apply_size_rules,
    day_mode,
    filter_mode,
    slice_reductions,
    validate_candidates,
    validate_limits,
)

RISK_YML = Path(__file__).resolve().parents[2] / "configs" / "risk.yml"
NOV_27 = date(2026, 11, 27)
ORDINARY = date(2026, 11, 19)
TS = datetime(2026, 11, 19, 21, 0, tzinfo=UTC)


def _settings(**overrides: float) -> Settings:
    base = Settings.load(RISK_YML)
    risk_keys = {"max_single_order_notional", "max_positions", "max_orders_per_day"}
    risk = {k: v for k, v in overrides.items() if k in risk_keys}
    execution = {k: v for k, v in overrides.items() if k == "min_order_notional"}
    return replace(
        base,
        risk=replace(base.risk, **risk),
        execution=replace(base.execution, **execution),
    )


def _intent(
    symbol: str,
    *,
    target: float,
    current: float,
    price: float = 100.0,
    side: OrderSide | None = None,
    delta: float | None = None,
) -> OrderIntent:
    delta_qty = target - current if delta is None else delta
    if side is None:
        side = OrderSide.BUY if delta_qty > 0 else OrderSide.SELL
    return OrderIntent(
        intent_id=f"intent_{symbol}_{target}_{current}",
        strategy_id="s1",
        symbol=symbol,
        side=side,
        target_qty=target,
        current_qty=current,
        delta_qty=delta_qty,
        reference_price=price,
        decision_timestamp=TS,
        planned_execution_date=ORDINARY,
        reason="rebalance",
    )


def _pos(symbol: str, quantity: float, price: float = 100.0) -> BrokerPosition:
    return BrokerPosition(symbol=symbol, quantity=quantity, market_price=price)


def _raw(symbol: str, quantity: float, price: float | None) -> BrokerPosition:
    """A position that skipped BrokerPosition validation, as a corrupt broker feed could."""

    position = object.__new__(BrokerPosition)
    for name, value in (("symbol", symbol), ("quantity", quantity), ("market_price", price)):
        object.__setattr__(position, name, value)
    return position


def _assert_data_quality(exc: pytest.ExceptionInfo[CycleStop]) -> None:
    assert exc.value.reason == "data_quality"


# --- day mode -------------------------------------------------------------------


def test_day_mode_rebalance_and_hold_on_ordinary_days() -> None:
    assert (
        day_mode(rebalance_due=True, session=ORDINARY, forced_reduce_only_sessions=())
        is DayMode.REBALANCE
    )
    assert (
        day_mode(rebalance_due=False, session=ORDINARY, forced_reduce_only_sessions=())
        is DayMode.HOLD
    )


def test_configured_session_is_reduce_only_regardless_of_rebalance_flag() -> None:
    forced = ("2026-11-27",)
    assert day_mode(rebalance_due=True, session=NOV_27, forced_reduce_only_sessions=forced) is (
        DayMode.REDUCE_ONLY
    )
    assert day_mode(rebalance_due=False, session=NOV_27, forced_reduce_only_sessions=forced) is (
        DayMode.REDUCE_ONLY
    )


def test_empty_calendar_forces_no_session() -> None:
    assert day_mode(rebalance_due=True, session=NOV_27, forced_reduce_only_sessions=()) is (
        DayMode.REBALANCE
    )


def test_calendar_is_per_configured_date_and_neighbours_unaffected() -> None:
    forced = ("2026-11-27",)
    for session in (date(2026, 11, 26), date(2026, 11, 30), date(2025, 11, 27)):
        mode = day_mode(rebalance_due=True, session=session, forced_reduce_only_sessions=forced)
        assert mode is DayMode.REBALANCE


# --- mode filter ----------------------------------------------------------------


def _mode_cases() -> list[OrderIntent]:
    return [
        _intent("NEWLONG", target=10, current=0),  # open: dropped on hold
        _intent("ADD", target=20, current=10),  # add: dropped on hold
        _intent("TRIM", target=5, current=10),  # scale-down: kept
        _intent("EXIT", target=0, current=10),  # flatten: kept
        _intent("CROSS", target=-5, current=10),  # sign crossing: dropped
        _intent("NEWSHORT", target=-10, current=0),  # new short: dropped
        _intent("COVERPART", target=-5, current=-10),  # partial cover: kept
        _intent("COVERALL", target=0, current=-10),  # full cover: kept
        _intent("SHORTADD", target=-20, current=-10),  # short add: dropped
    ]


@pytest.mark.parametrize("mode", [DayMode.HOLD, DayMode.REDUCE_ONLY])
def test_hold_and_reduce_only_keep_only_toward_zero_moves(mode: DayMode) -> None:
    kept, dropped = filter_mode(_mode_cases(), mode)

    assert [i.symbol for i in kept] == ["TRIM", "EXIT", "COVERPART", "COVERALL"]
    assert all(i.is_reduce_only for i in kept)
    assert dropped == ("ADD", "CROSS", "NEWLONG", "NEWSHORT", "SHORTADD")


def test_crossing_zero_is_never_converted_into_an_open() -> None:
    kept, dropped = filter_mode([_intent("CROSS", target=-5, current=10)], DayMode.HOLD)
    assert kept == ()
    assert dropped == ("CROSS",)


def test_rebalance_keeps_full_diff_and_reports_nothing_dropped() -> None:
    cases = _mode_cases()
    kept, dropped = filter_mode(cases, DayMode.REBALANCE)
    assert kept == tuple(cases)
    assert dropped == ()


def test_filter_mode_output_is_independent_of_input_order() -> None:
    cases = _mode_cases()
    kept_a, dropped_a = filter_mode(cases, DayMode.HOLD)
    kept_b, dropped_b = filter_mode(list(reversed(cases)), DayMode.HOLD)
    assert dropped_a == dropped_b
    assert sorted(i.symbol for i in kept_a) == sorted(i.symbol for i in kept_b)


def test_filter_mode_rejects_non_mode_value() -> None:
    with pytest.raises(CycleStop) as exc:
        filter_mode([], "hold")  # type: ignore[arg-type]
    _assert_data_quality(exc)


# --- malformed candidates (raise, never silently drop) --------------------------


def _malformed() -> dict[str, OrderIntent]:
    return {
        "nan_target": _intent("A", target=math.nan, current=0, delta=math.nan),
        "inf_current": _intent("A", target=0, current=math.inf, delta=-math.inf),
        "nan_price": _intent("A", target=10, current=0, price=math.nan),
        "zero_price": _intent("A", target=10, current=0, price=0.0),
        "negative_price": _intent("A", target=10, current=0, price=-1.0),
        "inconsistent_delta": _intent("A", target=10, current=0, delta=9.0),
        "wrong_side_buy_for_sell": _intent("A", target=5, current=10, side=OrderSide.BUY),
        "wrong_side_sell_for_buy": _intent("A", target=10, current=0, side=OrderSide.SELL),
        "zero_delta": _intent("A", target=10, current=10),
    }


@pytest.mark.parametrize("name", sorted(_malformed()))
def test_malformed_candidate_raises_in_every_helper(name: str) -> None:
    bad = _malformed()[name]
    settings = _settings()
    with pytest.raises(CycleStop) as exc:
        validate_candidates([bad], settings)
    _assert_data_quality(exc)
    with pytest.raises(CycleStop) as exc:
        filter_mode([bad], DayMode.REBALANCE)
    _assert_data_quality(exc)
    with pytest.raises(CycleStop) as exc:
        filter_mode([bad], DayMode.HOLD)  # would be silently dropped if unchecked
    _assert_data_quality(exc)
    with pytest.raises(CycleStop) as exc:
        apply_size_rules([bad], settings)
    _assert_data_quality(exc)


def test_duplicate_symbol_raises() -> None:
    first = _intent("DUP", target=10, current=0)
    second = _intent("DUP", target=5, current=0)
    with pytest.raises(CycleStop) as exc:
        validate_candidates([first, second], _settings())
    _assert_data_quality(exc)


def test_non_intent_candidate_raises() -> None:
    with pytest.raises(CycleStop) as exc:
        validate_candidates([object()], _settings())  # type: ignore[list-item]
    _assert_data_quality(exc)


# --- size rules -----------------------------------------------------------------


def test_minimum_boundary_is_inclusive() -> None:
    at_min = _intent("EDGE", target=5, current=0, price=100.0)  # 500.00 exactly
    under = _intent("UNDER", target=4.9, current=0, price=100.0)  # 490.00
    kept, below = apply_size_rules([at_min, under], _settings())
    assert [i.symbol for i in kept] == ["EDGE"]
    assert below == ("UNDER",)


def test_tiny_exit_is_kept_while_tiny_non_exit_is_dropped_and_reported() -> None:
    tiny_exit = _intent("EXIT", target=0, current=1, price=100.0)  # $100
    tiny_trim = _intent("TRIM", target=9.9, current=10, price=100.0)  # $10
    tiny_open = _intent("OPEN", target=1, current=0, price=100.0)  # $100
    kept, below = apply_size_rules([tiny_exit, tiny_trim, tiny_open], _settings())
    assert [i.symbol for i in kept] == ["EXIT"]
    assert below == ("OPEN", "TRIM")


def test_maximum_boundary_is_inclusive() -> None:
    at_max = _intent("MAX", target=100, current=0, price=100.0)  # 10_000.00
    kept, below = apply_size_rules([at_max], _settings())
    assert [i.symbol for i in kept] == ["MAX"]
    assert below == ()


def test_size_rules_slice_oversized_exits_without_blocking_other_orders() -> None:
    ok = _intent("OK", target=10, current=0, price=100.0)
    big_exit = _intent("BIG", target=0, current=150, price=100.0)
    validate_candidates([ok, big_exit], _settings())
    kept, below = apply_size_rules([ok, big_exit], _settings())
    assert [intent.symbol for intent in kept] == ["OK", "BIG"]
    assert kept[1].target_qty == 50.0
    assert kept[1].notional == 10_000.0
    assert below == ()


def test_over_maximum_is_not_hidden_by_mode_filter() -> None:
    # A hold-day open over the maximum is filtered out by mode, but the
    # candidate-wide validation still refuses the whole plan.
    big_open = _intent("BIG", target=200, current=0, price=100.0)
    with pytest.raises(CycleStop) as exc:
        validate_candidates([big_open], _settings())
    _assert_data_quality(exc)


def test_size_thresholds_come_from_settings() -> None:
    settings = _settings(min_order_notional=200.0, max_single_order_notional=500.0)
    cheap = _intent("CHEAP", target=1.5, current=0, price=100.0)  # 150 < 200
    fair = _intent("FAIR", target=2, current=0, price=100.0)  # 200 == min
    kept, below = apply_size_rules([cheap, fair], settings)
    assert [i.symbol for i in kept] == ["FAIR"]
    assert below == ("CHEAP",)

    with pytest.raises(CycleStop) as exc:
        apply_size_rules([_intent("HIGH", target=6, current=0, price=100.0)], settings)  # 600
    _assert_data_quality(exc)


def test_size_rules_are_deterministic_and_sorted() -> None:
    items = [
        _intent("ZED", target=1, current=0, price=100.0),
        _intent("ABE", target=1, current=0, price=100.0),
        _intent("MID", target=1, current=0, price=100.0),
    ]
    _, below_a = apply_size_rules(items, _settings())
    _, below_b = apply_size_rules(list(reversed(items)), _settings())
    assert below_a == below_b == ("ABE", "MID", "ZED")


@pytest.mark.parametrize(
    "overrides",
    [
        {"min_order_notional": -1.0},
        {"max_single_order_notional": 0.0},
        {"max_positions": -1},
        {"max_orders_per_day": -1},
    ],
)
def test_invalid_settings_fail_closed(overrides: dict[str, float]) -> None:
    with pytest.raises(CycleStop) as exc:
        apply_size_rules([], _settings(**overrides))
    _assert_data_quality(exc)


# --- limits ---------------------------------------------------------------------


def test_orders_per_day_cap_is_inclusive() -> None:
    settings = _settings(max_orders_per_day=2)
    intents = [
        _intent("A", target=1, current=0),
        _intent("B", target=1, current=0),
    ]
    validate_limits(intents, [], settings)  # exactly at the cap

    with pytest.raises(CycleStop) as exc:
        validate_limits([*intents, _intent("C", target=1, current=0)], [], settings)
    _assert_data_quality(exc)


def test_positions_cap_counts_filtered_out_holdings() -> None:
    # B is held but has no kept intent (its order was filtered or dropped).
    # It must still count against max_positions.
    settings = _settings(max_positions=2)
    positions = [_pos("A", 10), _pos("B", 5)]
    new_c = _intent("C", target=5, current=0)
    with pytest.raises(CycleStop) as exc:
        validate_limits([new_c], positions, settings)  # A, B, C = 3
    _assert_data_quality(exc)


def test_positions_cap_at_limit_passes_and_flatten_frees_a_slot() -> None:
    settings = _settings(max_positions=2)
    positions = [_pos("A", 10), _pos("B", 5)]
    flatten_a = _intent("A", target=0, current=10)
    new_c = _intent("C", target=5, current=0)
    validate_limits([flatten_a, new_c], positions, settings)  # B, C = 2


def test_held_name_absent_from_intents_keeps_its_slot() -> None:
    settings = _settings(max_positions=1)
    with pytest.raises(CycleStop) as exc:
        validate_limits([], [_pos("A", 10), _pos("B", 5)], settings)
    _assert_data_quality(exc)


def test_intent_current_qty_must_match_broker() -> None:
    settings = _settings()
    positions = [_pos("A", 10)]
    with pytest.raises(CycleStop) as exc:
        validate_limits([_intent("A", target=5, current=10 + 1e-10)], positions, settings)
    _assert_data_quality(exc)
    with pytest.raises(CycleStop) as exc:
        validate_limits([_intent("A", target=5, current=8)], positions, settings)
    _assert_data_quality(exc)
    with pytest.raises(CycleStop) as exc:
        validate_limits([_intent("B", target=5, current=3)], positions, settings)
    _assert_data_quality(exc)


def test_duplicate_broker_symbol_raises() -> None:
    with pytest.raises(CycleStop) as exc:
        validate_limits([], [_pos("A", 10), _pos("A", 3)], _settings())
    _assert_data_quality(exc)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quantity", math.nan),
        ("quantity", math.inf),
        ("market_price", -1.0),
        ("market_price", 0.0),
        ("market_price", math.nan),
    ],
)
def test_nonfinite_or_negative_broker_numbers_raise(field: str, value: float) -> None:
    # BrokerPosition rejects these at construction; the planner must still
    # fail closed if a position object was mutated or built around validation.
    position = _pos("A", 1.0)
    object.__setattr__(position, field, value)
    with pytest.raises(CycleStop) as exc:
        validate_limits([], [position], _settings())
    _assert_data_quality(exc)


def test_duplicate_intent_symbol_in_limits_raises() -> None:
    settings = _settings()
    with pytest.raises(CycleStop) as exc:
        validate_limits(
            [_intent("A", target=1, current=0), _intent("A", target=2, current=0)],
            [],
            settings,
        )
    _assert_data_quality(exc)


def test_limits_pass_on_clean_inputs_and_are_repeatable() -> None:
    settings = _settings()
    positions = [_pos("A", 10), _pos("B", 5)]
    intents = [
        _intent("A", target=0, current=10),
        _intent("C", target=5, current=0),
    ]
    validate_limits(intents, positions, settings)
    validate_limits(list(reversed(intents)), list(reversed(positions)), settings)


def test_reduced_limits_come_from_settings_not_hard_coded() -> None:
    real = Settings.load(RISK_YML)
    assert real.risk.max_positions == 100
    assert real.risk.max_orders_per_day == 150
    assert real.risk.max_single_order_notional == 10_000.0
    assert real.execution.min_order_notional == 500.0


# --- oversized reductions -------------------------------------------------------


def test_oversized_long_and_short_exits_are_capped_to_the_maximum() -> None:
    settings = _settings()
    long_exit = _intent("LONG", target=0, current=150, price=100.0)
    short_exit = _intent("SHORT", target=0, current=-150, price=100.0)
    kept, records = slice_reductions([long_exit, short_exit], settings)
    by_symbol = {i.symbol: i for i in kept}
    assert by_symbol["LONG"].target_qty == 50.0 and by_symbol["LONG"].notional == 10_000.0
    assert by_symbol["SHORT"].target_qty == -50.0 and by_symbol["SHORT"].side is OrderSide.BUY
    assert records == (
        SliceRecord(symbol="LONG", requested_qty=150.0, emitted_qty=100.0, reference_price=100.0),
        SliceRecord(symbol="SHORT", requested_qty=150.0, emitted_qty=100.0, reference_price=100.0),
    )


def test_slice_leaves_within_cap_reductions_and_opens_untouched() -> None:
    small = _intent("SMALL", target=10, current=50, price=100.0)
    kept, records = slice_reductions([small], _settings())
    assert kept == (small,)
    assert records == ()


def test_unplaceable_reduction_is_recorded_with_zero_emitted() -> None:
    expensive = _intent("PRICEY", target=0, current=2, price=20_000.0)
    kept, records = slice_reductions([expensive], _settings())
    assert kept == ()
    assert records == (
        SliceRecord(symbol="PRICEY", requested_qty=2.0, emitted_qty=0.0, reference_price=20_000.0),
    )


def test_fractional_awkward_price_slice_is_maximal_and_never_crosses() -> None:
    frac = _intent("FRAC", target=0, current=500.5, price=33.33)
    (emitted,), _ = slice_reductions([frac], _settings())
    assert emitted.notional <= 10_000.0
    assert emitted.is_reduce_only
    assert (emitted.quantity + 1e-6) * 33.33 > 10_000.0 - 1e-6


# --- flat rows and marks --------------------------------------------------------


def test_flat_zero_marks_and_null_marks_pass_limits() -> None:
    positions = [_raw("ZERO", 0.0, 0.0), _raw("NULL", 0.0, None)]
    validate_limits([_intent("NEW", target=5, current=0)], positions, _settings())


@pytest.mark.parametrize(
    "positions",
    [
        [_raw("Z", 0.0, None), _raw("Z", 0.0, None)],
        [_raw("Z", 0.0, 0.0), _pos("Z", 5.0)],
        [_raw("Q", math.nan, None)],
        [_raw("Q", 3.0, None)],
        [_raw("Q", 3.0, 0.0)],
    ],
)
def test_duplicates_bad_quantities_and_held_bad_marks_still_raise(positions) -> None:
    with pytest.raises(CycleStop) as exc:
        validate_limits([], positions, _settings())
    _assert_data_quality(exc)
