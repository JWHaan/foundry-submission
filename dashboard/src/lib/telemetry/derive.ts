// Pure derivations over the validated snapshot. Nothing here invents a metric: every value is either
// copied from the snapshot or arithmetic over observed rows, and unknown inputs stay null.

import {
  DECISION_OUTCOMES,
  DECISION_REASONS,
  SEAT_NAMES,
  type DailyCredits,
  type Decision,
  type DecisionOutcome,
  type DecisionReason,
  type DecisionStage,
  type EquityPoint,
  type Position,
  type SeatName,
  type SeatStatus,
  type TelemetrySnapshot,
} from "./types";
import { latestTimestamp } from "./freshness";

export const UNKNOWN_SECTOR = "Unknown" as const;

export interface PositionRow extends Position {
  /** qty * current_price, derived from observed values. */
  market_value: number;
}

export function toPositionRows(positions: readonly Position[]): PositionRow[] {
  return positions.map((position) => ({ ...position, market_value: position.qty * position.current_price }));
}

export type PositionSortKey = "symbol" | "qty" | "avg_price" | "current_price" | "market_value" | "pnl" | "sector";

/** Case-insensitive match on symbol or sector. An unclassified position matches "unknown". */
export function filterPositions<T extends PositionRow>(rows: readonly T[], query: string): T[] {
  const needle = query.trim().toLowerCase();
  if (needle === "") return [...rows];
  return rows.filter((row) => {
    const sector = (row.sector ?? UNKNOWN_SECTOR).toLowerCase();
    return row.symbol.toLowerCase().includes(needle) || sector.includes(needle);
  });
}

/** Sorts by key; null values always sort last regardless of direction. */
export function sortPositions<T extends PositionRow>(rows: readonly T[], key: PositionSortKey, direction: "asc" | "desc"): T[] {
  const sign = direction === "asc" ? 1 : -1;
  const valueOf = (row: T): string | number | null => {
    switch (key) {
      case "symbol":
        return row.symbol;
      case "sector":
        return row.sector;
      case "qty":
        return row.qty;
      case "avg_price":
        return row.avg_price;
      case "current_price":
        return row.current_price;
      case "market_value":
        return row.market_value;
      case "pnl":
        return row.pnl;
    }
  };
  return [...rows].sort((left, right) => {
    const a = valueOf(left);
    const b = valueOf(right);
    if (a === null && b === null) return left.symbol.localeCompare(right.symbol);
    if (a === null) return 1;
    if (b === null) return -1;
    if (typeof a === "string" && typeof b === "string") return sign * a.localeCompare(b);
    return sign * ((a as number) - (b as number));
  });
}

export interface SectorRow {
  sector: string;
  isUnknown: boolean;
  count: number;
  grossValue: number;
  /** Share of observed gross market value (|qty x price|), in percent; null when total is zero. */
  sharePct: number | null;
}

/**
 * Sector breakdown across observed positions. Positions without a published sector are grouped in
 * an explicit Unknown bucket so coverage gaps are visible. Shares are of gross market value, not of
 * equity.
 */
export function sectorBreakdown(rows: readonly PositionRow[]): { rows: SectorRow[]; classified: number; total: number } {
  const buckets = new Map<string, { count: number; grossValue: number; isUnknown: boolean }>();
  let totalGross = 0;
  let classified = 0;
  for (const row of rows) {
    const isUnknown = row.sector === null;
    const key = row.sector ?? UNKNOWN_SECTOR;
    if (!isUnknown) classified += 1;
    const gross = Math.abs(row.market_value);
    totalGross += gross;
    const bucket = buckets.get(key) ?? { count: 0, grossValue: 0, isUnknown };
    bucket.count += 1;
    bucket.grossValue += gross;
    buckets.set(key, bucket);
  }
  const result: SectorRow[] = [...buckets.entries()].map(([sector, bucket]) => ({
    sector,
    isUnknown: bucket.isUnknown,
    count: bucket.count,
    grossValue: bucket.grossValue,
    sharePct: totalGross > 0 ? (bucket.grossValue / totalGross) * 100 : null,
  }));
  result.sort((a, b) => Number(a.isUnknown) - Number(b.isUnknown) || (b.grossValue - a.grossValue) || a.sector.localeCompare(b.sector));
  return { rows: result, classified, total: rows.length };
}

/** Number of daily NAV changes available for the Sharpe ratio (history length minus one). */
export function dailyNavObservations(history: readonly EquityPoint[]): number {
  return Math.max(0, history.length - 1);
}

export interface ChartRow {
  session: string;
  nav: number | null;
  spy: number | null;
  drawdown: number | null;
  equity: number;
}

