// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { TelemetrySnapshot } from "@/lib/telemetry/types";

const telemetry = vi.hoisted(() => ({ state: null as unknown }));

vi.mock("@/components/dashboard/telemetry-provider", () => ({
  useTelemetry: () => telemetry.state,
}));

import { AgeBadge } from "@/components/dashboard/primitives";
import { CyclesView } from "@/components/views/cycles-view";
import { GovernanceView } from "@/components/views/governance-view";
import { PerformanceView } from "@/components/views/performance-view";
import { PortfolioView } from "@/components/views/portfolio-view";
import { OperationsView, jobDuration } from "@/components/views/operations-view";
import { TradesView, tradeTotals } from "@/components/views/trades-view";
import { DecisionsView } from "@/components/views/decisions-view";
import {
  countDecisionsByOutcome,
  countDecisionsByReason,
  creditsChartRows,
  filterDecisions,
} from "@/lib/telemetry/derive";

const base = JSON.parse(
  readFileSync(join(process.cwd(), "contract", "fixtures", "synthetic.json"), "utf8"),
) as TelemetrySnapshot;

const unavailable = JSON.parse(
  readFileSync(join(process.cwd(), "contract", "fixtures", "unavailable.json"), "utf8"),
) as TelemetrySnapshot;

function withSnapshot(snapshot: TelemetrySnapshot | null, extra: Record<string, unknown> = {}) {
  telemetry.state = {
    snapshot,
    delivery: snapshot ? "sample" : null,
    lastSuccessAt: null,
    isLoading: false,
    errorCode: null,
    connection: { kind: "connected" },
    refresh: () => undefined,
    ...extra,
  };
}

function clone(): TelemetrySnapshot {
  return structuredClone(base);
}

beforeEach(() => {
  // Charts and reduced-motion detection read matchMedia, which jsdom does not provide.
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
      addListener: () => undefined,
      removeListener: () => undefined,
      dispatchEvent: () => false,
    }),
  });
});

afterEach(() => {
  cleanup();
  telemetry.state = null;
});

describe("data age badge", () => {
  it("marks source data older than five minutes as stale", () => {
    const sixMinutesAgo = new Date(Date.now() - 6 * 60_000).toISOString();
    withSnapshot(clone());
    render(<AgeBadge label="Section" timestamp={sixMinutesAgo} />);
    expect(screen.getByText("stale over 5 min")).toBeTruthy();
  });

  it("shows invalid future timestamps as unknown, not fresh", () => {
    const future = new Date(Date.now() + 10 * 60_000).toISOString();
    render(<AgeBadge label="Section" timestamp={future} />);
    expect(screen.getByText("invalid: timestamp in future")).toBeTruthy();
    expect(screen.queryByText("fresh")).toBeNull();
  });

  it("shows a missing timestamp as unknown", () => {
    render(<AgeBadge label="Section" timestamp={null} />);
    expect(screen.getByText("unknown")).toBeTruthy();
  });
});

describe("portfolio view", () => {
  it("keeps post-gate targets visibly separate from holdings", () => {
    withSnapshot(clone());
    render(<PortfolioView />);
    expect(screen.getByRole("heading", { name: "Post-gate planned targets" })).toBeTruthy();
    expect(screen.getByText("Planned, not holdings")).toBeTruthy();
  });

  it("shows Not available for missing cost basis and P&L, and an Unknown sector bucket", () => {
    const value = clone();
    value.portfolio.positions[0] = { ...value.portfolio.positions[0]!, avg_price: null, pnl: null, sector: null };
    withSnapshot(value);
    render(<PortfolioView />);
    expect(screen.getAllByText("Not available").length).toBeGreaterThan(0);
    expect(screen.getByText("Unknown (no published sector)")).toBeTruthy();
  });

  it("filters holdings by symbol through the search field", () => {
    withSnapshot(clone());
    render(<PortfolioView />);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search positions by symbol or sector" }), {
      target: { value: "xom" },
    });
    const holdings = screen.getByRole("region", { name: /Holdings table/ });
    expect(within(holdings).getByText("XOM")).toBeTruthy();
    expect(within(holdings).queryByText("AAPL")).toBeNull();
  });

  it("toggles sort direction through aria-sort on column headers", () => {
    withSnapshot(clone());
    render(<PortfolioView />);
    const quantity = screen.getByRole("columnheader", { name: /Quantity/ });
    expect(quantity.getAttribute("aria-sort")).toBe("none");
    fireEvent.click(within(quantity).getByRole("button"));
    expect(quantity.getAttribute("aria-sort")).toBe("descending");
    fireEvent.click(within(quantity).getByRole("button"));
    expect(quantity.getAttribute("aria-sort")).toBe("ascending");
  });

  it("shows an explicit empty state rather than inferring holdings from targets", () => {
    const value = clone();
    value.portfolio.positions = [];
    withSnapshot(value);
    render(<PortfolioView />);
    expect(screen.getByText("No observed positions in this snapshot.")).toBeTruthy();
  });
});

