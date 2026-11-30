// TypeScript mirror of src/foundry/telemetry/models.py (frozen contract, schema_version "1").
// Field names, nullability and closed vocabularies match the Python models exactly; the
// runtime validator in ./contract.ts enforces the same rules. Keep this file client-safe
// (no Node or server imports).

export const SCHEMA_VERSION = "1" as const;

export type SeatName = "researcher" | "pm" | "risk_auditor" | "executor";
export const SEAT_NAMES: readonly SeatName[] = ["researcher", "pm", "risk_auditor", "executor"];

export type SourceState = "available" | "missing" | "empty" | "invalid" | "busy";
export type Health = "valid" | "valid_after_retry" | "defaulted" | "timed-out" | "stale" | "pending" | "unknown";

export type Limitation =
  | "benchmark_unavailable"
  | "cost_basis_unavailable"
  | "pnl_unavailable"
  | "sector_unavailable"
  | "latency_unavailable"
  | "insufficient_nav_history"
  | "targets_unavailable"
  | "partial_sources"
  | "run_mismatch"
  | "nav_change_not_flow_adjusted"
  | "execution_metrics_unavailable"
  | "vetoes_truncated"
  | "trades_incomplete"
  | "fees_unattributed"
  | "realized_pnl_incomplete"
  | "decisions_incomplete"
  | "decisions_truncated"
  | "run_history_incomplete";

export type VetoReason =
  | "earnings_event"
  | "guidance_change"
  | "corporate_action"
  | "trading_halt"
  | "legal_regulatory"
  | "fraud_or_accounting"
  | "analyst_downgrade_cluster"
  | "sentiment_shock"
  | "unusual_options_activity"
  | "abnormal_flow"
  | "liquidity"
  | "squeeze_risk"
  | "stale_or_missing_data"
  | "other"
  | "unknown";

/** Closed decision-log reason vocabulary: veto codes, gate block reasons, RiskEngine checks,
 * Risk Auditor codes and execution outcomes. Mirrors models.DecisionReason. */
export const DECISION_REASONS = [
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
  "auditor_reject",
  "coerced_reject",
  "engine_block",
  "kill_switch",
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
  "event_risk",
  "concentration",
  "gap_risk",
  "not_submitted",
  "broker_rejected",
  "broker_uncertain",
  "cancelled",
  "other",
  "unknown",
] as const;
export type DecisionReason = (typeof DECISION_REASONS)[number];

export const DECISION_STAGES = ["risk_engine", "researcher", "pm", "risk_auditor", "executor_gate", "broker"] as const;
export type DecisionStage = (typeof DECISION_STAGES)[number];

export const DECISION_OUTCOMES = [
  "proposed",
  "approved",
  "vetoed",
  "blocked",
  "submitted",
  "filled",
  "rejected",
  "cancelled",
] as const;
export type DecisionOutcome = (typeof DECISION_OUTCOMES)[number];

export const SECTORS = [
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
] as const;
export type Sector = (typeof SECTORS)[number];

export type Degradation = "normal" | "scaled" | "entries_frozen" | "reduce_only" | "paused" | "unknown";
export type FailClosed = "blocked" | "clear" | "unknown";
export type Reconciliation = "clean" | "break" | "unknown";
export type SnapshotMode = "live" | "stub" | "synthetic";

export type StageName = "guard" | "S1" | "S2" | "S3" | "S4" | "S5" | "S6" | "wait_open" | "S7" | "S8";
export type StageStatusValue = "started" | "done" | "failed" | "unknown";
export type IntentStatusValue =
  | "planned"
  | "approved"
  | "submitted"
  | "partial"
  | "filled"
  | "cancelled"
  | "rejected"
  | "blocked"
  | "uncertain"
  | "unknown";
export type BlockReason = "gate_blocked" | "broker_rejected" | "not_submitted" | "unknown";
export type CycleStatus = "running" | "completed" | "stopped" | "unknown";
export type StopReason =
  | "budget"
  | "data_quality"
  | "stale_data"
  | "kill_switch"
  | "late_start"
  | "pm_pause"
  | "price_collar"
  | "recon_break"
  | "risk_block"
  | "stage_incomplete"
  | "stage_error"
  | "suspended"
  | "no_executor"
  | "other";

export interface Source {
  state: SourceState;
  observed_at: string | null;
}

export interface Sources {
  ledger: Source;
  artifacts: Source;
  cycles: Source;
  controls: Source;
  /** Host job log, data preparation, strategy lifecycle and end-of-day reports. */
  operations: Source;
}

