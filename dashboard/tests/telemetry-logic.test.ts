import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import { describeConnection } from "@/lib/telemetry/connection";
import { classifyAge, FUTURE_TOLERANCE_MS, latestTimestamp, STALE_AFTER_MS } from "@/lib/telemetry/freshness";
import {
  chartRows,
  cyclesSectionTimestamp,
  dailyNavObservations,
  fillRateView,
  filterPositions,
  sectorBreakdown,
  seatsInOrder,
  sortPositions,
  toPositionRows,
} from "@/lib/telemetry/derive";
import {
  formatAge,
  formatCurrency,
  formatPercent,
  formatPoints,
  formatSlippage,
  formatTimestamp,
  NOT_AVAILABLE,
} from "@/lib/telemetry/format";
import type { TelemetrySnapshot } from "@/lib/telemetry/types";

const NOW = Date.parse("2026-11-20T15:00:00Z");
const iso = (ms: number) => new Date(ms).toISOString();

const snapshot = JSON.parse(
  readFileSync(join(process.cwd(), "contract", "fixtures", "synthetic.json"), "utf8"),
) as TelemetrySnapshot;

describe("data age (source timestamps)", () => {
  it("is fresh exactly at the five-minute boundary and stale one millisecond later", () => {
    expect(classifyAge(iso(NOW - STALE_AFTER_MS), NOW)).toEqual({ state: "fresh", ageMs: STALE_AFTER_MS, reason: null });
    expect(classifyAge(iso(NOW - STALE_AFTER_MS - 1), NOW).state).toBe("stale");
  });

  it("treats missing, unparseable and far-future timestamps as unknown, never fresh", () => {
    expect(classifyAge(null, NOW)).toEqual({ state: "unknown", ageMs: null, reason: "missing" });
    expect(classifyAge(undefined, NOW).reason).toBe("missing");
    expect(classifyAge("not-a-time", NOW)).toMatchObject({ state: "unknown", reason: "unparseable" });
    expect(classifyAge(iso(NOW + FUTURE_TOLERANCE_MS + 1_000), NOW)).toMatchObject({ state: "unknown", reason: "future" });
  });

  it("allows small clock skew into the future as fresh with zero age", () => {
    expect(classifyAge(iso(NOW + 30_000), NOW)).toEqual({ state: "fresh", ageMs: 0, reason: null });
  });

  it("uses the timestamp it is given; republished old data stays stale", () => {
    const oldSource = iso(NOW - 10 * 60_000);
    // published_at would be "now" for a republish; the age must still come from the source value.
    expect(classifyAge(oldSource, NOW).state).toBe("stale");
  });

  it("picks the latest valid timestamp across cycles and summary", () => {
    expect(latestTimestamp([null, "bad", "2026-11-20T14:00:00Z", "2026-11-20T14:30:00Z"])).toBe("2026-11-20T14:30:00Z");
    expect(latestTimestamp([null, undefined])).toBeNull();
    expect(cyclesSectionTimestamp(snapshot)).toBe("2026-11-20T15:00:00Z");
  });
});

describe("formatting never invents values", () => {
  it("renders null as Not available rather than zero", () => {
    expect(formatCurrency(null)).toBe(NOT_AVAILABLE);
    expect(formatPercent(null, { signed: true })).toBe(NOT_AVAILABLE);
    expect(formatPoints(null)).toBe(NOT_AVAILABLE);
    expect(formatAge(null)).toBe(NOT_AVAILABLE);
    expect(formatTimestamp(null)).toBe(NOT_AVAILABLE);
    expect(formatSlippage(null).text).toBe(NOT_AVAILABLE);
  });

  it("uses percentage points and signs as expected", () => {
    expect(formatPercent(3.175, { signed: true })).toBe("+3.18%");
    expect(formatPercent(-0.5, { signed: true, digits: 1 })).toBe("-0.5%");
    expect(formatPoints(0.3616)).toBe("0.36 pp");
  });

  it("treats positive slippage as adverse and negative as favourable", () => {
    expect(formatSlippage(1.6)).toEqual({ text: "+1.6 bps", direction: "adverse" });
    expect(formatSlippage(-2.25)).toEqual({ text: "-2.25 bps", direction: "favourable" });
    expect(formatSlippage(0)).toEqual({ text: "0 bps", direction: "flat" });
  });

  it("formats timestamps in UTC deterministically", () => {
    expect(formatTimestamp("2026-11-20T15:00:00Z")).toBe("2026-11-20 15:00:00 UTC");
    expect(formatTimestamp("2026-11-20T10:00:00-05:00")).toBe("2026-11-20 15:00:00 UTC");
  });

  it("formats ages compactly", () => {
    expect(formatAge(45_000)).toBe("45s");
    expect(formatAge(5 * 60_000 - 1_000)).toBe("4m 59s");
    expect(formatAge(3_720_000)).toBe("1h 02m");
  });
});

