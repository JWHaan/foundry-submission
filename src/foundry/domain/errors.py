"""Safety-domain exceptions with explicit fail-closed meaning.

Ported from SignalFoundry ``domain/errors.py``.
"""

from foundry.core.errors import HardSafetyError, SafetyError


class InvalidStateTransition(SafetyError):
    """A strategy lifecycle transition is not permitted."""


class StrategyFreezeError(SafetyError):
    """A candidate cannot be converted into an immutable strategy."""


class OrderPlanningError(HardSafetyError):
    """Targets cannot be converted into safe, deterministic order intents."""


class BrokerSafetyError(HardSafetyError):
    """A broker response or broker capability cannot be trusted."""