describe("governance view", () => {
  it("names all four seats", () => {
    withSnapshot(clone());
    render(<GovernanceView />);
    for (const label of ["Researcher", "PM", "Risk auditor", "Executor"]) {
      expect(screen.getByRole("heading", { name: label })).toBeTruthy();
    }
  });

  it("renders unknown controls as not observed and never as healthy or inactive", () => {
    const value = clone();
    value.governance.kill_switch_active = null;
    value.governance.entries_frozen = null;
    value.governance.fail_closed = "unknown";
    value.governance.reconciliation = "unknown";
    value.governance.seats = value.governance.seats.map((seat) => ({ ...seat, health: "unknown", latency_ms: null }));
    withSnapshot(value);
    render(<GovernanceView />);
    expect(screen.getAllByText("Not observed").length).toBe(2);
    expect(screen.queryByText("Inactive")).toBeNull();
    expect(screen.queryByText("Clear")).toBeNull();
    expect(screen.getAllByText("Unknown").length).toBeGreaterThanOrEqual(4);
    expect(screen.getAllByText("Not available").length).toBeGreaterThanOrEqual(4);
  });

  it("maps closed veto codes to their labels", () => {
    withSnapshot(clone());
    render(<GovernanceView />);
    expect(screen.getByText("Earnings event")).toBeTruthy();
  });

  it("shows degradation with a text label", () => {
    const value = clone();
    value.governance.degradation = "reduce_only";
    withSnapshot(value);
    render(<GovernanceView />);
    expect(screen.getByText("Reduce only")).toBeTruthy();
  });
});

describe("cycles view", () => {
  it("shows Not available with a reason when no fill rate is published and there are no intents", () => {
    const value = clone();
    value.cycles[0]!.fill_rate_pct = null;
    value.cycles[0]!.intents = [];
    withSnapshot(value);
    render(<CyclesView />);
    expect(screen.getByText("No intents were recorded in this cycle.")).toBeTruthy();
    expect(screen.getAllByText("Not available").length).toBeGreaterThan(0);
  });

  it("selects a cycle from the timeline", () => {
    const value = clone();
    const second = structuredClone(value.cycles[0]!);
    second.cycle_id = "pub_999999999999999999999999";
    second.session = "2026-11-15";
    second.observed_at = "2026-11-15T15:00:00Z";
    value.cycles.push(second);
    withSnapshot(value);
    render(<CyclesView />);
    const buttons = screen.getAllByRole("button", { pressed: true });
    expect(buttons[0]?.textContent).toContain("2026-11-20");
    const older = screen.getByRole("button", { name: /2026-11-15/ });
    fireEvent.click(older);
    expect(older.getAttribute("aria-pressed")).toBe("true");
  });

  it("explains positive slippage as adverse", () => {
    withSnapshot(clone());
    render(<CyclesView />);
    expect(screen.getAllByText("+1.6 bps").length).toBeGreaterThan(0);
    expect(screen.getByText(/Positive is adverse/)).toBeTruthy();
  });

  it("does not invent latency figures", () => {
    withSnapshot(clone());
    render(<CyclesView />);
    expect(screen.getByText(/Stage latencies are not published/)).toBeTruthy();
    expect(screen.queryByText(/ms$/)).toBeNull();
  });
});