describe("derived portfolio data", () => {
  const rows = toPositionRows([
    { symbol: "AAPL", qty: 40, avg_price: null, current_price: 215, pnl: null, sector: "Information Technology" },
    { symbol: "XOM", qty: -20, avg_price: 119, current_price: 116, pnl: 60, sector: "Energy" },
    { symbol: "ZZZ", qty: 10, avg_price: null, current_price: 5, pnl: null, sector: null },
  ]);

  it("filters by symbol or sector, and matches the unknown bucket", () => {
    expect(filterPositions(rows, "xom").map((row) => row.symbol)).toEqual(["XOM"]);
    expect(filterPositions(rows, "information").map((row) => row.symbol)).toEqual(["AAPL"]);
    expect(filterPositions(rows, "unknown").map((row) => row.symbol)).toEqual(["ZZZ"]);
    expect(filterPositions(rows, "   ")).toHaveLength(3);
  });

  it("sorts with nulls last in either direction", () => {
    expect(sortPositions(rows, "pnl", "asc").map((row) => row.symbol)).toEqual(["XOM", "AAPL", "ZZZ"]);
    expect(sortPositions(rows, "pnl", "desc").map((row) => row.symbol)).toEqual(["XOM", "AAPL", "ZZZ"]);
    expect(sortPositions(rows, "qty", "asc").map((row) => row.symbol)).toEqual(["XOM", "ZZZ", "AAPL"]);
  });

  it("computes sector shares of gross market value with an explicit unknown bucket", () => {
    const breakdown = sectorBreakdown(rows);
    expect(breakdown.classified).toBe(2);
    expect(breakdown.total).toBe(3);
    const unknown = breakdown.rows.find((row) => row.isUnknown);
    expect(unknown).toMatchObject({ sector: "Unknown", count: 1 });
    const total = breakdown.rows.reduce((sum, row) => sum + (row.sharePct ?? 0), 0);
    expect(total).toBeCloseTo(100, 6);
    expect(breakdown.rows[breakdown.rows.length - 1]?.isUnknown).toBe(true);
  });

  it("returns null shares when there is no observed value", () => {
    const empty = sectorBreakdown(toPositionRows([{ symbol: "A", qty: 0, avg_price: null, current_price: 0, pnl: null, sector: null }]));
    expect(empty.rows[0]?.sharePct).toBeNull();
  });
});

describe("derived performance data", () => {
  it("counts daily NAV observations and never returns a negative count", () => {
    expect(dailyNavObservations(snapshot.performance.history)).toBe(snapshot.performance.history.length - 1);
    expect(dailyNavObservations([])).toBe(0);
  });

  it("orders chart rows by session and keeps gaps as null", () => {
    const shuffled = [...snapshot.performance.history].reverse();
    const rows = chartRows(shuffled);
    expect(rows[0]?.session).toBe("2026-10-22");
    expect(rows[rows.length - 1]?.session).toBe("2026-11-20");
    expect(chartRows([{ ...snapshot.performance.history[0]!, benchmark_return_pct: null }])[0]?.spy).toBeNull();
  });
});

describe("cycle fill rate", () => {
  it("reports reasons instead of guessing", () => {
    expect(fillRateView({ fill_rate_pct: 100, intents: [] })).toEqual({ pct: 100, reason: null });
    expect(fillRateView({ fill_rate_pct: null, intents: [] })).toEqual({ pct: null, reason: "no_intents" });
    expect(fillRateView({ fill_rate_pct: null, intents: [{}] })).toEqual({ pct: null, reason: "not_published" });
  });
});

describe("seat ordering", () => {
  it("returns the four named seats in canonical order", () => {
    const shuffled = [...snapshot.governance.seats].reverse();
    expect(seatsInOrder(shuffled).map((seat) => seat.seat)).toEqual(["researcher", "pm", "risk_auditor", "executor"]);
  });
});

describe("connection state", () => {
  it("keeps the last good data visible while flagging the connection error", () => {
    expect(describeConnection({ hasData: true, isLoading: false, errorCode: "source_timeout" })).toEqual({
      kind: "error_with_last_good",
      code: "source_timeout",
    });
    expect(describeConnection({ hasData: false, isLoading: false, errorCode: "not_configured" })).toEqual({
      kind: "error_no_data",
      code: "not_configured",
    });
    expect(describeConnection({ hasData: false, isLoading: true, errorCode: null })).toEqual({ kind: "connecting" });
    expect(describeConnection({ hasData: true, isLoading: false, errorCode: null })).toEqual({ kind: "connected" });
  });
});
