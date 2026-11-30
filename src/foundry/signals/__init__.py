"""Safe, deterministic signal DSL and compiler.

Ported unchanged from SignalFoundry ``signals/``.
"""

from .ast import FieldName, OperatorName, SignalNode
from .canonicalize import canonical_signal_json, canonicalize_signal
from .compiler import CompiledSignal, SignalCompiler
from .hash import signal_hash
from .schema import parse_signal, signal_json_schema
from .validator import (
    SignalLimits,
    SignalValidationError,
    SignalValidationResult,
    SignalValidator,
    validate_signal,
)

__all__ = [
    "CompiledSignal",
    "FieldName",
    "OperatorName",
    "SignalCompiler",
    "SignalLimits",
    "SignalNode",
    "SignalValidationError",
    "SignalValidationResult",
    "SignalValidator",
    "canonical_signal_json",
    "canonicalize_signal",
    "parse_signal",
    "signal_hash",
    "signal_json_schema",
    "validate_signal",
]
