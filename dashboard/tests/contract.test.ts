import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

import { ContractValidationError, parseManifest, parseSnapshot } from "@/lib/telemetry/contract";
import type { TelemetrySnapshot } from "@/lib/telemetry/types";

const fixture = (name: string) => readFileSync(join(process.cwd(), "contract", "fixtures", name), "utf8");
const syntheticText = fixture("synthetic.json");
const unavailableText = fixture("unavailable.json");

function clone(): TelemetrySnapshot {
  return JSON.parse(syntheticText) as TelemetrySnapshot;
}

type Mutable = Record<string, unknown>;

describe("frozen contract: valid fixtures", () => {
  it("accepts the synthetic fixture", () => {
    const snapshot = parseSnapshot(JSON.parse(syntheticText));
    expect(snapshot.mode).toBe("synthetic");
    expect(snapshot.governance.seats).toHaveLength(4);
  });

  it("accepts the unavailable (stub) fixture with nulls and empty collections", () => {
    const snapshot = parseSnapshot(JSON.parse(unavailableText));
    expect(snapshot.mode).toBe("stub");
    expect(snapshot.summary.equity).toBeNull();
    expect(snapshot.performance.history).toEqual([]);
    expect(snapshot.governance.fail_closed).toBe("unknown");
  });

  it("accepts nulls wherever the contract allows them", () => {
    const value = clone();
    value.summary.sharpe = null;
    value.performance.as_of = null;
    value.portfolio.positions = [
      { symbol: "AAPL", qty: 1, avg_price: null, current_price: 10, pnl: null, sector: null },
    ];
    expect(() => parseSnapshot(value)).not.toThrow();
  });

  it("accepts the manifest shape", () => {
    expect(
      parseManifest({
        schema_version: "1",
        snapshot: `snapshot.${"a".repeat(64)}.json`,
        sha256: "a".repeat(64),
        published_at: "2026-11-20T15:00:00Z",
      }),
    ).toMatchObject({ schema_version: "1" });
  });
});

describe("frozen contract: invalid snapshots are rejected", () => {
  const cases: Array<[string, (value: TelemetrySnapshot) => void]> = [
    ["unknown top-level field", (value) => ((value as unknown as Mutable).extra = 1)],
    ["unknown nested field", (value) => ((value.summary as unknown as Mutable).secret_note = "x")],
    ["missing required field", (value) => delete (value.summary as unknown as Mutable).cash],
    ["wrong schema version", (value) => ((value as unknown as Mutable).schema_version = "2")],
    ["invalid mode", (value) => ((value as unknown as Mutable).mode = "prod")],
    ["naive timestamp without offset", (value) => (value.published_at = "2026-11-20T15:00:00")],
    ["impossible timestamp (Feb 30)", (value) => (value.published_at = "2026-02-30T00:00:00Z")],
    ["session that is not a calendar date", (value) => (value.cycles[0]!.session = "2026-13-01")],
    ["session with impossible day", (value) => (value.performance.history[0]!.session = "2026-02-30")],
    ["duplicate seat", (value) => (value.governance.seats[1]!.seat = "researcher")],
    ["unknown veto code", (value) => (value.governance.vetoes[0]!.codes = ["free_text_reason" as never])],
    ["lowercase symbol", (value) => (value.portfolio.positions[0]!.symbol = "aapl")],
    ["gross scale above one", (value) => (value.governance.gross_scale = 1.5)],
    ["unknown sector", (value) => (value.portfolio.positions[0]!.sector = "Tech" as never)],
    ["negative drawdown", (value) => (value.performance.history[1]!.drawdown_pct = -0.1)],
    ["malformed cycle id", (value) => (value.cycles[0]!.cycle_id = "cycle-1")],
    ["fill rate over 100", (value) => (value.cycles[0]!.fill_rate_pct = 120)],
    ["attempts above bound", (value) => (value.governance.seats[0]!.attempts = 1_000_001)],
    ["non-integer attempts", (value) => (value.governance.seats[0]!.attempts = 1.5)],
    ["limitations not an array", (value) => ((value as unknown as Mutable).limitations = "partial_sources")],
    ["unknown stage", (value) => (value.cycles[0]!.stages[0]!.stage = "S9" as never)],
    ["unknown source state", (value) => (value.sources.ledger.state = "ok" as never)],
    ["unknown intent side", (value) => (value.cycles[0]!.intents[0]!.side = "hold" as never)],
    ["post-gate basis misspelled", (value) => (value.portfolio.target_allocations[0]!.basis = "holding" as never)],
    ["run history seats out of pipeline order", (value) => value.governance.run_history.cycles[0]!.seats.reverse()],
    ["run history session not a calendar date", (value) => (value.governance.run_history.daily[0]!.session = "2026-02-30")],
    ["decision session not a calendar date", (value) => (value.decisions.rows[0]!.session = "2026-13-01")],
    ["decision reason_code missing from reason_codes", (value) => (value.decisions.rows[1]!.reason_code = "liquidity")],
    ["unknown decision outcome", (value) => (value.decisions.rows[0]!.outcome = "pending" as never)],
    ["unknown decision stage", (value) => (value.decisions.rows[0]!.stage = "pm_review" as never)],
  ];

  it.each(cases)("rejects %s", (_name, mutate) => {
    const value = clone();
    mutate(value);
    expect(() => parseSnapshot(value)).toThrow(ContractValidationError);
  });

  it("rejects an empty governance seat list and a missing seat", () => {
    const missing = clone();
    missing.governance.seats = missing.governance.seats.slice(0, 3);
    expect(() => parseSnapshot(missing)).toThrow();
    const duplicated = clone();
    duplicated.governance.seats[3]!.seat = "pm";
    expect(() => parseSnapshot(duplicated)).toThrow(/exactly one status per seat/);
  });

  it("rejects non-finite numbers that JSON text can express (1e400 parses to Infinity)", () => {
    const text = syntheticText.replace('"equity": 103175.0', '"equity": 1e400');
    expect(text).not.toBe(syntheticText);
    expect(() => parseSnapshot(JSON.parse(text))).toThrow(ContractValidationError);
  });

  it("rejects extra fields inside arrays of records", () => {
    const value = clone();
    (value.performance.history[0] as unknown as Mutable).raw_reasoning = "free text";
    expect(() => parseSnapshot(value)).toThrow(ContractValidationError);
  });

  it("does not place the offending value in the error message", () => {
    const value = clone();
    value.portfolio.positions[0]!.symbol = "SECRET-VALUE-123";
    try {
      parseSnapshot(value);
      throw new Error("expected rejection");
    } catch (error) {
      expect(String(error)).not.toContain("SECRET-VALUE-123");
    }
  });
});

describe("frozen contract: invalid manifests are rejected", () => {
  const good = {
    schema_version: "1",
    snapshot: `snapshot.${"b".repeat(64)}.json`,
    sha256: "b".repeat(64),
    published_at: "2026-11-20T15:00:00Z",
  };

  it.each([
    ["extra field", { ...good, path: "/private" }],
    ["path traversal in snapshot name", { ...good, snapshot: "../snapshot.json" }],
    ["uppercase digest", { ...good, sha256: "B".repeat(64) }],
    ["short digest", { ...good, sha256: "b".repeat(63) }],
    ["invalid timestamp", { ...good, published_at: "2026-02-30T00:00:00Z" }],
    ["missing field", { schema_version: "1", snapshot: good.snapshot, sha256: good.sha256 }],
  ])("rejects manifest with %s", (_name, value) => {
    expect(() => parseManifest(value)).toThrow(ContractValidationError);
  });
});
