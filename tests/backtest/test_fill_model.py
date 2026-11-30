"""FillModel v2: borrow accrual and participation impact (docs/logic/FILL_MODEL.md)."""

from __future__ import annotations

import pandas as pd
import pytest
from legacy import legacy_cost


def _weights(**by_symbol: float) -> pd.Series:
    return pd.Series(by_symbol, dtype=float)


def test_borrow_accrues_on_held_shorts_without_trading() -> None:
    model = legacy_cost()
    held = _weights(US_A=0.5, US_B=-0.5)
    cost = model.evaluate(held, held)

    assert cost.traded_fraction == 0.0
    assert cost.transaction_cost == 0.0
    assert cost.impact_cost == 0.0
    assert cost.borrow_cost == pytest.approx(0.5 * 50.0 / 10_000.0 / 252.0)
    assert cost.total_cost == cost.borrow_cost


def test_borrow_is_zero_without_shorts() -> None:
    cost = legacy_cost().evaluate(_weights(US_A=0.5), _weights(US_A=0.5))
    assert cost.borrow_cost == 0.0


def test_impact_scales_with_participation() -> None:
    model = legacy_cost()
    weights = _weights(US_A=0.5, US_B=-0.5)
    adv = _weights(US_A=100_000_000.0, US_B=100_000_000.0)

    shallow = model.evaluate(weights, _weights(US_A=0.0, US_B=0.0), adv_notional=adv)
    deep = model.evaluate(weights, _weights(US_A=0.0, US_B=0.0), adv_notional=adv / 10.0)

    # Same traded fraction, ten times the participation -> ten times impact.
    assert shallow.impact_cost > 0.0
    assert deep.impact_cost == pytest.approx(shallow.impact_cost * 10.0, rel=1e-9)


def test_no_volume_means_no_impact_not_a_crash() -> None:
    model = legacy_cost()
    cost = model.evaluate(_weights(US_A=0.5), _weights(US_A=0.0))
    assert cost.impact_cost == 0.0
    assert cost.transaction_cost > 0.0


def test_negative_adv_fails_closed() -> None:
    model = legacy_cost()
    with pytest.raises(ValueError):
        model.evaluate(
            _weights(US_A=0.5),
            _weights(US_A=0.0),
            adv_notional=_weights(US_A=float("nan")),
        )


def test_borrow_and_impact_are_outside_the_stress_grid_transaction_cost() -> None:
    model = legacy_cost()
    cost = model.evaluate(
        _weights(US_A=0.5, US_B=-0.5),
        _weights(US_A=0.0, US_B=0.0),
        adv_notional=_weights(US_A=10_000_000.0, US_B=10_000_000.0),
    )
    assert cost.transaction_cost == pytest.approx(1.0 * 5.0 / 10_000.0)
    assert cost.total_cost > cost.transaction_cost


def test_participation_rate_override_drives_impact() -> None:
    model = legacy_cost()
    weights = _weights(US_A=0.5)
    adv = _weights(US_A=10_000_000.0)
    base = model.evaluate(weights, _weights(US_A=0.0), adv_notional=adv)
    override = model.evaluate(
        weights,
        _weights(US_A=0.0),
        adv_notional=adv,
        participation_rate=_weights(US_A=0.01),
    )
    assert override.impact_cost != base.impact_cost
    assert override.impact_cost == pytest.approx(0.5 * 0.10 * 0.01)


def test_sqrt_temporary_impact_scales_with_sigma_and_size() -> None:
    model = legacy_cost(sqrt_impact_coefficient=0.5, impact_coefficient=0.0)
    weights = _weights(US_A=0.10)
    adv = _weights(US_A=10_000_000.0)
    low_vol = model.evaluate(
        weights, _weights(US_A=0.0), adv_notional=adv, sigma=_weights(US_A=0.01)
    )
    high_vol = model.evaluate(
        weights, _weights(US_A=0.0), adv_notional=adv, sigma=_weights(US_A=0.04)
    )
    assert low_vol.impact_cost > 0.0
    assert high_vol.impact_cost == pytest.approx(low_vol.impact_cost * 4.0, rel=1e-9)


