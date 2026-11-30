"""Target book (S4 part 1): vetoes, gross scale, truncation and fail-closed boundaries."""

from __future__ import annotations

import dataclasses
import math
import random
from typing import Any

import pytest

from foundry.artifacts.contracts import PmDecision, VetoRuling
from foundry.artifacts.records import PlanApplied, SignalBook, SignalTarget
from foundry.artifacts.types import OverrideCode, PauseCode, Ruling
from foundry.core.enums import OrderSide
from foundry.ops.cycle import CycleStop
from foundry.portfolio import TargetBook, target_book


def _target(
    symbol: str,
    target_qty: float,
    *,
    rank: int = 1,
    side: OrderSide = OrderSide.BUY,
    current_qty: float = 0.0,
    reference_price: float = 100.0,
    signal_value: float = 0.5,
) -> SignalTarget:
    return SignalTarget(
        symbol=symbol,
        side=side,
        rank=rank,
        signal_value=signal_value,
        target_qty=target_qty,
        current_qty=current_qty,
        reference_price=reference_price,
    )


def _book(*targets: SignalTarget, rebalance_due: bool = True) -> SignalBook:
    return SignalBook(
        targets=targets, scope=tuple(t.symbol for t in targets), rebalance_due=rebalance_due
    )


def _pm(
    *,
    gross_scale: float = 1.0,
    vetoes: tuple[str, ...] = (),
    overrides: tuple[str, ...] = (),
    pause: bool = False,
) -> PmDecision:
    rulings = tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in vetoes) + tuple(
        VetoRuling(symbol=s, ruling=Ruling.OVERRIDE, override_code=OverrideCode.BOOK_BALANCE)
        for s in overrides
    )
    return PmDecision(
        veto_rulings=rulings,
        gross_scale=gross_scale,
        pause=pause,
        pause_code=PauseCode.OPERATIONAL if pause else None,
    )


def _targets_by_symbol(result: TargetBook) -> dict[str, float]:
    return {t.symbol: t.target_qty for t in result.targets}


def _force(target: SignalTarget, **fields: Any) -> SignalTarget:
    """Set fields past SignalTarget.__post_init__, which only rejects some bad values."""

    for name, value in fields.items():
        object.__setattr__(target, name, value)
    return target


def _tamper(pm: PmDecision, **updates: Any) -> PmDecision:
    """Bypass contract validation the way a model_copy would."""

    return pm.model_copy(update=updates)


# --- vetoes ---------------------------------------------------------------------------------


def test_accepted_veto_sets_held_or_new_name_to_zero() -> None:
    book = _book(_target("AAA", 10.0), _target("BBB", -4.0, side=OrderSide.SELL))
    result = target_book(book, _pm(vetoes=("AAA", "BBB")))

    assert _targets_by_symbol(result) == {"AAA": 0.0, "BBB": 0.0}
    assert result.applied.accepted_vetoes == ("AAA", "BBB")


def test_override_ruling_is_not_a_veto() -> None:
    book = _book(_target("AAA", 10.0))
    result = target_book(book, _pm(overrides=("AAA",)))

    assert _targets_by_symbol(result) == {"AAA": 10.0}
    assert result.applied.accepted_vetoes == ()


def test_vetoes_are_not_reallocated_to_other_names() -> None:
    book = _book(_target("AAA", 10.0), _target("BBB", 10.0), _target("CCC", 10.0))
    result = target_book(book, _pm(vetoes=("AAA",)))

    assert _targets_by_symbol(result) == {"AAA": 0.0, "BBB": 10.0, "CCC": 10.0}
    total_before = sum(t.target_qty for t in book.targets)
    total_after = sum(t.target_qty for t in result.targets)
    assert total_after <= total_before


def test_foreign_veto_is_ignored_and_never_invented() -> None:
    book = _book(_target("AAA", 10.0))
    result = target_book(book, _pm(vetoes=("ZZZ",)))

    assert _targets_by_symbol(result) == {"AAA": 10.0}
    assert "ZZZ" not in {t.symbol for t in result.targets}
    assert result.applied.accepted_vetoes == ()


def test_accepted_vetoes_are_sorted_and_limited_to_book_symbols() -> None:
    book = _book(_target("CCC", 1.0), _target("AAA", 1.0))
    result = target_book(book, _pm(vetoes=("CCC", "ZZZ", "AAA")))

    assert result.applied.accepted_vetoes == ("AAA", "CCC")


# --- gross scale and truncation -------------------------------------------------------------


def test_scale_one_keeps_integral_quantities() -> None:
    book = _book(_target("AAA", 12.0), _target("BBB", -7.0, side=OrderSide.SELL))
    result = target_book(book, _pm(gross_scale=1.0))

    assert _targets_by_symbol(result) == {"AAA": 12.0, "BBB": -7.0}


