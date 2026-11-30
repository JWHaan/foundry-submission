from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator


def _calendar_date(value: str) -> str:
    date.fromisoformat(value)
    return value


Number = Annotated[float, Field(allow_inf_nan=False)]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=1_000_000)]
Symbol = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,14}$")]
PublicId = Annotated[str, Field(pattern=r"^pub_[a-f0-9]{24}$")]
SessionDate = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(_calendar_date)]
SeatName = Literal["researcher", "pm", "risk_auditor", "executor"]
SourceState = Literal["available", "missing", "empty", "invalid", "busy"]
Health = Literal[
    "valid",
    "valid_after_retry",
    "defaulted",
    "timed-out",
    "stale",
    "pending",
    "unknown",
]
Limitation = Literal[
    "benchmark_unavailable",
    "cost_basis_unavailable",
    "pnl_unavailable",
    "sector_unavailable",
    "latency_unavailable",
    "insufficient_nav_history",
    "targets_unavailable",
    "partial_sources",
    "run_mismatch",
    "nav_change_not_flow_adjusted",
    "execution_metrics_unavailable",
    "vetoes_truncated",
    "trades_incomplete",
    "fees_unattributed",
    "realized_pnl_incomplete",
    "decisions_incomplete",
    "decisions_truncated",
    "run_history_incomplete",
]
VetoReason = Literal[
    "earnings_event",
    "guidance_change",
    "corporate_action",
    "trading_halt",
    "legal_regulatory",
    "fraud_or_accounting",
    "analyst_downgrade_cluster",
    "sentiment_shock",
    "unusual_options_activity",
    "abnormal_flow",
    "liquidity",
    "squeeze_risk",
    "stale_or_missing_data",
    "other",
    "unknown",
]


#: Closed reason vocabulary for the decision log. It is the union of the researcher veto
#: codes, the S6 gate block reasons, the RiskEngine check codes (``RiskCheckCode``), the
#: Risk Auditor's agent-only audit codes and the execution outcomes. Free-text details are
#: never published; a detail token outside this list becomes ``unknown``.
DecisionReason = Literal[
    # Researcher veto codes (VetoReason).
    "earnings_event",
    "guidance_change",
    "corporate_action",
    "trading_halt",
    "legal_regulatory",
    "fraud_or_accounting",
    "analyst_downgrade_cluster",
    "sentiment_shock",
    "unusual_options_activity",
    "abnormal_flow",
    "liquidity",
    "squeeze_risk",
    "stale_or_missing_data",
    # S6 gate block reasons (BlockReason).
    "auditor_reject",
    "coerced_reject",
    "engine_block",
    "kill_switch",
    # RiskEngine checks (RiskCheckCode).
    "strategy_active",
    "paper_environment",
    "data_fresh",
    "market_session_valid",
    "order_quantity_valid",
    "symbol_in_universe",
    "position_limit",
    "gross_exposure",
    "net_exposure",
    "single_order_notional",
    "buying_power",
    "short_buying_power",
    "turnover_limit",
    "no_duplicate_intent",
    "strategy_not_suspended",
    "kill_switch_clear",
    "reconciliation_healthy",
    "max_positions",
    "min_price",
    "min_market_cap",
    "daily_order_cap",
    "us_listed_only",
    "reduce_only_mode",
    # Risk Auditor agent-only codes (AuditCode).
    "event_risk",
    "concentration",
    "gap_risk",
    # Execution outcomes.
    "not_submitted",
    "broker_rejected",
    "broker_uncertain",
    "cancelled",
    "other",
    "unknown",
]
DecisionStage = Literal[
    "risk_engine", "researcher", "pm", "risk_auditor", "executor_gate", "broker"
]
DecisionOutcome = Literal[
    "proposed", "approved", "vetoed", "blocked", "submitted", "filled", "rejected", "cancelled"
]


class PublicModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class Source(PublicModel):
    state: SourceState
    observed_at: AwareDatetime | None


class Sources(PublicModel):
    ledger: Source
    artifacts: Source
    cycles: Source
    controls: Source
    operations: Source


class Summary(PublicModel):
    equity: Number | None
    cash: Number | None
    #: Average-cost P&L. Unrealised is null unless every open position's cost is explained by
    #: attributed fills; realised is null when any closing fill cannot be costed; fees is null
    #: when no fee was recorded; net is null unless all three components are known.
    unrealized_pnl: Number | None
    realized_pnl: Number | None
    fees: NonNegative | None
    net_pnl: Number | None
    return_pct: Number | None
    benchmark_return_pct: Number | None
    max_drawdown: NonNegative | None
    sharpe: Number | None
    last_cycle_timestamp: AwareDatetime | None


class EquityPoint(PublicModel):
    session: SessionDate
    equity: Number
    return_pct: Number | None
    benchmark_return_pct: Number | None
    drawdown_pct: NonNegative | None


class Performance(PublicModel):
    as_of: AwareDatetime | None
    history: Annotated[list[EquityPoint], Field(max_length=5000)]
    return_basis: Literal["nav_change"]
    sharpe_basis: Literal["daily_nav_change_252_zero_rf_min_20"]


class Position(PublicModel):
    symbol: Symbol
    qty: Number
    avg_price: NonNegative | None
    current_price: NonNegative
    pnl: Number | None
    sector: (
        Literal[
            "Communication Services",
            "Consumer Discretionary",
            "Consumer Staples",
            "Energy",
            "Financials",
            "Health Care",
            "Industrials",
            "Information Technology",
            "Materials",
            "Real Estate",
            "Utilities",
        ]
        | None
    )


class TargetAllocation(PublicModel):
    symbol: Symbol
    target_qty: Number
    allocation_pct: Number | None
    basis: Literal["post_gate"]
    cycle_id: PublicId


class Portfolio(PublicModel):
    as_of: AwareDatetime | None
    positions: Annotated[list[Position], Field(max_length=1000)]
    target_allocations: Annotated[list[TargetAllocation], Field(max_length=1000)]
    gross_exposure_pct: NonNegative | None
    net_exposure_pct: Number | None


class SeatStatus(PublicModel):
    seat: SeatName
    health: Health
    observed_at: AwareDatetime | None
    credits: NonNegative | None
    attempts: Count | None
    latency_ms: NonNegative | None


class VetoEvent(PublicModel):
    cycle_id: PublicId
    symbol: Symbol
    codes: Annotated[list[VetoReason], Field(max_length=32)]
    observed_at: AwareDatetime


class Governance(PublicModel):
    as_of: AwareDatetime | None
    seats: Annotated[list[SeatStatus], Field(min_length=4, max_length=4)]
    degradation: Literal["normal", "scaled", "entries_frozen", "reduce_only", "paused", "unknown"]
    gross_scale: Annotated[float, Field(ge=0, le=1)] | None
    entries_frozen: bool | None
    raw_veto_count: Count | None
    effective_veto_count: Count | None
    vetoes: Annotated[list[VetoEvent], Field(max_length=500)]
    kill_switch_active: bool | None
    fail_closed: Literal["blocked", "clear", "unknown"]
    reconciliation: Literal["clean", "break", "unknown"]
    run_history: RunHistory

    @model_validator(mode="after")
    def distinct_seats(self) -> Governance:
        if {seat.seat for seat in self.seats} != {"researcher", "pm", "risk_auditor", "executor"}:
            raise ValueError("exactly one status per seat is required")
        return self


class StageStatus(PublicModel):
    stage: Literal["guard", "S1", "S2", "S3", "S4", "S5", "S6", "wait_open", "S7", "S8"]
    status: Literal["started", "done", "failed", "unknown"]
    observed_at: AwareDatetime


