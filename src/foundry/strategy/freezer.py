"""Human-confirmed conversion of a candidate into an immutable strategy version.

Ported from SignalFoundry ``strategy/freezer.py``. The regime-bucket and
meta-ranker freezes are not ported (BUILD.md section 6: out of scope), which
also drops the ``evaluation/regimes.py`` dependency.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from foundry.core.enums import CandidateStatus
from foundry.core.ids import new_id
from foundry.domain._immutability import deep_freeze
from foundry.domain.errors import StrategyFreezeError
from foundry.domain.strategy import FrozenStrategy, StrategyCandidate
from foundry.risk.policy import RiskPolicy


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalRecord:
    approval_id: str
    candidate_id: str
    strategy_id: str
    actor: str
    confirmed: bool
    approved_at: datetime
    strategy_hash: str
    exact_parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "exact_parameters", deep_freeze(self.exact_parameters))


class StrategyFreezer:
    """Validate the approval boundary and freeze every executable field."""

    _REQUIRED_FIELDS = frozenset(
        {
            "signal_dsl",
            "canonical_signal",
            "universe_spec",
            "portfolio_spec",
            "rebalance_spec",
            "execution_spec",
            "cost_spec",
            "risk_policy_id",
            "risk_policy_spec",
            "data_cutoff",
        }
    )

    def freeze(
        self,
        candidate: StrategyCandidate,
        *,
        approved_by: str,
        confirmed: bool,
        version: int = 1,
        strategy_id: str | None = None,
        approved_at: datetime | None = None,
        config_hash: str = "",
        code_version: str = "",
    ) -> tuple[FrozenStrategy, ApprovalRecord]:
        if candidate.status is not CandidateStatus.CANDIDATE:
            raise StrategyFreezeError("only an undecided candidate can be approved")
        if not confirmed:
            raise StrategyFreezeError("exact strategy parameters require explicit confirmation")
        if not approved_by.strip():
            raise StrategyFreezeError("approving actor is required")
        missing = self._REQUIRED_FIELDS - candidate.strategy_spec.keys()
        if missing:
            raise StrategyFreezeError(f"strategy specification missing: {sorted(missing)}")
        try:
            RiskPolicy.from_spec(
                candidate.strategy_spec["risk_policy_spec"],
                policy_id=str(candidate.strategy_spec["risk_policy_id"]),
            )
        except (TypeError, ValueError) as exc:
            raise StrategyFreezeError("strategy risk policy snapshot is invalid") from exc

        cutoff = candidate.strategy_spec["data_cutoff"]
        if isinstance(cutoff, str):
            try:
                cutoff = date.fromisoformat(cutoff)
            except ValueError as exc:
                raise StrategyFreezeError("data_cutoff must be an ISO date") from exc
        if not isinstance(cutoff, date) or isinstance(cutoff, datetime):
            raise StrategyFreezeError("data_cutoff must be a date")

        timestamp = approved_at or datetime.now(UTC)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise StrategyFreezeError("approval timestamp must be timezone-aware")
        resolved_id = strategy_id or new_id("strategy")
        frozen = FrozenStrategy(
            strategy_id=resolved_id,
            version=version,
            source_candidate_id=candidate.candidate_id,
            signal_dsl=candidate.strategy_spec["signal_dsl"],
            canonical_signal=str(candidate.strategy_spec["canonical_signal"]),
            universe_spec=candidate.strategy_spec["universe_spec"],
            portfolio_spec=candidate.strategy_spec["portfolio_spec"],
            rebalance_spec=candidate.strategy_spec["rebalance_spec"],
            execution_spec=candidate.strategy_spec["execution_spec"],
            cost_spec=candidate.strategy_spec["cost_spec"],
            risk_policy_id=str(candidate.strategy_spec["risk_policy_id"]),
            risk_policy_spec=candidate.strategy_spec.get("risk_policy_spec", {}),
            data_cutoff=cutoff,
            approved_by=approved_by,
            approved_at=timestamp,
            frozen_at=timestamp,
            config_hash=config_hash,
            code_version=code_version,
        )
        approval = ApprovalRecord(
            approval_id=new_id("approval"),
            candidate_id=candidate.candidate_id,
            strategy_id=resolved_id,
            actor=approved_by,
            confirmed=True,
            approved_at=timestamp,
            strategy_hash=frozen.strategy_hash,
            exact_parameters=frozen.executable_payload,
        )
        return frozen, approval