def test_scale_zero_gives_all_zero_targets() -> None:
    book = _book(_target("AAA", 12.0), _target("BBB", -7.0, side=OrderSide.SELL))
    result = target_book(book, _pm(gross_scale=0.0))

    assert _targets_by_symbol(result) == {"AAA": 0.0, "BBB": 0.0}


def test_scale_half_truncates_longs_toward_zero() -> None:
    book = _book(_target("AAA", 3.0), _target("BBB", 7.9), _target("CCC", 1.0))
    result = target_book(book, _pm(gross_scale=0.5))

    # 1.5 -> 1, 3.95 -> 3, 0.5 -> 0 (floor and round would differ on the first two)
    assert _targets_by_symbol(result) == {"AAA": 1.0, "BBB": 3.0, "CCC": 0.0}


def test_scale_half_truncates_shorts_toward_zero() -> None:
    book = _book(
        _target("AAA", -3.0, side=OrderSide.SELL),
        _target("BBB", -7.9, side=OrderSide.SELL),
        _target("CCC", -1.0, side=OrderSide.SELL),
    )
    result = target_book(book, _pm(gross_scale=0.5))

    # -1.5 -> -1 (not -2), -3.95 -> -3 (not -4), -0.5 -> 0 (not -1)
    assert _targets_by_symbol(result) == {"AAA": -1.0, "BBB": -3.0, "CCC": 0.0}


def test_fractional_targets_truncate_toward_zero_for_both_signs() -> None:
    book = _book(_target("AAA", 2.6), _target("BBB", -2.6, side=OrderSide.SELL))
    result = target_book(book, _pm(gross_scale=1.0))

    assert _targets_by_symbol(result) == {"AAA": 2.0, "BBB": -2.0}


def test_scaled_values_match_int_of_product_exactly() -> None:
    quantities = [0.0, 1.0, 3.0, 7.9, 99.999, -0.4, -1.0, -3.0, -7.9, -99.999]
    book = _book(
        *(
            _target(f"S{i:03d}", q, side=OrderSide.SELL if q < 0 else OrderSide.BUY)
            for i, q in enumerate(quantities)
        )
    )
    for scale in (1.0, 0.5, 0.0):
        result = target_book(book, _pm(gross_scale=scale))
        expected = {f"S{i:03d}": float(int(q * scale)) for i, q in enumerate(quantities)}
        assert _targets_by_symbol(result) == expected


def test_scaled_book_never_exceeds_frozen_gross() -> None:
    book = _book(_target("AAA", 10.0), _target("BBB", -6.0, side=OrderSide.SELL))
    result = target_book(book, _pm(gross_scale=0.5, vetoes=("AAA",)))

    before = sum(abs(t.target_qty) for t in book.targets)
    after = sum(abs(t.target_qty) for t in result.targets)
    assert after <= before * 0.5 + 1e-9


# --- output shape ----------------------------------------------------------------------------


def test_output_keeps_original_fields_except_target_qty() -> None:
    original = _target(
        "AAA",
        10.0,
        rank=3,
        side=OrderSide.SELL,
        current_qty=-4.0,
        reference_price=55.5,
        signal_value=-1.25,
    )
    result = target_book(_book(original), _pm(gross_scale=0.5))
    (scaled,) = result.targets

    assert dataclasses.replace(original, target_qty=5.0) == scaled
    assert scaled.target_qty == 5.0
    assert isinstance(scaled, SignalTarget)