class IntentStatus(PublicModel):
    intent_id: PublicId
    symbol: Symbol
    side: Literal["buy", "sell"]
    status: Literal[
        "planned",
        "approved",
        "submitted",
        "partial",
        "filled",
        "cancelled",
        "rejected",
        "blocked",
        "uncertain",
        "unknown",
    ]
    requested_qty: NonNegative
    filled_qty: NonNegative | None
    slippage_bps: Number | None
    block_reason: Literal["gate_blocked", "broker_rejected", "not_submitted", "unknown"] | None


#: Closed run-stop vocabulary: the legacy ``CycleStop`` reasons plus the failure
#: classes the two-dimensional ``STAGE::CLASS`` stop codes publish as. The raw
#: ``summary["stop"]`` record keeps full stage x class precision.
StopReason = Literal[
    "broker_io",
    "budget",
    "contract_invalid",
    "data_quality",
    "stale_data",
    "gate_build",
    "internal",
    "kill_switch",
    "late_start",
    "limiter",
    "pm_pause",
    "price_collar",
    "recon_break",
    "risk_block",
    "seat_output",
    "stage_incomplete",
    "stage_error",
    "suspended",
    "no_executor",
    "other",
]


class Cycle(PublicModel):
    cycle_id: PublicId
    session: SessionDate
    status: Literal["running", "completed", "stopped", "unknown"]
    stop_reason: StopReason | None
    observed_at: AwareDatetime
    stages: Annotated[list[StageStatus], Field(max_length=12)]
    intents: Annotated[list[IntentStatus], Field(max_length=1000)]
    fill_rate_pct: Annotated[float, Field(ge=0, le=100)] | None
    slippage_bps: Number | None


class Trade(PublicModel):
    """One broker order's cumulative fill. Identifiers are opaque hashes that include the
    high-entropy intent ID, so short broker order numbers cannot be recovered by enumeration."""

    trade_id: PublicId
    cycle_id: PublicId
    session: SessionDate
    observed_at: AwareDatetime | None
    kind: Literal["strategy", "verification"]
    symbol: Symbol
    side: Literal["buy", "sell"]
    qty: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    avg_price: NonNegative
    notional: NonNegative
    fee: NonNegative | None
    slippage_bps: Number | None
    #: Average-cost P&L realised by the part of this order that reduced an existing position
    #: (sells of longs, buys covering shorts). Null for opening orders or when cost is unknown.
    realized_pnl: Number | None


class Decision(PublicModel):
    """One symbol decision in one cycle: which stage decided it, the outcome and a closed
    reason code. Built only from durable ledger, artifact and cycle-summary records."""

    cycle_id: PublicId
    session: SessionDate | None
    symbol: Symbol
    side: Literal["buy", "sell"] | None
    stage: DecisionStage | None
    outcome: DecisionOutcome
    reason_code: DecisionReason | None
    reason_codes: Annotated[list[DecisionReason], Field(max_length=32)]
    pm_ruling: Literal["accept", "override"] | None
    requested_qty: NonNegative | None
    filled_qty: NonNegative | None


class Decisions(PublicModel):
    as_of: AwareDatetime | None
    rows: Annotated[list[Decision], Field(max_length=2000)]


class SeatRun(PublicModel):
    seat: SeatName
    outcome: Literal["valid", "valid_after_retry", "defaulted", "unknown"] | None
    attempts: Count | None
    credits: NonNegative | None
    #: Seconds since the previous seat's artifact in the same cycle (researcher, pm,
    #: risk_auditor, executor order); null when the previous artifact is missing or later.
    elapsed_s: NonNegative | None
    observed_at: AwareDatetime | None


class CycleRunHistory(PublicModel):
    cycle_id: PublicId
    session: SessionDate
    seats: Annotated[list[SeatRun], Field(min_length=4, max_length=4)]
    credits: NonNegative | None

    @model_validator(mode="after")
    def distinct_seats(self) -> CycleRunHistory:
        if [seat.seat for seat in self.seats] != ["researcher", "pm", "risk_auditor", "executor"]:
            raise ValueError("seats must be listed once each in pipeline order")
        return self