describe("performance view", () => {
  it("does not draw a curve when no NAV history is published", () => {
    const value = clone();
    value.performance.history = [];
    value.summary.return_pct = null;
    value.summary.sharpe = null;
    withSnapshot(value);
    render(<PerformanceView />);
    expect(screen.getByText("No NAV history published.")).toBeTruthy();
    expect(screen.getByText(/0 of 20 daily NAV changes required/)).toBeTruthy();
  });

  it("labels NAV change explicitly and reports missing SPY as not available", () => {
    const value = clone();
    value.summary.benchmark_return_pct = null;
    value.performance.history = value.performance.history.map((point) => ({ ...point, benchmark_return_pct: null }));
    withSnapshot(value);
    render(<PerformanceView />);
    expect(screen.getAllByText(/NAV change, not money-weighted/).length).toBeGreaterThan(0);
    expect(screen.getByText(/SPY history is not published/)).toBeTruthy();
  });
});

describe("trades view", () => {
  it("lists every published order with its kind and opaque cycle id", () => {
    withSnapshot(clone());
    render(<TradesView />);
    const rows = within(screen.getByRole("region", { name: /trades table/i })).getAllByRole("row");
    expect(rows).toHaveLength(base.trades.length + 1);
    expect(screen.getAllByText("Verification").length).toBeGreaterThan(1);
    expect(document.body.textContent).not.toMatch(/3146970/);
  });

  it("filters to verification orders and by symbol", () => {
    withSnapshot(clone());
    render(<TradesView />);
    fireEvent.click(screen.getByRole("button", { name: "Verification" }));
    let rows = within(screen.getByRole("region", { name: /trades table/i })).getAllByRole("row");
    expect(rows).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "All" }));
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "msft" } });
    rows = within(screen.getByRole("region", { name: /trades table/i })).getAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(within(rows[1]!).getByText("MSFT")).toBeTruthy();
  });

  it("shows an empty state, not zero totals, when nothing has traded", () => {
    const snapshot = clone();
    snapshot.trades = [];
    withSnapshot(snapshot);
    render(<TradesView />);
    expect(screen.getByText("No trades published.")).toBeTruthy();
    expect(screen.getAllByText("Not available").length).toBeGreaterThanOrEqual(3);
  });

  it("totals buys, sells and recorded fees separately", () => {
    const totals = tradeTotals(base.trades);
    const buys = base.trades.filter((t) => t.side === "buy").reduce((sum, t) => sum + t.notional, 0);
    expect(totals.bought).toBeCloseTo(buys);
    expect(totals.sold).toBeCloseTo(base.trades.filter((t) => t.side === "sell").reduce((s, t) => s + t.notional, 0));
    expect(totals.fees).toBeCloseTo(base.trades.reduce((s, t) => s + (t.fee ?? 0), 0));
    expect(tradeTotals([]).fees).toBeNull();
  });
});

