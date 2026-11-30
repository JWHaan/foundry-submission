from __future__ import annotations

import builtins

import numpy as np
import pandas as pd

from foundry.signals import SignalCompiler


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-02", "2024-01-01", "2024-01-02", "2024-01-01"]),
            "symbol": ["A", "A", "B", "B"],
            "close": [4.0, 2.0, 3.0, 1.0],
            "volume": [20.0, 10.0, 40.0, 20.0],
        }
    )


def test_compiles_arithmetic_and_safe_division() -> None:
    signal = {
        "op": "div",
        "args": [
            {"op": "sub", "args": [{"field": "close"}, {"const": 1}]},
            {"const": 0},
        ],
    }
    result = SignalCompiler().compile(signal)(_frame())

    assert result.isna().all()


def test_time_series_operators_group_by_symbol_and_restore_input_order() -> None:
    compiled = SignalCompiler().compile({"op": "ts_return", "field": "close", "window": 2})
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(
                ["2024-01-03", "2024-01-01", "2024-01-02", "2024-01-03", "2024-01-01", "2024-01-02"]
            ),
            "symbol": ["A", "A", "A", "B", "B", "B"],
            "close": [4.0, 1.0, 2.0, 8.0, 2.0, 4.0],
        }
    )

    result = compiled(frame)

    assert result.iloc[0] == 3.0
    assert result.iloc[3] == 3.0
    assert result.drop(index=[0, 3]).isna().all()


def test_time_series_operators_reset_after_symbol_session_gap() -> None:
    compiled = SignalCompiler().compile({"op": "ts_mean", "field": "close", "window": 2})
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
            "close": [1.0, 3.0, 5.0, 10.0, 20.0, 30.0, 40.0],
        }
    )

    result = compiled(frame)

    assert np.isnan(result.iloc[1])
    assert result.iloc[2] == 4.0
    np.testing.assert_allclose(result.iloc[4:], [15.0, 25.0, 35.0])


def test_cross_sectional_rank_has_explicit_zero_to_one_semantics() -> None:
    frame = pd.DataFrame(
        {
            "date": pd.to_datetime(["2024-01-01"] * 3),
            "symbol": ["A", "B", "C"],
            "close": [10.0, 20.0, 20.0],
        }
    )
    result = SignalCompiler().compile({"op": "rank", "args": [{"field": "close"}]})(frame)

    np.testing.assert_allclose(result, [0.0, 0.75, 0.75])


def test_compiler_never_calls_eval_or_exec(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("dynamic execution was attempted")

    monkeypatch.setattr(builtins, "eval", forbidden)
    monkeypatch.setattr(builtins, "exec", forbidden)
    compiled = SignalCompiler().compile({"op": "add", "args": [{"field": "close"}, {"const": 1}]})

    np.testing.assert_allclose(compiled(_frame()), _frame()["close"] + 1)
