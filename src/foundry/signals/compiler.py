"""Compile validated ASTs into closures over trusted numerical operators."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from .ast import SignalNode, walk_nodes
from .canonicalize import canonical_signal_json
from .hash import signal_hash
from .operators import cross_sectional, timeseries
from .operators.arithmetic import safe_divide
from .operators.transforms import signed_log1p
from .validator import SignalLimits, SignalValidator

Evaluator = Callable[[pd.DataFrame, str], pd.Series]


def _prepare_frame(
    frame: pd.DataFrame, required_fields: frozenset[str]
) -> tuple[pd.DataFrame, str]:
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("compiled signals require a pandas DataFrame")
    time_column = "timestamp" if "timestamp" in frame.columns else "date"
    required = {"symbol", time_column, *required_fields}
    missing = sorted(required.difference(frame.columns))
    if missing:
        raise ValueError(f"market frame is missing required columns: {', '.join(missing)}")

    working = frame.loc[:, list(dict.fromkeys([*frame.columns, "symbol", time_column]))].copy()
    working[time_column] = pd.to_datetime(working[time_column])
    if working[["symbol", time_column]].duplicated().any():
        raise ValueError("market frame contains duplicate (symbol, session) rows")
    for column in required_fields:
        working[column] = pd.to_numeric(working[column], errors="raise").astype(float)

    working["__original_position"] = np.arange(len(working), dtype=int)
    working = working.sort_values(["symbol", time_column], kind="mergesort").reset_index(drop=True)
    return working, time_column


@dataclass(frozen=True, slots=True)
class CompiledSignal:
    """A validated callable; it contains no generated source code."""

    node: SignalNode
    canonical: str
    digest: str
    required_fields: frozenset[str]
    _evaluator: Evaluator = field(repr=False, compare=False)

    def __call__(self, frame: pd.DataFrame) -> pd.Series:
        working, time_column = _prepare_frame(frame, self.required_fields)
        sorted_result = self._evaluator(working, time_column).astype(float)
        restored = np.full(len(working), np.nan, dtype=float)
        restored[working["__original_position"].to_numpy(dtype=int)] = sorted_result.to_numpy()
        return pd.Series(restored, index=frame.index, name="signal", dtype=float)


class SignalCompiler:
    """Translate a safe AST into closures that call only project-owned functions."""

    def __init__(self, limits: SignalLimits | None = None) -> None:
        self.validator = SignalValidator(limits)

    def compile(self, value: SignalNode | dict[str, Any]) -> CompiledSignal:
        node = self.validator.require_valid(value)
        evaluator = self._compile_node(node)
        required_fields = frozenset(
            child.field for child in walk_nodes(node) if child.field is not None
        )
        return CompiledSignal(
            node=node,
            canonical=canonical_signal_json(node, self.validator.limits),
            digest=signal_hash(node, self.validator.limits),
            required_fields=required_fields,
            _evaluator=evaluator,
        )

    def _compile_node(self, node: SignalNode) -> Evaluator:
        if node.field is not None:
            field_name = node.field
            return lambda frame, _time_column: frame[field_name].astype(float)
        if node.const is not None:
            constant = node.const
            return lambda frame, _time_column: pd.Series(constant, index=frame.index, dtype=float)

        assert node.op is not None
        children = tuple(self._compile_node(child) for child in node.args)
        op = node.op

        if op == "add":
            return lambda frame, time: children[0](frame, time) + children[1](frame, time)
        if op == "sub":
            return lambda frame, time: children[0](frame, time) - children[1](frame, time)
        if op == "mul":
            return lambda frame, time: children[0](frame, time) * children[1](frame, time)
        if op == "div":
            return lambda frame, time: safe_divide(
                children[0](frame, time), children[1](frame, time)
            )
        if op == "neg":
            return lambda frame, time: -children[0](frame, time)
        if op == "abs":
            return lambda frame, time: children[0](frame, time).abs()
        if op == "sign":
            return lambda frame, time: pd.Series(
                np.sign(children[0](frame, time)), index=frame.index, dtype=float
            )
        if op == "clip":
            assert node.lower is not None and node.upper is not None
            return lambda frame, time: children[0](frame, time).clip(node.lower, node.upper)
        if op == "log1p_abs_signed":
            return lambda frame, time: signed_log1p(children[0](frame, time))

        if op in {"rank", "zscore", "demean"}:
            function = getattr(cross_sectional, op)
            return lambda frame, time: function(children[0](frame, time), frame[time])

        if op in {
            "ts_return",
            "ts_delta",
            "ts_mean",
            "ts_std",
            "ts_min",
            "ts_max",
            "ts_rank",
        }:
            assert node.window is not None
            function = getattr(timeseries, op)
            return lambda frame, time: function(
                children[0](frame, time),
                frame["symbol"],
                node.window,
                frame[time],
            )

        raise AssertionError(f"validated operator is not implemented: {op}")
