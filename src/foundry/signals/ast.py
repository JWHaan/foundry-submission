"""Typed abstract syntax tree for the constrained signal language."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, StrictInt, field_validator, model_validator

FieldName = Literal["open", "high", "low", "close", "volume"]
OperatorName = Literal[
    "add",
    "sub",
    "mul",
    "div",
    "neg",
    "ts_return",
    "ts_delta",
    "ts_mean",
    "ts_std",
    "ts_min",
    "ts_max",
    "ts_rank",
    "rank",
    "zscore",
    "demean",
    "abs",
    "sign",
    "clip",
    "log1p_abs_signed",
]

ARITHMETIC_BINARY = frozenset({"add", "sub", "mul", "div"})
UNARY_OPERATORS = frozenset({"neg", "rank", "zscore", "demean", "abs", "sign", "log1p_abs_signed"})
TIME_SERIES_OPERATORS = frozenset(
    {"ts_return", "ts_delta", "ts_mean", "ts_std", "ts_min", "ts_max", "ts_rank"}
)
COMMUTATIVE_OPERATORS = frozenset({"add", "mul"})


class SignalNode(BaseModel):
    """One immutable node in the safe signal AST.

    JSON forms are deliberately small:

    * ``{"field": "close"}``
    * ``{"const": 2.0}``
    * ``{"op": "add", "args": [<node>, <node>]}``
    * ``{"op": "ts_mean", "args": [<node>], "window": 20}``

    The build specification's time-series shorthand, for example
    ``{"op": "ts_mean", "field": "close", "window": 20}``, is accepted and
    normalized to the fourth form before validation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: OperatorName | None = None
    args: tuple[SignalNode, ...] = ()
    field: FieldName | None = None
    const: float | None = None
    window: StrictInt | None = None
    lower: float | None = None
    upper: float | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_time_series_field_shorthand(cls, value: Any) -> Any:
        if not isinstance(value, Mapping):
            return value
        data = dict(value)
        if data.get("op") in TIME_SERIES_OPERATORS and "field" in data and "args" not in data:
            field = data.pop("field")
            data["args"] = [{"field": field}]
        return data

    @field_validator("const", "lower", "upper", mode="before")
    @classmethod
    def validate_finite_number(cls, value: Any) -> Any:
        if value is None:
            return value
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("numeric parameters must be JSON numbers")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("numeric parameters must be finite")
        return number

    @model_validator(mode="after")
    def validate_node_shape(self) -> SignalNode:
        if self.op is None:
            if (self.field is None) == (self.const is None):
                raise ValueError("a leaf must contain exactly one of 'field' or 'const'")
            if self.args or any(
                parameter is not None for parameter in (self.window, self.lower, self.upper)
            ):
                raise ValueError("leaf nodes cannot contain arguments or operator parameters")
            return self

        if self.field is not None or self.const is not None:
            raise ValueError("operator nodes cannot also be field or constant leaves")

        expected_arity = 2 if self.op in ARITHMETIC_BINARY else 1
        if len(self.args) != expected_arity:
            raise ValueError(f"operator '{self.op}' requires exactly {expected_arity} argument(s)")

        if self.op in TIME_SERIES_OPERATORS:
            if self.window is None:
                raise ValueError(f"operator '{self.op}' requires an integer window")
        elif self.window is not None:
            raise ValueError(f"operator '{self.op}' does not accept a window")

        if self.op == "clip":
            if self.lower is None or self.upper is None:
                raise ValueError("operator 'clip' requires finite lower and upper bounds")
            if self.lower > self.upper:
                raise ValueError("clip lower bound cannot exceed upper bound")
        elif self.lower is not None or self.upper is not None:
            raise ValueError(f"operator '{self.op}' does not accept clip bounds")

        return self

    @property
    def is_leaf(self) -> bool:
        return self.op is None


def walk_nodes(root: SignalNode) -> Iterator[SignalNode]:
    """Yield nodes in deterministic pre-order."""

    yield root
    for child in root.args:
        yield from walk_nodes(child)


def signal_depth(root: SignalNode) -> int:
    """Return tree depth, counting a leaf as depth one."""

    if not root.args:
        return 1
    return 1 + max(signal_depth(child) for child in root.args)


def signal_parameter_count(root: SignalNode) -> int:
    """Count tunable numeric leaves and operator parameters."""

    count = 0
    for node in walk_nodes(root):
        count += int(node.const is not None)
        count += int(node.window is not None)
        count += int(node.lower is not None)
        count += int(node.upper is not None)
    return count
