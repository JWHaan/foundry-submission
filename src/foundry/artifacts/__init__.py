"""Artifact contract layer (ARTIFACTS.md).

Agents write judgments; code writes facts. Every artifact is an envelope
(stamp) plus a payload, content-hashed and stored write-once. Agent output
enters only through ``ingest_agent_output``.
"""

from foundry.artifacts.contracts import (
    AGENT_CONTRACTS,
    ExecutionReport,
    OrderSubmission,
    OrderVerdict,
    PmDecision,
    ResearcherReview,
    RiskReview,
    VetoDecision,
    VetoRuling,
)
from foundry.artifacts.defaults import (
    default_execution_report,
    default_for,
    default_from_context,
    default_pm_decision,
    default_researcher_review,
    default_risk_review,
    reduce_only_risk_review,
)
from foundry.artifacts.envelope import (
    AgentCall,
    Envelope,
    InputRef,
    RunStamp,
    StoredArtifact,
    build_envelope,
    ref_to,
)
from foundry.artifacts.gate import MIN_ORDER_NOTIONAL, apply_kill_request, merge_gate
from foundry.artifacts.ingest import AgentMeta, IngestResult, ingest_agent_output, retry_prompt
from foundry.artifacts.pack import ContextPackIndex, EvidenceItem
from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    BlockedOrder,
    BlockReason,
    BrokerResults,
    OrderPlan,
    PlanApplied,
    SignalBook,
    SignalTarget,
)
from foundry.artifacts.store import ArtifactConflictError, ArtifactIntegrityError, ArtifactStore
from foundry.artifacts.types import ARTIFACT_SPEC, ArtifactType, Outcome
from foundry.artifacts.validate import (
    MalformedArtifact,
    ValidationContext,
    parse_agent_output,
)

__all__ = [
    "AGENT_CONTRACTS",
    "ARTIFACT_SPEC",
    "MIN_ORDER_NOTIONAL",
    "AgentCall",
    "AgentMeta",
    "ApprovedList",
    "ApprovedOrder",
    "ArtifactConflictError",
    "ArtifactIntegrityError",
    "ArtifactStore",
    "ArtifactType",
    "BlockReason",
    "BlockedOrder",
    "BrokerResults",
    "ContextPackIndex",
    "Envelope",
    "EvidenceItem",
    "ExecutionReport",
    "IngestResult",
    "InputRef",
    "MalformedArtifact",
    "OrderPlan",
    "OrderSubmission",
    "OrderVerdict",
    "Outcome",
    "PlanApplied",
    "PmDecision",
    "ResearcherReview",
    "RiskReview",
    "RunStamp",
    "SignalBook",
    "SignalTarget",
    "StoredArtifact",
    "ValidationContext",
    "VetoDecision",
    "VetoRuling",
    "apply_kill_request",
    "build_envelope",
    "default_execution_report",
    "default_for",
    "default_from_context",
    "default_pm_decision",
    "default_researcher_review",
    "default_risk_review",
    "ingest_agent_output",
    "merge_gate",
    "parse_agent_output",
    "reduce_only_risk_review",
    "ref_to",
    "retry_prompt",
]