describe("operations view", () => {
  it("shows job runs, preparations, end-of-day reports and status changes", () => {
    withSnapshot(clone());
    render(<OperationsView />);
    const jobs = within(screen.getByRole("region", { name: /job runs table/i })).getAllByRole("row");
    expect(jobs).toHaveLength(base.operations.jobs.length + 1);
    expect(screen.getAllByText("Too many names failed quality checks").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Owner approval").length).toBe(2);
    expect(screen.getAllByText("ACTIVE").length).toBeGreaterThan(0);
  });

  it("filters job runs by job", () => {
    withSnapshot(clone());
    render(<OperationsView />);
    fireEvent.click(screen.getByRole("button", { name: "Backup" }));
    const rows = within(screen.getByRole("region", { name: /job runs table/i })).getAllByRole("row");
    expect(rows).toHaveLength(2);
  });

  it("shows explicit empty states before anything has run", () => {
    const snapshot = clone();
    snapshot.operations = { as_of: null, strategy_status: null, transitions: [], data_preparations: [], jobs: [], end_of_day: [] };
    withSnapshot(snapshot);
    render(<OperationsView />);
    expect(screen.getByText("No job runs recorded.")).toBeTruthy();
    expect(screen.getByText("No end-of-day reports yet.")).toBeTruthy();
  });

  it("computes job durations only for finished jobs", () => {
    expect(jobDuration({ started_at: "2026-11-20T12:20:00Z", finished_at: "2026-11-20T12:33:20Z" })).toBe("13m 20s");
    expect(jobDuration({ started_at: "2026-11-20T12:20:00Z", finished_at: null })).toBeNull();
  });
});

describe("cycle stop reason", () => {
  it("names why a cycle stopped", () => {
    const snapshot = clone();
    snapshot.cycles[0]!.status = "stopped";
    snapshot.cycles[0]!.stop_reason = "data_quality";
    withSnapshot(snapshot);
    render(<CyclesView />);
    expect(screen.getAllByText(/Market data failed quality checks/).length).toBeGreaterThan(0);
  });
});

describe("portfolio profit and loss tiles", () => {
  it("shows unrealised, realised, fees and net P&L from the snapshot", () => {
    withSnapshot(clone());
    render(<PortfolioView />);
    const group = screen.getByLabelText("Profit and loss");
    expect(within(group).getByText("Unrealised P&L")).toBeTruthy();
    expect(within(group).getByText("$560.00")).toBeTruthy();
    expect(within(group).getByText("$65.00")).toBeTruthy();
    expect(within(group).getByText("$4.66")).toBeTruthy();
    expect(within(group).getByText("$620.34")).toBeTruthy();
    expect(within(group).queryByText("Not available")).toBeNull();
  });

  it("renders Not available for every P&L tile the publisher did not compute", () => {
    withSnapshot(structuredClone(unavailable));
    render(<PortfolioView />);
    const group = screen.getByLabelText("Profit and loss");
    expect(within(group).getAllByText("Not available")).toHaveLength(4);
  });

  it("shows position average price and P&L when present", () => {
    withSnapshot(clone());
    render(<PortfolioView />);
    const holdings = screen.getByRole("region", { name: /Holdings table/ });
    expect(within(holdings).getByText("$210.00")).toBeTruthy();
    expect(within(holdings).getByText("$300.00")).toBeTruthy();
  });
});

describe("trades realised column", () => {
  it("shows realised P&L per order and Not available for opening orders", () => {
    withSnapshot(clone());
    render(<TradesView />);
    expect(screen.getByRole("columnheader", { name: /Realised P&L/ })).toBeTruthy();
    const table = screen.getByRole("region", { name: /trades table/i });
    expect(within(table).getByText("$65.00")).toBeTruthy();
    expect(within(table).getAllByText("Not available").length).toBeGreaterThanOrEqual(4);
  });
});

describe("decisions view", () => {
  it("lists every decision newest session first", () => {
    withSnapshot(clone());
    render(<DecisionsView />);
    const rows = within(screen.getByRole("region", { name: /Decision log table/ })).getAllByRole("row");
    expect(rows).toHaveLength(base.decisions.rows.length + 1);
    expect(within(rows[1]!).getByText("AAPL")).toBeTruthy();
    expect(within(rows[rows.length - 1]!).getByText("JPM")).toBeTruthy();
  });

  it("filters by outcome", () => {
    withSnapshot(clone());
    render(<DecisionsView />);
    fireEvent.click(screen.getByRole("button", { name: /^Vetoed/ }));
    let region = screen.getByRole("region", { name: /Decision log table/ });
    expect(within(region).getAllByRole("row")).toHaveLength(2);
    expect(within(region).getByText("TSLA")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Filled/ }));
    region = screen.getByRole("region", { name: /Decision log table/ });
    expect(within(region).getAllByRole("row")).toHaveLength(6);
  });

  it("filters by stage and then by symbol", () => {
    withSnapshot(clone());
    render(<DecisionsView />);
    fireEvent.change(screen.getByLabelText("Filter by stage"), { target: { value: "broker" } });
    let rows = within(screen.getByRole("region", { name: /Decision log table/ })).getAllByRole("row");
    expect(rows).toHaveLength(8);
    fireEvent.change(screen.getByLabelText("Search decisions by symbol"), { target: { value: "tsla" } });
    rows = within(screen.getByRole("region", { name: /Decision log table/ })).getAllByRole("row");
    expect(rows).toHaveLength(2);
    expect(within(rows[1]!).getByText("TSLA")).toBeTruthy();
  });

  it("counts outcomes and primary reasons for the rows in view", () => {
    withSnapshot(clone());
    render(<DecisionsView />);
    expect(screen.getByRole("button", { name: /^All/ }).textContent).toContain("15");
    expect(screen.getByRole("button", { name: /^Filled/ }).textContent).toContain("5");
    const reasons = screen.getByRole("region", { name: /Reason counts/ });
    expect(within(reasons).getByText("Earnings event")).toBeTruthy();
    expect(within(reasons).getAllByRole("row")).toHaveLength(8);
  });

  it("explains an empty log and a filter with no matches", () => {
    const empty = clone();
    empty.decisions.rows = [];
    withSnapshot(empty);
    const { unmount } = render(<DecisionsView />);
    expect(screen.getByText("No decisions published.")).toBeTruthy();
    unmount();

    withSnapshot(clone());
    render(<DecisionsView />);
    fireEvent.change(screen.getByLabelText("Search decisions by symbol"), { target: { value: "zzzz" } });
    expect(screen.getByText("No decisions match these filters.")).toBeTruthy();
  });

  it("shows the unavailable decision log as empty with its limitation", () => {
    withSnapshot(structuredClone(unavailable));
    render(<DecisionsView />);
    expect(screen.getByText("No decisions published.")).toBeTruthy();
    expect(screen.getByText(/The decision log is incomplete/)).toBeTruthy();
  });
});

