"""Closed enums shared by the artifact contracts (ARTIFACTS.md section 5.0).

Codes are the decision signal: agents pick codes, they never write essays.
Every list is closed; ``other`` requires a ``note``. New codes cannot be added
mid-competition.
"""

from __future__ import annotations

from enum import StrEnum

from foundry.core.enums import RiskCheckCode


class ArtifactType(StrEnum):
    SIGNAL_BOOK = "signal_book"
    RESEARCHER_REVIEW = "researcher_review"
    PM_DECISION = "pm_decision"
    ORDER_PLAN = "order_plan"
    RISK_REVIEW = "risk_review"
    APPROVED_LIST = "approved_list"
    EXECUTION_REPORT = "execution_report"
    BROKER_RESULTS = "broker_results"
    RECONCILIATION = "reconciliation"


class Stage(StrEnum):
    S1 = "S1"
    S2 = "S2"
    S3 = "S3"
    S4 = "S4"
    S5 = "S5"
    S6 = "S6"
    S7 = "S7"
    S8 = "S8"


class Producer(StrEnum):
    SIGNAL = "signal"
    RESEARCHER = "researcher"
    PM = "pm"
    PLANNER = "planner"
    RISK_AUDITOR = "risk_auditor"
    RISK_GATE = "risk_gate"
    EXECUTOR = "executor"
    RECONCILER = "reconciler"


#: Which stage produces each artifact type and under which producer seat.
ARTIFACT_SPEC: dict[ArtifactType, tuple[Stage, Producer]] = {
    ArtifactType.SIGNAL_BOOK: (Stage.S1, Producer.SIGNAL),
    ArtifactType.RESEARCHER_REVIEW: (Stage.S2, Producer.RESEARCHER),
    ArtifactType.PM_DECISION: (Stage.S3, Producer.PM),
    ArtifactType.ORDER_PLAN: (Stage.S4, Producer.PLANNER),
    ArtifactType.RISK_REVIEW: (Stage.S5, Producer.RISK_AUDITOR),
    ArtifactType.APPROVED_LIST: (Stage.S6, Producer.RISK_GATE),
    ArtifactType.EXECUTION_REPORT: (Stage.S7, Producer.EXECUTOR),
    ArtifactType.BROKER_RESULTS: (Stage.S8, Producer.RECONCILER),
    ArtifactType.RECONCILIATION: (Stage.S8, Producer.RECONCILER),
}


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Decision(StrEnum):
    KEEP = "keep"
    VETO = "veto"


class Ruling(StrEnum):
    ACCEPT = "accept"
    OVERRIDE = "override"


class Verdict(StrEnum):
    APPROVE = "approve"
    SHRINK = "shrink"
    REJECT = "reject"


class SubmitStatus(StrEnum):
    SUBMITTED = "submitted"
    REJECTED_BY_BROKER = "rejected_by_broker"
    NOT_SUBMITTED = "not_submitted"


class Outcome(StrEnum):
    VALID = "valid"
    VALID_AFTER_RETRY = "valid_after_retry"
    DEFAULTED = "defaulted"


class VetoCode(StrEnum):
    EARNINGS_EVENT = "earnings_event"
    GUIDANCE_CHANGE = "guidance_change"
    CORPORATE_ACTION = "corporate_action"
    TRADING_HALT = "trading_halt"
    LEGAL_REGULATORY = "legal_regulatory"
    FRAUD_OR_ACCOUNTING = "fraud_or_accounting"
    ANALYST_DOWNGRADE_CLUSTER = "analyst_downgrade_cluster"
    SENTIMENT_SHOCK = "sentiment_shock"
    UNUSUAL_OPTIONS_ACTIVITY = "unusual_options_activity"
    ABNORMAL_FLOW = "abnormal_flow"
    LIQUIDITY = "liquidity"
    SQUEEZE_RISK = "squeeze_risk"
    STALE_OR_MISSING_DATA = "stale_or_missing_data"
    OTHER = "other"


class OverrideCode(StrEnum):
    EVIDENCE_INSUFFICIENT = "evidence_insufficient"
    EVIDENCE_STALE = "evidence_stale"
    ALREADY_PRICED = "already_priced"
    BOOK_BALANCE = "book_balance"
    OTHER = "other"