export interface Summary {
  equity: number | null;
  cash: number | null;
  /** Cumulative NAV change since the first NAV point, in percentage points. Not money-weighted. */
  return_pct: number | null;
  /** Benchmark (SPY) cumulative return over the same window, in percentage points. */
  benchmark_return_pct: number | null;
  /** Maximum peak-to-trough NAV drawdown, in percentage points (non-negative). */
  max_drawdown: number | null;
  /** Annualised Sharpe of daily NAV changes (252 sessions, zero risk-free, min 20 observations). */
  sharpe: number | null;
  last_cycle_timestamp: string | null;
  /** Average-cost unrealised P&L of open positions; null unless every position's cost is explained by recorded fills. */
  unrealized_pnl: number | null;
  /** Average-cost P&L realised by closing fills; null when any closing fill cannot be costed. */
  realized_pnl: number | null;
  /** Total recorded broker fees; null when none were recorded. */
  fees: number | null;
  /** realized + unrealized - fees; null unless all three are known. */
  net_pnl: number | null;
}

export interface EquityPoint {
  session: string;
  equity: number;
  /** Cumulative NAV change in percentage points. */
  return_pct: number | null;
  benchmark_return_pct: number | null;
  /** Drawdown from the running peak, in percentage points (non-negative). */
  drawdown_pct: number | null;
}

export interface Performance {
  as_of: string | null;
  history: EquityPoint[];
  return_basis: "nav_change";
  sharpe_basis: "daily_nav_change_252_zero_rf_min_20";
}

export interface Position {
  symbol: string;
  /** Signed quantity: negative means short. */
  qty: number;
  avg_price: number | null;
  current_price: number;
  pnl: number | null;
  sector: Sector | null;
}

export interface TargetAllocation {
  symbol: string;
  target_qty: number;
  /** Percentage points of equity (planned), not holdings. */
  allocation_pct: number | null;
  basis: "post_gate";
  cycle_id: string;
}

export interface Portfolio {
  as_of: string | null;
  positions: Position[];
  target_allocations: TargetAllocation[];
  gross_exposure_pct: number | null;
  net_exposure_pct: number | null;
}

export interface SeatStatus {
  seat: SeatName;
  health: Health;
  observed_at: string | null;
  credits: number | null;
  attempts: number | null;
  latency_ms: number | null;
}

export interface VetoEvent {
  cycle_id: string;
  symbol: string;
  codes: VetoReason[];
  observed_at: string;
}

export interface Governance {
  as_of: string | null;
  seats: SeatStatus[];
  degradation: Degradation;
  gross_scale: number | null;
  entries_frozen: boolean | null;
  raw_veto_count: number | null;
  effective_veto_count: number | null;
  vetoes: VetoEvent[];
  kill_switch_active: boolean | null;
  fail_closed: FailClosed;
  reconciliation: Reconciliation;
  run_history: RunHistory;
}

export type SeatRunOutcome = "valid" | "valid_after_retry" | "defaulted" | "unknown";

export interface SeatRun {
  seat: SeatName;
  /** Null when the seat produced no artifact in this cycle. */
  outcome: SeatRunOutcome | null;
  attempts: number | null;
  credits: number | null;
  /** Seconds since the previous seat's artifact in the same cycle; null when not well defined. */
  elapsed_s: number | null;
  observed_at: string | null;
}

export interface CycleRunHistory {
  cycle_id: string;
  session: string;
  /** Exactly four, in pipeline order: researcher, pm, risk_auditor, executor. */
  seats: SeatRun[];
  credits: number | null;
}

export interface DailyCredits {
  session: string;
  cycles: number;
  credits: number | null;
  researcher: number | null;
  pm: number | null;
  risk_auditor: number | null;
  executor: number | null;
}

export interface SeatTotals {
  seat: SeatName;
  runs: number;
  credits: number | null;
  attempts: number | null;
  defaulted: number;
}

export interface RunHistory {
  as_of: string | null;
  /** Newest first, at most 30 cycles. */
  cycles: CycleRunHistory[];
  /** Oldest session first, at most 90 days. */
  daily: DailyCredits[];
  seats: SeatTotals[];
}

export interface StageStatus {
  stage: StageName;
  status: StageStatusValue;
  observed_at: string;
}

export interface IntentStatus {
  intent_id: string;
  symbol: string;
  side: "buy" | "sell";
  status: IntentStatusValue;
  requested_qty: number;
  filled_qty: number | null;
  /** Reference-price slippage in basis points. Positive is adverse. */
  slippage_bps: number | null;
  block_reason: BlockReason | null;
}

export interface Cycle {
  cycle_id: string;
  session: string;
  status: CycleStatus;
  stop_reason: StopReason | null;
  observed_at: string;
  stages: StageStatus[];
  intents: IntentStatus[];
  /** Cumulative-fill-safe fill rate, 0..100. */
  fill_rate_pct: number | null;
  /** Reference-price slippage in basis points. Positive is adverse. */
  slippage_bps: number | null;
}

export type TradeKind = "strategy" | "verification";