def test_doubling_q_cannot_improve_net_return() -> None:
    model = legacy_cost(sqrt_impact_coefficient=0.5)
    adv = _weights(US_A=10_000_000.0, US_B=10_000_000.0)
    sigma = _weights(US_A=0.02, US_B=0.02)
    small = _weights(US_A=0.05, US_B=-0.05)
    large = _weights(US_A=0.10, US_B=-0.10)
    gross = 0.001
    small_cost = model.evaluate(small, _weights(US_A=0.0, US_B=0.0), adv_notional=adv, sigma=sigma)
    large_cost = model.evaluate(large, _weights(US_A=0.0, US_B=0.0), adv_notional=adv, sigma=sigma)
    small_net = gross * 0.5 - small_cost.total_cost
    large_net = gross * 1.0 - large_cost.total_cost
    assert large_cost.impact_cost > small_cost.impact_cost
    assert (large_net - 2.0 * small_net) <= 1e-12


def test_batch_evaluation_matches_per_session_evaluation() -> None:
    """evaluate_many must reproduce evaluate row-by-row (invariant I7)."""

    import numpy as np

    rng = np.random.default_rng(11)
    sessions = pd.bdate_range("2024-01-02", periods=40)
    symbols = ["US.A", "US.B", "US.C", "US.D"]
    weights = pd.DataFrame(
        rng.normal(0.0, 0.25, size=(len(sessions), len(symbols))),
        index=sessions,
        columns=symbols,
    )
    previous = weights.shift(1).fillna(0.0)
    adv = pd.DataFrame(rng.uniform(1e6, 5e8, size=weights.shape), index=sessions, columns=symbols)
    sigma = pd.DataFrame(
        rng.uniform(0.005, 0.05, size=weights.shape), index=sessions, columns=symbols
    )

    for model in (
        legacy_cost(),
        legacy_cost(sqrt_impact_coefficient=0.5),
        legacy_cost(impact_coefficient=0.0, sqrt_impact_coefficient=0.5),
        legacy_cost(commission_bps=1, spread_bps=2, slippage_bps=3),
    ):
        batch = model.evaluate_many(weights, previous, adv_notional=adv, sigma=sigma)
        for session in sessions:
            single = model.evaluate(
                weights.loc[session],
                previous.loc[session],
                adv_notional=adv.loc[session],
                sigma=sigma.loc[session],
            )
            for field in (
                "traded_fraction",
                "turnover",
                "commission_cost",
                "spread_cost",
                "slippage_cost",
                "transaction_cost",
                "borrow_cost",
                "impact_cost",
                "temp_impact_cost",
                "linear_impact_cost",
            ):
                assert batch.loc[session, field] == pytest.approx(
                    getattr(single, field), rel=1e-12, abs=1e-15
                )


_COST_FIELDS = (
    "traded_fraction",
    "turnover",
    "commission_cost",
    "spread_cost",
    "slippage_cost",
    "transaction_cost",
    "borrow_cost",
    "impact_cost",
    "temp_impact_cost",
    "linear_impact_cost",
)


def _assert_row_matches_breakdown(row: pd.Series, single: object) -> None:
    for field in _COST_FIELDS:
        assert row[field] == pytest.approx(getattr(single, field), rel=1e-12, abs=1e-15), field


def test_batch_evaluation_matches_scalar_when_a_symbol_leaves_the_book() -> None:
    """Differential guard: the batch path must trade a previous-only symbol.

    ``evaluate`` aligns the *union* of the two weight vectors, so a held symbol
    that disappears from today's targets is charged its exit trade. The batch
    path must reproduce that row-by-row, or a backtest priced in one pass would
    silently under-charge every exit.
    """

    model = legacy_cost()
    previous = pd.DataFrame([{"US.A": 0.50, "US.B": 0.50}])
    current = pd.DataFrame([{"US.A": 0.50, "US.C": 0.25}])

    single = model.evaluate(current.iloc[0], previous.iloc[0])
    batch = model.evaluate_many(current, previous)

    assert single.traded_fraction == pytest.approx(0.75)
    _assert_row_matches_breakdown(batch.loc[0], single)


