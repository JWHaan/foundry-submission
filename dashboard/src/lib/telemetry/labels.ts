import type {
  BlockReason,
  CycleStatus,
  Degradation,
  DecisionOutcome,
  DecisionReason,
  DecisionStage,
  FailClosed,
  Health,
  IntentStatusValue,
  JobName,
  JobOutcome,
  Limitation,
  PrepIssue,
  Reconciliation,
  SeatName,
  SeatRunOutcome,
  SourceState,
  StageName,
  StageStatusValue,
  StopReason,
  StrategyStatusName,
  TransitionCause,
  VetoReason,
} from "./types";

export type Tone = "ok" | "caution" | "alert" | "neutral";

export const SEAT_LABEL: Record<SeatName, string> = {
  researcher: "Researcher",
  pm: "PM",
  risk_auditor: "Risk auditor",
  executor: "Executor",
};

export const HEALTH_LABEL: Record<Health, { label: string; tone: Tone }> = {
  valid: { label: "Valid", tone: "ok" },
  valid_after_retry: { label: "Valid after retry", tone: "caution" },
  defaulted: { label: "Defaulted", tone: "caution" },
  "timed-out": { label: "Timed out", tone: "alert" },
  stale: { label: "Stale", tone: "caution" },
  pending: { label: "Pending", tone: "neutral" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const DEGRADATION_LABEL: Record<Degradation, { label: string; tone: Tone }> = {
  normal: { label: "Normal", tone: "ok" },
  scaled: { label: "Scaled", tone: "caution" },
  entries_frozen: { label: "Entries frozen", tone: "caution" },
  reduce_only: { label: "Reduce only", tone: "alert" },
  paused: { label: "Paused", tone: "alert" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const FAIL_CLOSED_LABEL: Record<FailClosed, { label: string; tone: Tone }> = {
  blocked: { label: "Blocked", tone: "alert" },
  clear: { label: "Clear", tone: "ok" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const RECONCILIATION_LABEL: Record<Reconciliation, { label: string; tone: Tone }> = {
  clean: { label: "Clean", tone: "ok" },
  break: { label: "Break", tone: "alert" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const VETO_LABEL: Record<VetoReason, string> = {
  earnings_event: "Earnings event",
  guidance_change: "Guidance change",
  corporate_action: "Corporate action",
  trading_halt: "Trading halt",
  legal_regulatory: "Legal / regulatory",
  fraud_or_accounting: "Fraud or accounting",
  analyst_downgrade_cluster: "Analyst downgrade cluster",
  sentiment_shock: "Sentiment shock",
  unusual_options_activity: "Unusual options activity",
  abnormal_flow: "Abnormal flow",
  liquidity: "Liquidity",
  squeeze_risk: "Squeeze risk",
  stale_or_missing_data: "Stale or missing data",
  other: "Other",
  unknown: "Unknown",
};

export const LIMITATION_LABEL: Record<Limitation, string> = {
  benchmark_unavailable: "SPY benchmark history is not published; no benchmark comparison is shown.",
  cost_basis_unavailable:
    "Average cost cannot be derived: not every open share is explained by recorded fills, so average price and unrealised P&L are not available.",
  pnl_unavailable: "Position P&L is not published; P&L is not available.",
  sector_unavailable: "Sector classification is not published for some or all positions.",
  latency_unavailable: "Seat and stage latencies are not published; none are shown.",
  insufficient_nav_history: "Too few NAV observations for a Sharpe ratio.",
  targets_unavailable: "No post-gate planned targets are published for this snapshot.",
  partial_sources: "One or more sources are missing, empty, invalid or busy.",
  run_mismatch: "Source runs do not correspond; figures may come from different cycles.",
  nav_change_not_flow_adjusted: "Returns are NAV change, not money-weighted investment returns.",
  execution_metrics_unavailable: "Execution metrics (fill rate, slippage) are not available for this snapshot.",
  vetoes_truncated: "The veto log is limited to the newest 500 events; older events are not shown.",
  trades_incomplete:
    "Some fills could not be attributed to a recorded intent, or the ledger exceeds the newest 2000 orders; those trades are not shown.",
  fees_unattributed:
    "Some broker fees could not be attributed to a specific order, so fee totals and net P&L may be incomplete.",
  realized_pnl_incomplete:
    "A closing fill could not be costed against an average cost, so realised P&L is not available.",
  decisions_incomplete:
    "The decision log is incomplete: a source is unavailable or some vetoes were truncated, so some decisions are not shown.",
  decisions_truncated: "The decision log is limited to the newest 2000 rows; older decisions are not shown.",
  run_history_incomplete:
    "Agent run history is incomplete: the artifacts index is unavailable or some credit figures are missing.",
};

export const SOURCE_LABEL: Record<"ledger" | "artifacts" | "cycles" | "controls" | "operations", string> = {
  ledger: "Ledger",
  artifacts: "Artifacts",
  cycles: "Cycles",
  controls: "Controls",
  operations: "Operations",
};

export const SOURCE_STATE_LABEL: Record<SourceState, { label: string; tone: Tone }> = {
  available: { label: "Available", tone: "ok" },
  missing: { label: "Missing", tone: "alert" },
  empty: { label: "Empty", tone: "caution" },
  invalid: { label: "Invalid", tone: "alert" },
  busy: { label: "Busy", tone: "caution" },
};

export const STAGE_ORDER: readonly StageName[] = ["guard", "S1", "S2", "S3", "S4", "S5", "S6", "wait_open", "S7", "S8"];

export const STAGE_STATUS_LABEL: Record<StageStatusValue, { label: string; tone: Tone }> = {
  done: { label: "Done", tone: "ok" },
  started: { label: "Started", tone: "caution" },
  failed: { label: "Failed", tone: "alert" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const CYCLE_STATUS_LABEL: Record<CycleStatus, { label: string; tone: Tone }> = {
  completed: { label: "Completed", tone: "ok" },
  running: { label: "Running", tone: "caution" },
  stopped: { label: "Stopped", tone: "alert" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const INTENT_STATUS_LABEL: Record<IntentStatusValue, { label: string; tone: Tone }> = {
  planned: { label: "Planned", tone: "neutral" },
  approved: { label: "Approved", tone: "neutral" },
  submitted: { label: "Submitted", tone: "caution" },
  partial: { label: "Partially filled", tone: "caution" },
  filled: { label: "Filled", tone: "ok" },
  cancelled: { label: "Cancelled", tone: "neutral" },
  rejected: { label: "Rejected", tone: "alert" },
  blocked: { label: "Blocked", tone: "alert" },
  uncertain: { label: "Uncertain", tone: "caution" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const BLOCK_REASON_LABEL: Record<BlockReason, string> = {
  gate_blocked: "Blocked by pre-trade gate",
  broker_rejected: "Rejected by broker",
  not_submitted: "Not submitted",
  unknown: "Unknown reason",
};

export const TONE_TEXT: Record<Tone, string> = {
  ok: "text-tone-ok",
  caution: "text-tone-caution",
  alert: "text-tone-alert",
  neutral: "text-tone-neutral",
};

export const STOP_REASON_LABEL: Record<StopReason, string> = {
  budget: "Credit budget exhausted",
  data_quality: "Market data failed quality checks",
  stale_data: "Market data was stale",
  kill_switch: "Kill switch active",
  late_start: "Started too late for the session",
  pm_pause: "PM paused trading",
  price_collar: "Price outside the allowed collar",
  recon_break: "Reconciliation break",
  risk_block: "Blocked by the risk engine",
  stage_incomplete: "A stage did not complete",
  stage_error: "A stage raised an error",
  suspended: "Strategy suspended",
  no_executor: "Run without the Executor (dry run)",
  other: "Other reason",
};

export const JOB_LABEL: Record<JobName, string> = {
  prepare: "Data preparation",
  cycle: "Trading cycle",
  eod: "End of day",
  backup: "Backup",
  preflight: "Preflight",
  rehearsal: "Rehearsal",
};

export const JOB_OUTCOME_LABEL: Record<JobOutcome, { label: string; tone: Tone }> = {
  running: { label: "Running", tone: "caution" },
  ok: { label: "OK", tone: "ok" },
  skipped: { label: "Skipped (outside window)", tone: "neutral" },
  stopped: { label: "Stopped", tone: "alert" },
  failed: { label: "Failed", tone: "alert" },
  unknown: { label: "Unknown", tone: "neutral" },
};

export const PREP_ISSUE_LABEL: Record<PrepIssue, string> = {
  quality_failures: "Too many names failed quality checks",
  stale_data: "Stale market data",
  fetch_error: "Data fetch error",
  incomplete: "Preparation did not finish",
  other: "Other issue",
};

export const TRANSITION_CAUSE_LABEL: Record<TransitionCause, string> = {
  owner_approval: "Owner approval",
  drawdown: "Drawdown limit",
  drawdown_recovery: "Recovered from drawdown",
  reconciliation_break: "Reconciliation break",
  kill_switch: "Kill switch",
  other: "Other",
};

export const STRATEGY_STATUS_TONE: Record<StrategyStatusName, Tone> = {
  CANDIDATE: "neutral",
  REJECTED: "alert",
  APPROVED: "neutral",
  FROZEN: "neutral",
  PAPER_TRADING: "caution",
  ACTIVE: "ok",
  WATCH: "caution",
  SUSPENDED: "alert",
  RESEARCH_REQUIRED: "alert",
  RETIRED: "neutral",
};

export const DECISION_REASON_LABEL: Record<DecisionReason, string> = {
  earnings_event: "Earnings event",
  guidance_change: "Guidance change",
  corporate_action: "Corporate action",
  trading_halt: "Trading halt",
  legal_regulatory: "Legal or regulatory",
  fraud_or_accounting: "Fraud or accounting",
  analyst_downgrade_cluster: "Analyst downgrade cluster",
  sentiment_shock: "Sentiment shock",
  unusual_options_activity: "Unusual options activity",
  abnormal_flow: "Abnormal flow",
  liquidity: "Liquidity",
  squeeze_risk: "Squeeze risk",
  stale_or_missing_data: "Stale or missing data",
  auditor_reject: "Rejected by risk auditor",
  coerced_reject: "Coerced rejection",
  engine_block: "Blocked by executor gate",
  kill_switch: "Kill switch active",
  strategy_active: "Strategy not active",
  paper_environment: "Not a paper environment",
  data_fresh: "Market data not fresh",
  market_session_valid: "Outside valid market session",
  order_quantity_valid: "Invalid order quantity",
  symbol_in_universe: "Symbol outside universe",
  position_limit: "Position limit",
  gross_exposure: "Gross exposure limit",
  net_exposure: "Net exposure limit",
  single_order_notional: "Single-order notional limit",
  buying_power: "Insufficient buying power",
  short_buying_power: "Insufficient short buying power",
  turnover_limit: "Turnover limit",
  no_duplicate_intent: "Duplicate intent",
  strategy_not_suspended: "Strategy suspended",
  kill_switch_clear: "Kill switch not clear",
  reconciliation_healthy: "Reconciliation not healthy",
  max_positions: "Maximum positions reached",
  min_price: "Below minimum price",
  min_market_cap: "Below minimum market cap",
  daily_order_cap: "Daily order cap",
  us_listed_only: "Not US-listed",
  reduce_only_mode: "Reduce-only mode",
  event_risk: "Event risk (audit)",
  concentration: "Concentration (audit)",
  gap_risk: "Gap risk (audit)",
  not_submitted: "Not submitted",
  broker_rejected: "Rejected by broker",
  broker_uncertain: "Broker outcome uncertain",
  cancelled: "Cancelled",
  other: "Other reason",
  unknown: "Unknown reason",
};

export const DECISION_STAGE_LABEL: Record<DecisionStage, string> = {
  risk_engine: "Risk engine",
  researcher: "Researcher",
  pm: "PM",
  risk_auditor: "Risk auditor",
  executor_gate: "Executor gate",
  broker: "Broker",
};

export const DECISION_OUTCOME_LABEL: Record<DecisionOutcome, { label: string; tone: Tone }> = {
  proposed: { label: "Proposed", tone: "neutral" },
  approved: { label: "Approved", tone: "ok" },
  vetoed: { label: "Vetoed", tone: "caution" },
  blocked: { label: "Blocked", tone: "alert" },
  submitted: { label: "Submitted", tone: "caution" },
  filled: { label: "Filled", tone: "ok" },
  rejected: { label: "Rejected", tone: "alert" },
  cancelled: { label: "Cancelled", tone: "neutral" },
};

export const PM_RULING_LABEL: Record<"accept" | "override", string> = {
  accept: "Accepted",
  override: "Overridden",
};

export const SEAT_RUN_OUTCOME_LABEL: Record<SeatRunOutcome, { label: string; tone: Tone }> = {
  valid: { label: "Valid", tone: "ok" },
  valid_after_retry: { label: "Valid after retry", tone: "caution" },
  defaulted: { label: "Defaulted", tone: "caution" },
  unknown: { label: "Unknown", tone: "neutral" },
};
