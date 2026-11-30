"""Strategy candidates, immutable versions, and the central lifecycle state machine.

Ported unchanged from SignalFoundry ``domain/strategy.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, ClassVar

from foundry.core.enums import CandidateStatus, StrategyStatus
from foundry.core.ids import content_hash, new_id
from foundry.domain._immutability import deep_freeze, jsonable
from foundry.domain.errors import InvalidStateTransition, StrategyFreezeError


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _require_aware(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")


@dataclass(frozen=True, slots=True, kw_only=True)
class StrategyCandidate:
    candidate_id: str
    experiment_id: str
    strategy_spec: Mapping[str, Any]
    candidate_metrics: Mapping[str, Any]
    status: CandidateStatus = CandidateStatus.CANDIDATE
    created_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not self.candidate_id.strip() or not self.experiment_id.strip():
            raise ValueError("candidate and experiment IDs are required")
        _require_aware(self.created_at, "created_at")
        object.__setattr__(self, "strategy_spec", deep_freeze(self.strategy_spec))
        object.__setattr__(self, "candidate_metrics", deep_freeze(self.candidate_metrics))


@dataclass(frozen=True, slots=True, kw_only=True)
class FrozenStrategy:
    """Immutable, hash-covered executable strategy definition."""

    strategy_id: str
    version: int
    source_candidate_id: str
    signal_dsl: Mapping[str, Any]
    canonical_signal: str
    universe_spec: Mapping[str, Any]
    portfolio_spec: Mapping[str, Any]
    rebalance_spec: Mapping[str, Any]
    execution_spec: Mapping[str, Any]
    cost_spec: Mapping[str, Any]
    risk_policy_id: str
    # The effective risk/monitoring rules are frozen with the executable version.
    # Empty keeps legacy fixtures readable; production paper execution rejects it.
    risk_policy_spec: Mapping[str, Any] = field(default_factory=dict)
    data_cutoff: date
    approved_by: str
    approved_at: datetime
    frozen_at: datetime
    config_hash: str = ""
    code_version: str = ""
    status: StrategyStatus = StrategyStatus.FROZEN
    strategy_hash: str = field(init=False)

    _VALID_STATUSES: ClassVar[frozenset[StrategyStatus]] = frozenset(
        {
            StrategyStatus.FROZEN,
            StrategyStatus.PAPER_TRADING,
            StrategyStatus.ACTIVE,
            StrategyStatus.WATCH,
            StrategyStatus.SUSPENDED,
            StrategyStatus.RESEARCH_REQUIRED,
            StrategyStatus.RETIRED,
        }
    )

    def __post_init__(self) -> None:
        if not self.strategy_id.strip() or not self.source_candidate_id.strip():
            raise StrategyFreezeError("strategy and source candidate IDs are required")
        if self.version < 1:
            raise StrategyFreezeError("strategy version must be positive")
        if not self.canonical_signal.strip() or not self.risk_policy_id.strip():
            raise StrategyFreezeError("canonical signal and risk policy are required")
        if not self.approved_by.strip():
            raise StrategyFreezeError("approving actor is required")
        if self.status not in self._VALID_STATUSES:
            raise StrategyFreezeError(f"{self.status} is not valid for a frozen strategy")
        _require_aware(self.approved_at, "approved_at")
        _require_aware(self.frozen_at, "frozen_at")
        for name in (
            "signal_dsl",
            "universe_spec",
            "portfolio_spec",
            "rebalance_spec",
            "execution_spec",
            "cost_spec",
            "risk_policy_spec",
        ):
            object.__setattr__(self, name, deep_freeze(getattr(self, name)))
        object.__setattr__(self, "strategy_hash", content_hash(self.executable_payload))

    @property
    def executable_payload(self) -> dict[str, Any]:
        """All fields whose change can alter forward behavior."""

        return {
            "signal_dsl": jsonable(self.signal_dsl),
            "canonical_signal": self.canonical_signal,
            "universe_spec": jsonable(self.universe_spec),
            "portfolio_spec": jsonable(self.portfolio_spec),
            "rebalance_spec": jsonable(self.rebalance_spec),
            "execution_spec": jsonable(self.execution_spec),
            "cost_spec": jsonable(self.cost_spec),
            "risk_policy_id": self.risk_policy_id,
            "risk_policy_spec": jsonable(self.risk_policy_spec),
            "data_cutoff": self.data_cutoff.isoformat(),
            "config_hash": self.config_hash,
            "code_version": self.code_version,
        }

    def with_status(self, status: StrategyStatus) -> FrozenStrategy:
        """Return a new lifecycle view without mutating executable rules."""

        return replace(self, status=status)

    def hash_is_valid(self) -> bool:
        return self.strategy_hash == content_hash(self.executable_payload)


@dataclass(frozen=True, slots=True)
class StrategyTransition:
    transition_id: str
    strategy_id: str
    from_status: StrategyStatus
    to_status: StrategyStatus
    actor: str
    reason: str
    human_approved: bool
    occurred_at: datetime


class StrategyStateMachine:
    """The only authority for strategy lifecycle changes."""

    _TRANSITIONS: ClassVar[dict[StrategyStatus, frozenset[StrategyStatus]]] = {
        StrategyStatus.CANDIDATE: frozenset({StrategyStatus.APPROVED, StrategyStatus.REJECTED}),
        StrategyStatus.APPROVED: frozenset({StrategyStatus.FROZEN}),
        StrategyStatus.FROZEN: frozenset({StrategyStatus.PAPER_TRADING}),
        StrategyStatus.PAPER_TRADING: frozenset({StrategyStatus.ACTIVE}),
        StrategyStatus.ACTIVE: frozenset({StrategyStatus.WATCH, StrategyStatus.SUSPENDED}),
        StrategyStatus.WATCH: frozenset({StrategyStatus.ACTIVE, StrategyStatus.SUSPENDED}),
        StrategyStatus.SUSPENDED: frozenset(
            {
                StrategyStatus.ACTIVE,
                StrategyStatus.RESEARCH_REQUIRED,
                StrategyStatus.RETIRED,
            }
        ),
    }
    _HUMAN_REQUIRED: ClassVar[frozenset[tuple[StrategyStatus, StrategyStatus]]] = frozenset(
        {
            (StrategyStatus.CANDIDATE, StrategyStatus.APPROVED),
            (StrategyStatus.CANDIDATE, StrategyStatus.REJECTED),
            (StrategyStatus.SUSPENDED, StrategyStatus.ACTIVE),
            (StrategyStatus.SUSPENDED, StrategyStatus.RESEARCH_REQUIRED),
            (StrategyStatus.SUSPENDED, StrategyStatus.RETIRED),
        }
    )

    @classmethod
    def validate(
        cls,
        current: StrategyStatus,
        target: StrategyStatus,
        *,
        human_approved: bool = False,
    ) -> None:
        if target not in cls._TRANSITIONS.get(current, frozenset()):
            raise InvalidStateTransition(f"invalid strategy transition: {current} -> {target}")
        if (current, target) in cls._HUMAN_REQUIRED and not human_approved:
            raise InvalidStateTransition(
                f"strategy transition {current} -> {target} requires explicit human approval"
            )

    @classmethod
    def transition(
        cls,
        strategy: FrozenStrategy,
        target: StrategyStatus,
        *,
        actor: str,
        reason: str,
        human_approved: bool = False,
        occurred_at: datetime | None = None,
    ) -> tuple[FrozenStrategy, StrategyTransition]:
        if not actor.strip() or not reason.strip():
            raise InvalidStateTransition("transition actor and reason are required for audit")
        cls.validate(strategy.status, target, human_approved=human_approved)
        timestamp = occurred_at or _utc_now()
        _require_aware(timestamp, "occurred_at")
        updated = strategy.with_status(target)
        transition = StrategyTransition(
            transition_id=new_id("transition"),
            strategy_id=strategy.strategy_id,
            from_status=strategy.status,
            to_status=target,
            actor=actor,
            reason=reason,
            human_approved=human_approved,
            occurred_at=timestamp,
        )
        return updated, transition