/** One broker order's cumulative fill. IDs are opaque hashes; broker order numbers are never published. */
export interface Trade {
  trade_id: string;
  cycle_id: string;
  session: string;
  observed_at: string | null;
  /** "verification" marks pipeline test orders (Spike runs), not strategy trades. */
  kind: TradeKind;
  symbol: string;
  side: "buy" | "sell";
  qty: number;
  avg_price: number;
  notional: number;
  /** Recorded broker fee allocated to this order by notional; null when none is recorded. */
  fee: number | null;
  /** Reference-price slippage in basis points. Positive is adverse. */
  slippage_bps: number | null;
  /** Average-cost P&L realised by the closing part of this order; null for openings or unknown cost. */
  realized_pnl: number | null;
}

/** One symbol decision in one cycle. Reasons are closed codes; no prose is published. */
export interface Decision {
  cycle_id: string;
  session: string | null;
  symbol: string;
  side: "buy" | "sell" | null;
  /** The stage that decided the outcome; null while a proposal has no decision yet. */
  stage: DecisionStage | null;
  outcome: DecisionOutcome;
  reason_code: DecisionReason | null;
  reason_codes: DecisionReason[];
  pm_ruling: "accept" | "override" | null;
  requested_qty: number | null;
  filled_qty: number | null;
}

export interface Decisions {
  as_of: string | null;
  /** Newest cycle first, at most 2000 rows. */
  rows: Decision[];
}

export type StrategyStatusName =
  | "CANDIDATE"
  | "REJECTED"
  | "APPROVED"
  | "FROZEN"
  | "PAPER_TRADING"
  | "ACTIVE"
  | "WATCH"
  | "SUSPENDED"
  | "RESEARCH_REQUIRED"
  | "RETIRED";

export type JobName = "prepare" | "cycle" | "eod" | "backup" | "preflight" | "rehearsal";
export type JobOutcome = "running" | "ok" | "skipped" | "stopped" | "failed" | "unknown";

export interface JobRun {
  job: JobName;
  started_at: string;
  finished_at: string | null;
  outcome: JobOutcome;
  exit_code: number | null;
}

export type PrepIssue = "quality_failures" | "stale_data" | "fetch_error" | "incomplete" | "other";

export interface DataPreparation {
  session: string;
  prepared_at: string | null;
  quality_ok: boolean;
  eligible_count: number | null;
  total_members: number | null;
  excluded_count: number | null;
  issue: PrepIssue | null;
}

export type TransitionCause =
  | "owner_approval"
  | "drawdown"
  | "drawdown_recovery"
  | "reconciliation_break"
  | "kill_switch"
  | "other";

export interface StrategyTransitionEvent {
  from_status: StrategyStatusName;
  to_status: StrategyStatusName;
  occurred_at: string;
  cause: TransitionCause;
}

export interface EndOfDayReport {
  session: string;
  generated_at: string | null;
  nav: number;
  daily_return_pct: number | null;
  drawdown_pct: number;
  strategy_status: StrategyStatusName;
  reconciliation: Reconciliation;
  fills: number;
  fees: number;
}

export interface Operations {
  as_of: string | null;
  strategy_status: StrategyStatusName | null;
  /** Newest first. */
  transitions: StrategyTransitionEvent[];
  /** Newest session first. */
  data_preparations: DataPreparation[];
  /** Newest first. */
  jobs: JobRun[];
  /** Newest session first. */
  end_of_day: EndOfDayReport[];
}

export interface TelemetrySnapshot {
  schema_version: typeof SCHEMA_VERSION;
  published_at: string;
  mode: SnapshotMode;
  sources: Sources;
  limitations: Limitation[];
  summary: Summary;
  performance: Performance;
  portfolio: Portfolio;
  governance: Governance;
  cycles: Cycle[];
  /** Newest first, at most 2000 orders. */
  trades: Trade[];
  decisions: Decisions;
  operations: Operations;
}

export interface Manifest {
  schema_version: typeof SCHEMA_VERSION;
  /** Exactly `snapshot.<sha256>.json`. */
  snapshot: string;
  /** SHA-256 of the exact snapshot bytes. */
  sha256: string;
  published_at: string;
}

/** Successful dashboard API payload. Contains no paths, credentials or source metadata beyond the snapshot. */
export interface TelemetryApiSuccess {
  ok: true;
  delivery: "local" | "azure" | "sample";
  snapshot: TelemetrySnapshot;
}

export type TelemetryErrorCode =
  | "not_configured"
  | "config_invalid"
  | "source_unavailable"
  | "source_timeout"
  | "too_large"
  | "manifest_invalid"
  | "snapshot_missing"
  | "hash_mismatch"
  | "snapshot_invalid"
  | "metadata_mismatch";

export interface TelemetryApiFailure {
  ok: false;
  error: "telemetry_unavailable";
  code: TelemetryErrorCode;
}

export type TelemetryApiResponse = TelemetryApiSuccess | TelemetryApiFailure;

export const MAX_MANIFEST_BYTES = 4 * 1024;
export const MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024;
