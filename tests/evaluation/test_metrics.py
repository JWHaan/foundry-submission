from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from foundry.evaluation import (
    aligned_forward_open_to_close_returns,
    calculate_portfolio_metrics,
    calculate_rank_ic,
    evaluate_cost_sensitivity,
    evaluate_subperiod_consistency,
    evaluate_train_validation_decay,
)


def test_portfolio_metrics_match_hand_calculated_fixture() -> None:
    returns = pd.Series([0.10, -0.05, 0.02])
    turnover = pd.Series([0.50, 0.25, 0.25])
    metrics = calculate_portfolio_metrics(returns, turnover=turnover, annualization=3)

    expected_cumulative = 1.10 * 0.95 * 1.02 - 1.0
    expected_standard_deviation = returns.std(ddof=1)
    expected_sharpe = returns.mean() / expected_standard_deviation * math.sqrt(3)
    downside = np.minimum(returns.to_numpy(), 0.0)
    expected_sortino = returns.mean() * 3 / (np.sqrt(np.mean(downside**2)) * np.sqrt(3))

    assert math.isclose(metrics.cumulative_return, expected_cumulative)
    assert math.isclose(metrics.annualized_return, expected_cumulative)
    assert math.isclose(metrics.annualized_volatility, expected_standard_deviation * math.sqrt(3))
    assert math.isclose(metrics.sharpe_ratio, expected_sharpe)
    assert math.isclose(metrics.sortino_ratio, expected_sortino)
    assert math.isclose(metrics.max_drawdown, 0.05)
    assert math.isclose(metrics.calmar_ratio, expected_cumulative / 0.05)
    assert math.isclose(metrics.hit_rate, 2 / 3)
    assert math.isclose(metrics.average_turnover, 1 / 3)
    assert math.isclose(metrics.annualized_turnover, 1.0)
    assert metrics.trade_count is None
    assert metrics.average_gross_exposure is None


def test_portfolio_metrics_make_turnover_units_and_gross_edge_explicit() -> None:
    metrics = calculate_portfolio_metrics(
        pd.Series([0.01, -0.01, 0.02]),
        gross_returns=pd.Series([0.02, -0.005, 0.03]),
        turnover=pd.Series([0.25, 0.50, 0.25]),
        annualization=3,
    )

    assert metrics.annualized_turnover_multiple == pytest.approx(1.0)
    assert metrics.annualized_turnover_percent == pytest.approx(100.0)
    assert metrics.gross_cumulative_return > metrics.cumulative_return
    assert metrics.gross_sharpe_ratio > metrics.sharpe_ratio
    payload = metrics.to_dict()
    assert payload["annualized_turnover_multiple"] == pytest.approx(1.0)
    assert payload["annualized_turnover_percent"] == pytest.approx(100.0)
    assert payload["turnover_definition"]


def test_portfolio_metrics_track_trades_holding_periods_and_exposure() -> None:
    weights = pd.DataFrame(
        [
            {"A": 0.5, "B": -0.5},
            {"A": 0.5, "B": -0.5},
            {"A": 0.0, "B": 0.0},
        ]
    )
    metrics = calculate_portfolio_metrics(
        pd.Series([0.01, -0.005, 0.0]),
        execution_weights=weights,
        gross_exposure=pd.Series([1.0, 1.0, 0.0]),
        net_exposure=pd.Series([0.0, 0.0, 0.0]),
        annualization=3,
    )

    assert metrics.trade_count == 4
    assert metrics.average_holding_period == 2.0
    assert metrics.average_gross_exposure == pytest.approx(2 / 3)
    assert metrics.max_gross_exposure == 1.0
    assert metrics.average_net_exposure == 0.0
    assert metrics.max_abs_net_exposure == 0.0


def test_rank_ic_matches_two_hand_ranked_cross_sections() -> None:
    signals = pd.Series([1, 2, 3, 1, 2, 3], dtype=float)
    forward = pd.Series([10, 20, 30, 30, 20, 10], dtype=float)
    sessions = pd.Series(pd.to_datetime(["2024-01-01"] * 3 + ["2024-01-02"] * 3))

    metrics = calculate_rank_ic(signals, forward, sessions, annualization=2)

    assert math.isclose(metrics.mean_rank_ic, 0.0, abs_tol=1e-12)
    assert math.isclose(metrics.ic_standard_deviation, math.sqrt(2.0))
    assert math.isclose(metrics.icir, 0.0, abs_tol=1e-12)
    assert math.isclose(metrics.positive_ic_ratio, 0.5)
    assert math.isclose(metrics.p_value, 1.0)
    assert metrics.coverage == 1.0
    assert metrics.valid_periods == 2


def test_constant_cross_sections_report_insufficient_ic_not_fake_zero() -> None:
    metrics = calculate_rank_ic(
        pd.Series([1.0, 1.0]),
        pd.Series([0.1, 0.2]),
        pd.Series(pd.to_datetime(["2024-01-01", "2024-01-01"])),
    )

    assert math.isnan(metrics.mean_rank_ic)
    assert metrics.valid_periods == 0


def test_forward_returns_do_not_bridge_symbol_session_gap() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(
                [
                    "2024-01-01",
                    "2024-01-03",
                    "2024-01-01",
                    "2024-01-02",
                    "2024-01-03",
                ]
            ),
            "symbol": ["A", "A", "B", "B", "B"],
            "open": [10.0, 10.0, 20.0, 20.0, 20.0],
            "close": [10.0, 15.0, 20.0, 22.0, 24.0],
        }
    )

    forward = aligned_forward_open_to_close_returns(frame)

    assert np.isnan(forward.iloc[0])
    assert forward.iloc[2] == pytest.approx(0.1)


def test_multisession_forward_returns_require_continuous_symbol_presence() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(
                [
                    "2024-01-01",
                    "2024-01-03",
                    "2024-01-04",
                    "2024-01-01",
                    "2024-01-02",
                    "2024-01-03",
                    "2024-01-04",
                ]
            ),
            "symbol": ["A", "A", "A", "B", "B", "B", "B"],
            "open": [10.0] * 3 + [20.0] * 4,
            "close": [10.0, 15.0, 12.0, 20.0, 22.0, 24.0, 26.0],
        }
    )

    forward = aligned_forward_open_to_close_returns(frame, lag_sessions=2)

    assert np.isnan(forward.iloc[0])
    assert forward.iloc[3] == pytest.approx(0.2)


def test_train_validation_decay_is_bounded() -> None:
    decay = evaluate_train_validation_decay(2.0, 1.2)

    assert math.isclose(decay.validation_to_train_ratio, 0.6)
    assert decay.passed


def test_subperiod_and_full_cost_stress_grid_use_net_results() -> None:
    subperiods = evaluate_subperiod_consistency(
        pd.Series([0.01, 0.02, 0.01, 0.02, -0.01, 0.02]),
        subperiods=3,
        annualization=3,
    )
    costs = evaluate_cost_sensitivity(
        pd.Series([0.01, 0.01]),
        pd.Series([1.0, 1.0]),
        base_cost_bps=5,
    )

    assert subperiods.passed
    assert subperiods.positive_fraction >= 2 / 3
    assert costs.passed
    assert tuple(multiplier for multiplier, _ in costs.cumulative_returns) == (
        0.0,
        1.0,
        1.5,
        2.0,
        3.0,
    )
    assert costs.cumulative_returns[1][1] < costs.cumulative_returns[0][1]
