"""Canonical signal serialization used for duplicate detection and freezing."""

from __future__ import annotations

import json
import math
from typing import Any

from .ast import COMMUTATIVE_OPERATORS, SignalNode
from .validator import SignalLimits, SignalValidator


def _normalize_number(value: float) -> int | float:
    if not math.isfinite(value):
        raise ValueError("canonical numbers must be finite")
    if value == 0:
        return 0
    if value.is_integer() and abs(value) <= 2**53:
        return int(value)
    return float(format(value, ".15g"))


def _canonical_node(node: SignalNode) -> dict[str, Any]:
    if node.field is not None:
        return {"field": node.field}
    if node.const is not None:
        return {"const": _normalize_number(node.const)}

    assert node.op is not None
    args = [_canonical_node(child) for child in node.args]
    if node.op in COMMUTATIVE_OPERATORS:
        args.sort(key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")))

    result: dict[str, Any] = {"args": args, "op": node.op}
    if node.window is not None:
        result["window"] = node.window
    if node.lower is not None:
        result["lower"] = _normalize_number(node.lower)
    if node.upper is not None:
        result["upper"] = _normalize_number(node.upper)
    return result


def canonicalize_signal(
    value: SignalNode | dict[str, Any], limits: SignalLimits | None = None
) -> dict[str, Any]:
    node = SignalValidator(limits).require_valid(value)
    return _canonical_node(node)


def canonical_signal_json(
    value: SignalNode | dict[str, Any], limits: SignalLimits | None = None
) -> str:
    return json.dumps(
        canonicalize_signal(value, limits),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
