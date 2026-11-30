"""Stable content hashes for canonical signal definitions."""

from __future__ import annotations

import hashlib
from typing import Any

from .ast import SignalNode
from .canonicalize import canonical_signal_json
from .validator import SignalLimits


def signal_hash(value: SignalNode | dict[str, Any], limits: SignalLimits | None = None) -> str:
    payload = canonical_signal_json(value, limits).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
