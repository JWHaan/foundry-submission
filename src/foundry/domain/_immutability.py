"""Helpers for deeply immutable, canonical JSON-compatible strategy specifications.

Ported unchanged from SignalFoundry ``domain/_immutability.py``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from types import MappingProxyType
from typing import Any


def deep_freeze(value: Any) -> Any:
    """Recursively freeze JSON-like content and reject unsafe numeric values."""

    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("strategy specification keys must be strings")
        return MappingProxyType({key: deep_freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(deep_freeze(item) for item in value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("strategy specifications cannot contain non-finite numbers")
    if value is None or isinstance(value, str | int | float | bool | date | datetime):
        return value
    raise TypeError(f"unsupported strategy specification value: {type(value).__name__}")


def jsonable(value: Any) -> Any:
    """Convert deeply frozen content into deterministic JSON-compatible primitives."""

    if isinstance(value, Mapping):
        return {key: jsonable(value[key]) for key in sorted(value)}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [jsonable(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value
