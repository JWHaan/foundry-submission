"""Structured errors used across application boundaries.

Ported from SignalFoundry ``core/errors.py``.
"""


class FoundryError(Exception):
    """Base class for expected application failures."""


class ConfigurationError(FoundryError):
    """Configuration is missing, malformed, or unsafe."""


class DataQualityError(FoundryError):
    """Market data failed a deterministic quality gate."""


class ExternalServiceUnavailable(FoundryError):
    """An optional or required external service is unavailable."""


class PersistenceError(FoundryError):
    """Durable state cannot be trusted."""


class SafetyError(FoundryError):
    """A fail-closed safety condition blocked an operation."""


class HardSafetyError(SafetyError):
    """A breach that requires immediate strategy suspension."""