def test_batch_evaluation_matches_scalar_when_symbols_disagree() -> None:
    """Entering, exiting, and disjoint books must price like the scalar path."""

    model = legacy_cost(commission_bps=1.0, spread_bps=2.0, slippage_bps=3.0)
    cases = [
        (pd.DataFrame([{"US.A": 0.25}]), pd.DataFrame([{"US.B": 0.25}])),
        (pd.DataFrame([{"US.A": 0.25, "US.B": -0.25}]), pd.DataFrame([{"US.A": 0.0}])),
        (
            pd.DataFrame([{"US.A": 0.0, "US.B": 0.0}]),
            pd.DataFrame([{"US.A": 0.4, "US.B": -0.4}]),
        ),
        (pd.DataFrame([{"US.A": 0.1}]), pd.DataFrame([{"US.A": 0.1}])),
    ]

    for current, previous in cases:
        single = model.evaluate(current.iloc[0], previous.iloc[0])
        batch = model.evaluate_many(current, previous)
        _assert_row_matches_breakdown(batch.loc[0], single)


def test_batch_evaluation_matches_scalar_with_impact_inputs_and_column_drift() -> None:
    """ADV, sigma, and planner participation must align over the union too."""

    model = legacy_cost(impact_coefficient=0.4, sqrt_impact_coefficient=0.5)
    current = pd.DataFrame([{"US.A": 0.30, "US.C": 0.20}])
    previous = pd.DataFrame([{"US.A": 0.10, "US.B": 0.10}])
    adv = pd.Series({"US.A": 2e8, "US.B": 2e8, "US.C": 2e8})
    sigma = pd.Series({"US.A": 0.02, "US.B": 0.02, "US.C": 0.02})
    participation = pd.Series({"US.A": 0.001, "US.B": 0.0005, "US.C": 0.002})

    # The batch path takes per-session frames; the scalar path takes series.
    for series_kwargs in (
        {"adv_notional": adv, "sigma": sigma},
        {"participation_rate": participation, "sigma": sigma},
    ):
        frame_kwargs = {key: value.to_frame().T for key, value in series_kwargs.items()}
        single = model.evaluate(current.iloc[0], previous.iloc[0], **series_kwargs)
        batch = model.evaluate_many(current, previous, **frame_kwargs)
        _assert_row_matches_breakdown(batch.loc[0], single)

    assert single.impact_cost > 0.0


def test_batch_evaluation_keeps_previous_only_symbols_across_sessions() -> None:
    """The union alignment holds independently for every session row."""

    model = legacy_cost()
    sessions = pd.bdate_range("2024-01-02", periods=3)
    current = pd.DataFrame(
        [[0.50, 0.00], [0.50, 0.25], [0.00, 0.25]], index=sessions, columns=["US.A", "US.B"]
    )
    previous = pd.DataFrame(
        [[0.25, 0.25], [0.50, 0.00], [0.50, 0.00]], index=sessions, columns=["US.A", "US.C"]
    )

    batch = model.evaluate_many(current, previous)

    for session in sessions:
        single = model.evaluate(current.loc[session], previous.loc[session])
        _assert_row_matches_breakdown(batch.loc[session], single)


def test_participation_helper_shared_by_backtest_and_paper() -> None:
    from foundry.backtest.costs import participation_for_notional

    order_notional = _weights(US_A=50_000.0)
    adv = _weights(US_A=10_000_000.0)
    participation = participation_for_notional(order_notional, adv)
    assert participation["US_A"] == pytest.approx(0.005)