def test_output_is_sorted_by_symbol_and_is_a_frozen_result() -> None:
    result = target_book(
        _book(_target("CCC", 1.0), _target("AAA", 1.0), _target("BBB", 1.0)), _pm()
    )

    assert [t.symbol for t in result.targets] == ["AAA", "BBB", "CCC"]
    assert isinstance(result.targets, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.applied = PlanApplied(  # type: ignore[misc]
            gross_scale=1.0, pause=False, accepted_vetoes=(), net_rebalance_scale=1.0
        )


def test_permutation_of_inputs_gives_identical_output() -> None:
    rng = random.Random(7)
    targets = [_target(f"S{i:02d}", float(rng.randint(-20, 20)) + 0.37) for i in range(12)]
    vetoes = ("S03", "S07", "ZZZ")
    reference = target_book(_book(*targets), _pm(gross_scale=0.5, vetoes=vetoes))

    for _ in range(25):
        shuffled = targets[:]
        rng.shuffle(shuffled)
        shuffled_vetoes = tuple(rng.sample(vetoes, len(vetoes)))
        result = target_book(_book(*shuffled), _pm(gross_scale=0.5, vetoes=shuffled_vetoes))
        assert result == reference


def test_applied_records_scale_pause_and_net_rebalance() -> None:
    result = target_book(_book(_target("AAA", 4.0)), _pm(gross_scale=0.5))

    assert result.applied == PlanApplied(
        gross_scale=0.5, pause=False, accepted_vetoes=(), net_rebalance_scale=1.0
    )


def test_pause_is_recorded_and_scaling_still_applies() -> None:
    pm = _pm(gross_scale=0.0, pause=True)
    result = target_book(_book(_target("AAA", 4.0)), pm)

    assert result.applied.pause is True
    assert result.applied.gross_scale == 0.0
    assert _targets_by_symbol(result) == {"AAA": 0.0}


def test_pause_with_nonzero_scale_is_recorded_without_zeroing_targets() -> None:
    # The planner, not the engine, turns a paused book into an empty plan.
    result = target_book(_book(_target("AAA", 4.0)), _pm(gross_scale=1.0, pause=True))

    assert result.applied.pause is True
    assert _targets_by_symbol(result) == {"AAA": 4.0}


def test_empty_book_is_a_valid_scaling_output() -> None:
    result = target_book(_book(), _pm(gross_scale=0.5))

    assert result.targets == ()
    assert result.applied.gross_scale == 0.5
    assert result.applied.accepted_vetoes == ()


def test_empty_book_with_pause_is_valid() -> None:
    result = target_book(_book(), _pm(gross_scale=0.0, pause=True))

    assert result.targets == ()
    assert result.applied.pause is True


def test_input_book_and_pm_are_unchanged() -> None:
    book = _book(_target("BBB", 9.0), _target("AAA", -5.0, side=OrderSide.SELL))
    pm = _pm(gross_scale=0.5, vetoes=("BBB",))
    book_before = dataclasses.asdict(book)
    pm_before = pm.model_dump()

    target_book(book, pm)

    assert dataclasses.asdict(book) == book_before
    assert pm.model_dump() == pm_before
    assert [t.symbol for t in book.targets] == ["BBB", "AAA"]


# --- fail-closed boundary validation ---------------------------------------------------------


def _assert_data_quality(book: Any, pm: Any) -> None:
    with pytest.raises(CycleStop) as info:
        target_book(book, pm)
    assert info.value.reason == "data_quality"


def test_duplicate_target_symbols_are_refused() -> None:
    book = _book(_target("AAA", 1.0), _target("AAA", 2.0))
    _assert_data_quality(book, _pm())


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_nonfinite_target_qty_is_refused(bad: float) -> None:
    _assert_data_quality(_book(_target("AAA", bad)), _pm())


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_nonfinite_current_qty_is_refused(bad: float) -> None:
    _assert_data_quality(_book(_target("AAA", 1.0, current_qty=bad)), _pm())


@pytest.mark.parametrize("bad", [math.nan, math.inf, 0.0, -1.0])
def test_nonfinite_or_nonpositive_reference_price_is_refused(bad: float) -> None:
    # SignalTarget.__post_init__ rejects <= 0 but lets NaN through; the engine must reject both.
    target = _force(_target("AAA", 1.0), reference_price=bad)
    _assert_data_quality(_book(target), _pm())


@pytest.mark.parametrize("bad", [math.nan, math.inf])
def test_nonfinite_signal_value_is_refused(bad: float) -> None:
    _assert_data_quality(_book(_target("AAA", 1.0, signal_value=bad)), _pm())


def test_boolean_quantity_is_refused() -> None:
    _assert_data_quality(_book(_target("AAA", True)), _pm())  # type: ignore[arg-type]


def test_padded_or_blank_symbol_is_refused() -> None:
    _assert_data_quality(_book(_target(" AAA", 1.0)), _pm())
    _assert_data_quality(_book(_force(_target("AAA", 1.0), symbol="")), _pm())


def test_model_copy_bypass_of_gross_scale_is_refused() -> None:
    _assert_data_quality(_book(_target("AAA", 4.0)), _tamper(_pm(), gross_scale=0.7))


def test_model_copy_bypass_of_pause_without_code_is_refused() -> None:
    _assert_data_quality(_book(_target("AAA", 4.0)), _tamper(_pm(), pause=True, pause_code=None))


def test_model_copy_bypass_of_ruling_is_refused() -> None:
    bad_ruling = VetoRuling.model_construct(
        symbol="AAA", ruling=Ruling.OVERRIDE, override_code=None
    )
    bad = _tamper(_pm(), veto_rulings=(bad_ruling,))
    _assert_data_quality(_book(_target("AAA", 4.0)), bad)


def test_model_copy_bypass_of_duplicate_veto_is_refused() -> None:
    dup = (
        VetoRuling(symbol="AAA", ruling=Ruling.ACCEPT),
        VetoRuling(symbol="AAA", ruling=Ruling.ACCEPT),
    )
    _assert_data_quality(_book(_target("AAA", 4.0)), _tamper(_pm(), veto_rulings=dup))


def test_non_pm_object_is_refused() -> None:
    _assert_data_quality(_book(_target("AAA", 4.0)), {"gross_scale": 1.0})


def test_non_book_object_is_refused() -> None:
    _assert_data_quality({"targets": ()}, _pm())


def test_rebalance_flag_must_be_a_bool() -> None:
    book = dataclasses.replace(_book(_target("AAA", 4.0)), rebalance_due=1)  # type: ignore[arg-type]
    _assert_data_quality(book, _pm())