class DailyCredits(PublicModel):
    session: SessionDate
    cycles: Count
    credits: NonNegative | None
    researcher: NonNegative | None
    pm: NonNegative | None
    risk_auditor: NonNegative | None
    executor: NonNegative | None


class SeatTotals(PublicModel):
    seat: SeatName
    runs: Count
    credits: NonNegative | None
    attempts: Count | None
    defaulted: Count


class RunHistory(PublicModel):
    as_of: AwareDatetime | None
    cycles: Annotated[list[CycleRunHistory], Field(max_length=30)]
    daily: Annotated[list[DailyCredits], Field(max_length=90)]
    seats: Annotated[list[SeatTotals], Field(min_length=4, max_length=4)]


StrategyStatusName = Literal[
    "CANDIDATE",
    "REJECTED",
    "APPROVED",
    "FROZEN",
    "PAPER_TRADING",
    "ACTIVE",
    "WATCH",
    "SUSPENDED",
    "RESEARCH_REQUIRED",
    "RETIRED",
]


class JobRun(PublicModel):
    """One scheduled host job run, from the job log (start and finish lines)."""

    job: Literal["prepare", "cycle", "eod", "backup", "preflight", "rehearsal"]
    started_at: AwareDatetime
    finished_at: AwareDatetime | None
    outcome: Literal["running", "ok", "skipped", "stopped", "failed", "unknown"]
    exit_code: Annotated[int, Field(ge=-1, le=255)] | None


class DataPreparation(PublicModel):
    session: SessionDate
    prepared_at: AwareDatetime | None
    quality_ok: bool
    eligible_count: Count | None
    total_members: Count | None
    excluded_count: Count | None
    issue: Literal["quality_failures", "stale_data", "fetch_error", "incomplete", "other"] | None


class StrategyTransitionEvent(PublicModel):
    from_status: StrategyStatusName
    to_status: StrategyStatusName
    occurred_at: AwareDatetime
    cause: Literal[
        "owner_approval",
        "drawdown",
        "drawdown_recovery",
        "reconciliation_break",
        "kill_switch",
        "other",
    ]


class EndOfDayReport(PublicModel):
    session: SessionDate
    generated_at: AwareDatetime | None
    nav: Number
    daily_return_pct: Number | None
    drawdown_pct: NonNegative
    strategy_status: StrategyStatusName
    reconciliation: Literal["clean", "break", "unknown"]
    fills: Count
    fees: NonNegative


class Operations(PublicModel):
    as_of: AwareDatetime | None
    strategy_status: StrategyStatusName | None
    transitions: Annotated[list[StrategyTransitionEvent], Field(max_length=100)]
    data_preparations: Annotated[list[DataPreparation], Field(max_length=30)]
    jobs: Annotated[list[JobRun], Field(max_length=200)]
    end_of_day: Annotated[list[EndOfDayReport], Field(max_length=30)]


class TelemetrySnapshot(PublicModel):
    schema_version: Literal["1"]
    published_at: AwareDatetime
    mode: Literal["live", "stub", "synthetic"]
    sources: Sources
    limitations: Annotated[list[Limitation], Field(max_length=32)]
    summary: Summary
    performance: Performance
    portfolio: Portfolio
    governance: Governance
    cycles: Annotated[list[Cycle], Field(max_length=30)]
    trades: Annotated[list[Trade], Field(max_length=2000)]
    decisions: Decisions
    operations: Operations


class Manifest(PublicModel):
    schema_version: Literal["1"]
    snapshot: Annotated[str, Field(pattern=r"^snapshot\.[a-f0-9]{64}\.json$")]
    sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    published_at: AwareDatetime