class PauseCode(StrEnum):
    MARKET_EVENT = "market_event"
    DATA_QUALITY = "data_quality"
    OPERATIONAL = "operational"
    OTHER = "other"


class AuditCode(StrEnum):
    """Auditor reason codes: every ``RiskCheckCode`` value plus agent-only codes.

    Sharing values with ``RiskCheckCode`` lets the deck put "the auditor said X"
    next to "the engine said Y" per order.
    """

    STRATEGY_ACTIVE = RiskCheckCode.STRATEGY_ACTIVE.value
    PAPER_ENVIRONMENT = RiskCheckCode.PAPER_ENVIRONMENT.value
    DATA_FRESH = RiskCheckCode.DATA_FRESH.value
    MARKET_SESSION_VALID = RiskCheckCode.MARKET_SESSION_VALID.value
    ORDER_QUANTITY_VALID = RiskCheckCode.ORDER_QUANTITY_VALID.value
    SYMBOL_IN_UNIVERSE = RiskCheckCode.SYMBOL_IN_UNIVERSE.value
    POSITION_LIMIT = RiskCheckCode.POSITION_LIMIT.value
    GROSS_EXPOSURE = RiskCheckCode.GROSS_EXPOSURE.value
    NET_EXPOSURE = RiskCheckCode.NET_EXPOSURE.value
    SINGLE_ORDER_NOTIONAL = RiskCheckCode.SINGLE_ORDER_NOTIONAL.value
    BUYING_POWER = RiskCheckCode.BUYING_POWER.value
    SHORT_BUYING_POWER = RiskCheckCode.SHORT_BUYING_POWER.value
    TURNOVER_LIMIT = RiskCheckCode.TURNOVER_LIMIT.value
    NO_DUPLICATE_INTENT = RiskCheckCode.NO_DUPLICATE_INTENT.value
    STRATEGY_NOT_SUSPENDED = RiskCheckCode.STRATEGY_NOT_SUSPENDED.value
    KILL_SWITCH_CLEAR = RiskCheckCode.KILL_SWITCH_CLEAR.value
    RECONCILIATION_HEALTHY = RiskCheckCode.RECONCILIATION_HEALTHY.value
    MAX_POSITIONS = RiskCheckCode.MAX_POSITIONS.value
    MIN_PRICE = RiskCheckCode.MIN_PRICE.value
    MIN_MARKET_CAP = RiskCheckCode.MIN_MARKET_CAP.value
    DAILY_ORDER_CAP = RiskCheckCode.DAILY_ORDER_CAP.value
    US_LISTED_ONLY = RiskCheckCode.US_LISTED_ONLY.value
    REDUCE_ONLY_MODE = RiskCheckCode.REDUCE_ONLY_MODE.value
    EVENT_RISK = "event_risk"
    LIQUIDITY = "liquidity"
    CONCENTRATION = "concentration"
    GAP_RISK = "gap_risk"
    OTHER = "other"


class KillCode(StrEnum):
    UNEXPLAINED_BROKER_ACTIVITY = "unexplained_broker_activity"
    SYSTEMIC_MARKET_EVENT = "systemic_market_event"
    RECONCILIATION_BREAK = "reconciliation_break"
    REPEATED_EXECUTION_ERRORS = "repeated_execution_errors"
    OTHER = "other"


def _check_other_note(
    codes: tuple[object, ...] | list[object], note: str | None, label: str
) -> None:
    has_other = any(getattr(code, "value", code) == "other" for code in codes)
    if has_other and not (note and note.strip()):
        raise ValueError(f"{label} requires a note when a code is 'other'")


__all__ = [
    "ARTIFACT_SPEC",
    "ArtifactType",
    "AuditCode",
    "Confidence",
    "Decision",
    "KillCode",
    "Outcome",
    "OverrideCode",
    "PauseCode",
    "Producer",
    "Ruling",
    "Stage",
    "SubmitStatus",
    "Verdict",
    "VetoCode",
    "_check_other_note",
]
