"""The four agent-written contracts (ARTIFACTS.md section 5).

Agents write judgments, never facts (P1): no side, quantity (except a shrink),
price, hash, run ID or timestamp. The harness joins facts in by key. Every
model is frozen with ``extra="forbid"`` — unknown fields reject, matching
fail-closed rules. Conditional requirements are model validators so a payload
that parses but contradicts itself is still malformed.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from foundry.artifacts.types import (
    AuditCode,
    Confidence,
    Decision,
    KillCode,
    OverrideCode,
    PauseCode,
    Ruling,
    SubmitStatus,
    Verdict,
    VetoCode,
    _check_other_note,
)

NOTE_MAX = 280
RATIONALE_MAX = 1000
SUMMARY_MAX = 1500
BROKER_MESSAGE_MAX = 200

#: Reasoning fields. Display-only, like ``note``: no validator parses them and no
#: code routes on them, so a persuasive rationale cannot change what happens.
#: Decisions come only from the closed codes. Multi-line text is allowed.
RATIONALE_FIELD = Field(
    default=None,
    max_length=RATIONALE_MAX,
    description="Why this decision: the argument, the evidence weighed, what would change it. "
    "Display-only; recorded in the reasoning ledger.",
)
SUMMARY_FIELD = Field(
    default=None,
    max_length=SUMMARY_MAX,
    description="Cycle-level reasoning: what you looked at, what mattered, what you decided "
    "overall. Display-only; recorded in the reasoning ledger.",
)


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Noted(_Contract):
    note: str | None = Field(default=None, max_length=NOTE_MAX)

    @model_validator(mode="after")
    def _single_line(self) -> _Noted:
        if self.note is not None and "\n" in self.note:
            raise ValueError("note must be a single line")
        return self


# ---------------------------------------------------------------------------
# 5.1 researcher_review (agent, S2)
# ---------------------------------------------------------------------------


class VetoDecision(_Noted):
    symbol: str = Field(min_length=1)
    decision: Decision
    veto_codes: tuple[VetoCode, ...] = ()
    confidence: Confidence | None = None
    evidence_refs: tuple[str, ...] = ()
    rationale: str | None = RATIONALE_FIELD

    @model_validator(mode="after")
    def _conditional(self) -> VetoDecision:
        if self.decision is Decision.VETO:
            if not self.veto_codes:
                raise ValueError("veto requires at least one veto_code")
            if self.confidence is None:
                raise ValueError("veto requires a confidence")
            if not self.evidence_refs:
                raise ValueError("veto requires at least one evidence_ref")
        else:
            if self.veto_codes or self.confidence is not None or self.evidence_refs:
                raise ValueError("keep must not carry veto_codes, confidence or evidence_refs")
        _check_other_note(self.veto_codes, self.note, "veto")
        return self


class ResearcherReview(_Contract):
    decisions: tuple[VetoDecision, ...] = Field(min_length=1)
    summary: str | None = SUMMARY_FIELD

    @model_validator(mode="after")
    def _unique_symbols(self) -> ResearcherReview:
        symbols = [d.symbol for d in self.decisions]
        if len(set(symbols)) != len(symbols):
            raise ValueError("each symbol must appear exactly once")
        return self

    @property
    def vetoed_symbols(self) -> frozenset[str]:
        return frozenset(d.symbol for d in self.decisions if d.decision is Decision.VETO)


# ---------------------------------------------------------------------------
# 5.2 pm_decision (agent, S3)
# ---------------------------------------------------------------------------


class VetoRuling(_Noted):
    symbol: str = Field(min_length=1)
    ruling: Ruling
    override_code: OverrideCode | None = None
    rationale: str | None = RATIONALE_FIELD

    @model_validator(mode="after")
    def _conditional(self) -> VetoRuling:
        if self.ruling is Ruling.OVERRIDE:
            if self.override_code is None:
                raise ValueError("override requires an override_code")
        elif self.override_code is not None:
            raise ValueError("accept must not carry an override_code")
        _check_other_note(
            (self.override_code,) if self.override_code else (), self.note, "override"
        )
        return self


class PmDecision(_Contract):
    veto_rulings: tuple[VetoRuling, ...] = ()
    gross_scale: Literal[1.0, 0.5, 0.0]
    pause: bool = False
    pause_code: PauseCode | None = None
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    rationale: str | None = RATIONALE_FIELD
    summary: str | None = SUMMARY_FIELD

    @model_validator(mode="after")
    def _conditional(self) -> PmDecision:
        if self.note is not None and "\n" in self.note:
            raise ValueError("note must be a single line")
        if self.pause:
            if self.pause_code is None:
                raise ValueError("pause requires a pause_code")
        elif self.pause_code is not None:
            raise ValueError("pause_code requires pause=true")
        _check_other_note((self.pause_code,) if self.pause_code else (), self.note, "pause")
        symbols = [r.symbol for r in self.veto_rulings]
        if len(set(symbols)) != len(symbols):
            raise ValueError("each vetoed symbol must be ruled on exactly once")
        return self


# ---------------------------------------------------------------------------
# 5.3 risk_review (agent, S5)
# ---------------------------------------------------------------------------


class OrderVerdict(_Noted):
    intent_id: str = Field(min_length=1)
    verdict: Verdict
    shrink_qty: int | None = Field(default=None, gt=0)
    audit_codes: tuple[AuditCode, ...] = ()
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    rationale: str | None = RATIONALE_FIELD

    @model_validator(mode="after")
    def _conditional(self) -> OrderVerdict:
        if self.note is not None and "\n" in self.note:
            raise ValueError("note must be a single line")
        if self.verdict is Verdict.SHRINK:
            if self.shrink_qty is None:
                raise ValueError("shrink requires shrink_qty")
        elif self.shrink_qty is not None:
            raise ValueError("shrink_qty requires verdict=shrink")
        if self.verdict is Verdict.APPROVE:
            if self.audit_codes:
                raise ValueError("approve must not carry audit_codes")
        elif not self.audit_codes:
            raise ValueError(f"{self.verdict} requires at least one audit_code")
        _check_other_note(self.audit_codes, self.note, "audit")
        return self


class RiskReview(_Contract):
    verdicts: tuple[OrderVerdict, ...] = Field(min_length=1)
    activate_kill_switch: bool = False
    kill_code: KillCode | None = None
    kill_note: str | None = Field(default=None, max_length=NOTE_MAX)
    kill_rationale: str | None = RATIONALE_FIELD
    summary: str | None = SUMMARY_FIELD

    @model_validator(mode="after")
    def _conditional(self) -> RiskReview:
        if self.kill_note is not None and "\n" in self.kill_note:
            raise ValueError("kill_note must be a single line")
        if self.activate_kill_switch:
            if self.kill_code is None:
                raise ValueError("activate_kill_switch requires a kill_code")
            if not (self.kill_note and self.kill_note.strip()):
                raise ValueError("activate_kill_switch requires a kill_note")
        elif (
            self.kill_code is not None
            or self.kill_note is not None
            or self.kill_rationale is not None
        ):
            raise ValueError("kill fields require activate_kill_switch=true")
        _check_other_note((self.kill_code,) if self.kill_code else (), self.kill_note, "kill")
        ids = [v.intent_id for v in self.verdicts]
        if len(set(ids)) != len(ids):
            raise ValueError("each intent_id must be verdicted exactly once")
        return self


# ---------------------------------------------------------------------------
# 5.4 execution_report (agent, S7, Transport A only)
# ---------------------------------------------------------------------------


class OrderSubmission(_Noted):
    intent_id: str = Field(min_length=1)
    status: SubmitStatus
    broker_order_id: str | None = None
    broker_message: str | None = Field(default=None, max_length=BROKER_MESSAGE_MAX)

    @model_validator(mode="after")
    def _conditional(self) -> OrderSubmission:
        if self.status is SubmitStatus.SUBMITTED:
            if not (self.broker_order_id and self.broker_order_id.strip()):
                raise ValueError("submitted requires a broker_order_id")
        elif self.broker_order_id is not None:
            raise ValueError("broker_order_id requires status=submitted")
        if self.note is not None and "\n" in self.note:
            raise ValueError("note must be a single line")
        return self


class ExecutionReport(_Contract):
    results: tuple[OrderSubmission, ...] = Field(min_length=1)
    summary: str | None = SUMMARY_FIELD

    @model_validator(mode="after")
    def _unique(self) -> ExecutionReport:
        ids = [r.intent_id for r in self.results]
        if len(set(ids)) != len(ids):
            raise ValueError("each intent_id must be reported exactly once")
        return self


#: artifact_type -> payload model for agent contracts.
AGENT_CONTRACTS: dict[str, type[BaseModel]] = {
    "researcher_review": ResearcherReview,
    "pm_decision": PmDecision,
    "risk_review": RiskReview,
    "execution_report": ExecutionReport,
}


__all__ = [
    "AGENT_CONTRACTS",
    "BROKER_MESSAGE_MAX",
    "NOTE_MAX",
    "RATIONALE_MAX",
    "SUMMARY_MAX",
    "ExecutionReport",
    "OrderSubmission",
    "OrderVerdict",
    "PmDecision",
    "ResearcherReview",
    "RiskReview",
    "VetoDecision",
    "VetoRuling",
]
