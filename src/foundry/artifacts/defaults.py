"""Safe defaults for agent seats (ARTIFACTS.md section 6.3).

When a seat's output is unusable after one format-only retry, the harness
substitutes the documented default. Defaults are *subtractive*, never
additive — they can only reduce exposure or reject orders, never create
trades the deterministic planner did not already produce.

| Seat           | Default                                        |
|----------------|------------------------------------------------|
| researcher     | keep every symbol (no vetoes)                  |
| pm             | accept all vetoes, gross_scale=0.5, no pause   |
| risk auditor   | reject every order this cycle, no kill switch  |
| executor       | every order not_submitted; reconciler resolves |
|                | each as UNCERTAIN from a direct broker read    |

``default_from_context`` builds the default from the same
``ValidationContext`` the seat was validated against, so a default always
passes the coverage rules it replaces.
"""

from __future__ import annotations

from pydantic import BaseModel

from foundry.artifacts.contracts import (
    ExecutionReport,
    OrderSubmission,
    OrderVerdict,
    PmDecision,
    ResearcherReview,
    RiskReview,
    VetoDecision,
    VetoRuling,
)
from foundry.artifacts.types import (
    ArtifactType,
    AuditCode,
    Decision,
    Ruling,
    SubmitStatus,
    Verdict,
)
from foundry.artifacts.validate import ValidationContext


def default_researcher_review(symbols: tuple[str, ...]) -> ResearcherReview:
    """Keep every symbol — the least-subtractive default."""

    return ResearcherReview(
        decisions=tuple(VetoDecision(symbol=s, decision=Decision.KEEP) for s in symbols)
    )


def default_pm_decision(vetoed_symbols: tuple[str, ...] = ()) -> PmDecision:
    """Accept all vetoes at half scale — the conservative PM default.

    ``vetoed_symbols`` are the symbols the researcher vetoed; the default
    accepts each so the coverage rule still holds.
    """

    return PmDecision(
        veto_rulings=tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in vetoed_symbols),
        gross_scale=0.5,
        pause=False,
    )


def default_risk_review(intent_ids: tuple[str, ...]) -> RiskReview:
    """Reject every order this cycle — never activates the kill switch."""

    return RiskReview(
        verdicts=tuple(
            OrderVerdict(
                intent_id=i,
                verdict=Verdict.REJECT,
                audit_codes=(AuditCode.OTHER,),
                note="seat output unusable; safe default applied",
            )
            for i in intent_ids
        ),
        activate_kill_switch=False,
    )


#: Fixed reject notes for the auditor-failure fallback; never copied from agent output.
_NOT_REDUCTION_NOTE = "auditor unavailable: only existing reductions pass this cycle"
_OUTSIDE_BOUND_NOTE = "auditor unavailable: reduction does not satisfy the tightened bound"


def reduce_only_risk_review(
    intent_ids: tuple[str, ...],
    eligible: frozenset[str],
    *,
    non_reductions: frozenset[str],
) -> RiskReview:
    """Auditor-failure fallback: approve only ``eligible`` orders, reject every other one.

    Unlike ``default_risk_review`` this is not a blanket reject, so eligible
    reductions can still reach the RiskEngine. The caller decides eligibility
    from the original plan and the tightened bound, and names which rejects are
    not reductions at all; this function only encodes that decision. It never
    activates the kill switch: a seat failure is not a kill request.
    """

    verdicts: list[OrderVerdict] = []
    for intent_id in intent_ids:
        if intent_id in eligible:
            verdicts.append(OrderVerdict(intent_id=intent_id, verdict=Verdict.APPROVE))
            continue
        code, note = (
            (AuditCode.REDUCE_ONLY_MODE, _NOT_REDUCTION_NOTE)
            if intent_id in non_reductions
            else (AuditCode.OTHER, _OUTSIDE_BOUND_NOTE)
        )
        verdicts.append(
            OrderVerdict(
                intent_id=intent_id,
                verdict=Verdict.REJECT,
                audit_codes=(code,),
                note=note,
            )
        )
    return RiskReview(verdicts=tuple(verdicts), activate_kill_switch=False)


def default_execution_report(intent_ids: tuple[str, ...]) -> ExecutionReport:
    """Report every order as failed — never claims a fill."""

    return ExecutionReport(
        results=tuple(
            OrderSubmission(
                intent_id=i,
                status=SubmitStatus.NOT_SUBMITTED,
                note="seat output unusable; safe default applied",
            )
            for i in intent_ids
        )
    )


def default_from_context(artifact_type: ArtifactType, ctx: ValidationContext) -> BaseModel:
    """The seat's safe default, covering exactly the keys in ``ctx``."""

    if artifact_type is ArtifactType.RESEARCHER_REVIEW:
        return default_researcher_review(ctx.scope)
    if artifact_type is ArtifactType.PM_DECISION:
        return default_pm_decision(ctx.researcher_vetoes)
    if artifact_type is ArtifactType.RISK_REVIEW:
        return default_risk_review(tuple(ctx.planned_qty))
    if artifact_type is ArtifactType.EXECUTION_REPORT:
        return default_execution_report(ctx.approved_intent_ids)
    raise ValueError(f"{artifact_type} has no safe default")


def default_for(artifact_type: ArtifactType):
    """Return the default-payload factory for an agent artifact type."""

    return {
        ArtifactType.RESEARCHER_REVIEW: default_researcher_review,
        ArtifactType.PM_DECISION: default_pm_decision,
        ArtifactType.RISK_REVIEW: default_risk_review,
        ArtifactType.EXECUTION_REPORT: default_execution_report,
    }.get(artifact_type)


__all__ = [
    "default_execution_report",
    "default_for",
    "default_from_context",
    "default_pm_decision",
    "default_researcher_review",
    "default_risk_review",
    "reduce_only_risk_review",
]
