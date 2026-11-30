"""Schema boundary helpers for untrusted signal dictionaries."""

from __future__ import annotations

from typing import Any

from .ast import SignalNode


def parse_signal(value: SignalNode | dict[str, Any]) -> SignalNode:
    """Parse untrusted JSON-like input into an immutable :class:`SignalNode`."""

    if isinstance(value, SignalNode):
        return value
    if not isinstance(value, dict):
        raise TypeError("signal must be a JSON object or SignalNode")
    return SignalNode.model_validate(value)


def signal_json_schema() -> dict[str, Any]:
    """Return the Pydantic-generated JSON schema used at agent boundaries."""

    return SignalNode.model_json_schema()
