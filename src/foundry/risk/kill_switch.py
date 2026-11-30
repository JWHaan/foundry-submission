"""Global paper-order kill switch.

Ported from SignalFoundry ``risk/kill_switch.py``. Foundry additions:

- ``blocks_orders``: fail-closed read. If the durable state cannot be read,
  the switch counts as active.
- ``authorized_clearers``: an explicit allowlist of human actors who may
  clear. Any agent or script may activate; only a named human clears.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from foundry.core.errors import PersistenceError, SafetyError


@dataclass(frozen=True, slots=True, kw_only=True)
class KillSwitchState:
    active: bool = False
    reason: str | None = None
    activated_by: str | None = None
    activated_at: datetime | None = None
    cleared_by: str | None = None
    cleared_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("activated_at", "cleared_at"):
            timestamp = getattr(self, name)
            if timestamp is not None and (
                timestamp.tzinfo is None or timestamp.utcoffset() is None
            ):
                raise ValueError(f"{name} must be timezone-aware")
        if self.active and (not self.reason or not self.activated_by or self.activated_at is None):
            raise ValueError("active kill-switch state requires durable activation metadata")


class KillSwitchStore(Protocol):
    """Persistence adapters implement this protocol so restart cannot clear safety state."""

    def load(self) -> KillSwitchState: ...

    def save(self, state: KillSwitchState) -> None: ...


class InMemoryKillSwitchStore:
    """Test double only. Production uses ``SqliteKillSwitchStore``."""

    def __init__(self, state: KillSwitchState | None = None) -> None:
        self._state = state or KillSwitchState()

    def load(self) -> KillSwitchState:
        return self._state

    def save(self, state: KillSwitchState) -> None:
        self._state = state


class KillSwitch:
    """Protect first; clearing always requires an explicit human confirmation."""

    def __init__(
        self,
        store: KillSwitchStore,
        *,
        authorized_clearers: frozenset[str] | None = None,
    ) -> None:
        if authorized_clearers is not None and not authorized_clearers:
            raise ValueError("authorized_clearers cannot be empty; pass None to disable the list")
        self._store = store
        self._authorized_clearers = (
            None
            if authorized_clearers is None
            else frozenset(name.strip().lower() for name in authorized_clearers)
        )

    @property
    def state(self) -> KillSwitchState:
        return self._store.load()

    @property
    def active(self) -> bool:
        return self.state.active

    @property
    def blocks_orders(self) -> bool:
        """Fail-closed view for the risk context: unreadable state blocks."""

        try:
            return self.state.active
        except PersistenceError:
            return True

    def activate(
        self,
        *,
        actor: str,
        reason: str,
        occurred_at: datetime | None = None,
    ) -> KillSwitchState:
        if not actor.strip() or not reason.strip():
            raise SafetyError("kill-switch actor and reason are required")
        current = self.state
        if current.active:
            return current
        timestamp = occurred_at or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise SafetyError("kill-switch timestamp must be timezone-aware")
        updated = replace(
            current,
            active=True,
            reason=reason,
            activated_by=actor,
            activated_at=timestamp,
            cleared_by=None,
            cleared_at=None,
        )
        self._store.save(updated)
        return updated

    def clear(
        self,
        *,
        actor: str,
        human_confirmed: bool,
        occurred_at: datetime | None = None,
    ) -> KillSwitchState:
        if not human_confirmed or not actor.strip():
            raise SafetyError("explicit human confirmation is required to clear the kill switch")
        if (
            self._authorized_clearers is not None
            and actor.strip().lower() not in self._authorized_clearers
        ):
            raise SafetyError(f"{actor!r} is not authorised to clear the kill switch")
        current = self.state
        if not current.active:
            return current
        timestamp = occurred_at or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise SafetyError("kill-switch timestamp must be timezone-aware")
        updated = replace(
            current,
            active=False,
            cleared_by=actor,
            cleared_at=timestamp,
        )
        self._store.save(updated)
        return updated