describe("governance run history", () => {
  it("shows the cycles with each seat in pipeline order", () => {
    withSnapshot(clone());
    render(<GovernanceView />);
    const region = screen.getByRole("region", { name: /Agent run history table/ });
    const headers = within(region).getAllByRole("columnheader").map((header) => header.textContent);
    expect(headers).toEqual(["Cycle", "Researcher", "PM", "Risk auditor", "Executor", "Cycle credits"]);
    expect(within(region).getAllByRole("row")).toHaveLength(base.governance.run_history.cycles.length + 1);
  });

  it("shows outcome, attempts, credits and elapsed time for each seat", () => {
    withSnapshot(clone());
    render(<GovernanceView />);
    expect(screen.getByText("Attempts 3 · Credits 8.4 · Elapsed 145 s")).toBeTruthy();
    expect(screen.getAllByText(/Elapsed first seat/)).toHaveLength(5);
    expect(screen.getAllByText("Defaulted").length).toBeGreaterThan(0);
  });

  it("shows seat totals and the credits chart with its summary", () => {
    withSnapshot(clone());
    render(<GovernanceView />);
    const totals = screen.getByLabelText("Seat totals across the published run history");
    expect(within(totals).getByText("35.1")).toBeTruthy();
    expect(within(totals).getByText("5 runs · 9 attempts · 1 defaulted")).toBeTruthy();
    expect(screen.getByText("Credits per session")).toBeTruthy();
    expect(
      screen.getByRole("img", { name: /Agent credits per session from 2026-11-16 to 2026-11-20; 81\.9 credits/ }),
    ).toBeTruthy();
  });

  it("renders an empty run history and missing credits as not available", () => {
    withSnapshot(structuredClone(unavailable));
    render(<GovernanceView />);
    expect(screen.getByText("No agent runs recorded.")).toBeTruthy();
    expect(screen.getByText("No daily credit history published.")).toBeTruthy();
    expect(screen.getByText(/Agent run history is incomplete/)).toBeTruthy();
  });
});

describe("decision and credit derivations", () => {
  it("counts every decision once by outcome and orders reasons by count", () => {
    const rows = base.decisions.rows;
    const counts = countDecisionsByOutcome(rows);
    expect(Object.values(counts).reduce((sum, value) => sum + value, 0)).toBe(rows.length);
    expect(counts.proposed).toBe(1);
    expect(counts.cancelled).toBe(1);
    const reasons = countDecisionsByReason(rows);
    expect(reasons.every((entry, index) => index === 0 || reasons[index - 1]!.count >= entry.count)).toBe(true);
  });

  it("filters decisions by outcome, stage and symbol together", () => {
    expect(filterDecisions(base.decisions.rows, { outcome: "filled", stage: "broker", symbol: "msft" })).toHaveLength(2);
  });

  it("orders credit rows oldest first and keeps a missing total null", () => {
    const daily = structuredClone(base.governance.run_history.daily).reverse();
    const rows = creditsChartRows(daily);
    expect(rows[0]!.session).toBe("2026-11-16");
    expect(rows[rows.length - 1]!.session).toBe("2026-11-20");
    daily[0]!.credits = null;
    expect(creditsChartRows(daily).find((row) => row.session === "2026-11-20")!.total).toBeNull();
  });
});