/** Ascending-by-session rows for charts. Gaps stay null; nothing is interpolated. */
export function chartRows(history: readonly EquityPoint[]): ChartRow[] {
  return [...history]
    .sort((a, b) => (a.session < b.session ? -1 : a.session > b.session ? 1 : 0))
    .map((point) => ({
      session: point.session,
      nav: point.return_pct,
      spy: point.benchmark_return_pct,
      drawdown: point.drawdown_pct,
      equity: point.equity,
    }));
}

export function hasSeries(values: ReadonlyArray<number | null>): boolean {
  return values.some((value) => value !== null);
}

/** Seats in canonical display order. Assumes validated input (exactly one status per seat). */
export function seatsInOrder(seats: readonly SeatStatus[]): SeatStatus[] {
  return SEAT_NAMES.map((name: SeatName) => seats.find((seat) => seat.seat === name)).filter(
    (seat): seat is SeatStatus => seat !== undefined,
  );
}

/** Section timestamp used for the cycles view: newest cycle observation, else the summary timestamp. */
export function cyclesSectionTimestamp(snapshot: TelemetrySnapshot): string | null {
  return latestTimestamp([...snapshot.cycles.map((cycle) => cycle.observed_at), snapshot.summary.last_cycle_timestamp]);
}

export interface FillRateView {
  pct: number | null;
  reason: "not_published" | "no_intents" | null;
}

/** Cycle fill rate exactly as published; the reason explains a missing value without guessing. */
export function fillRateView(cycle: { fill_rate_pct: number | null; intents: readonly unknown[] }): FillRateView {
  if (cycle.fill_rate_pct !== null) return { pct: cycle.fill_rate_pct, reason: null };
  return { pct: null, reason: cycle.intents.length === 0 ? "no_intents" : "not_published" };
}

/** Newest session first. Rows without a session sort last; equal sessions keep the published order. */
export function sortDecisionsNewestFirst(rows: readonly Decision[]): Decision[] {
  return [...rows].sort((a, b) => {
    if (a.session === b.session) return 0;
    if (a.session === null) return 1;
    if (b.session === null) return -1;
    return a.session < b.session ? 1 : -1;
  });
}

export interface DecisionFilter {
  outcome: DecisionOutcome | "all";
  stage: DecisionStage | "all";
  /** Case-insensitive substring match on the symbol. */
  symbol: string;
}

export function filterDecisions(rows: readonly Decision[], filter: DecisionFilter): Decision[] {
  const needle = filter.symbol.trim().toUpperCase();
  return rows.filter(
    (row) =>
      (filter.outcome === "all" || row.outcome === filter.outcome) &&
      (filter.stage === "all" || row.stage === filter.stage) &&
      (needle === "" || row.symbol.includes(needle)),
  );
}

/** Row count for every closed outcome, zero when absent. */
export function countDecisionsByOutcome(rows: readonly Decision[]): Record<DecisionOutcome, number> {
  const counts = Object.fromEntries(DECISION_OUTCOMES.map((outcome) => [outcome, 0])) as Record<DecisionOutcome, number>;
  for (const row of rows) counts[row.outcome] += 1;
  return counts;
}

/** Primary reason code counts, highest first; ties keep the closed vocabulary order. Rows without a reason are excluded. */
export function countDecisionsByReason(rows: readonly Decision[]): Array<{ reason: DecisionReason; count: number }> {
  const counts = new Map<DecisionReason, number>();
  for (const row of rows) {
    if (row.reason_code === null) continue;
    counts.set(row.reason_code, (counts.get(row.reason_code) ?? 0) + 1);
  }
  const order = new Map(DECISION_REASONS.map((reason, index) => [reason, index]));
  return [...counts.entries()]
    .map(([reason, count]) => ({ reason, count }))
    .sort((a, b) => b.count - a.count || (order.get(a.reason) ?? 0) - (order.get(b.reason) ?? 0));
}

export interface CreditsRow {
  session: string;
  cycles: number;
  total: number | null;
  researcher: number | null;
  pm: number | null;
  risk_auditor: number | null;
  executor: number | null;
}

/** Oldest session first, as the chart reads left to right. Null credits stay null (a gap, never zero). */
export function creditsChartRows(daily: readonly DailyCredits[]): CreditsRow[] {
  return [...daily]
    .sort((a, b) => (a.session < b.session ? -1 : a.session > b.session ? 1 : 0))
    .map((day) => ({
      session: day.session,
      cycles: day.cycles,
      total: day.credits,
      researcher: day.researcher,
      pm: day.pm,
      risk_auditor: day.risk_auditor,
      executor: day.executor,
    }));
}

/** Seat totals in pipeline order; the publisher provides exactly one per seat. */
export function seatTotalsInOrder<T extends { seat: SeatName }>(totals: readonly T[]): T[] {
  return SEAT_NAMES.map((name) => totals.find((total) => total.seat === name)).filter(
    (total): total is T => total !== undefined,
  );
}
