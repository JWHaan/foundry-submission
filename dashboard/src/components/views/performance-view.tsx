"use client";

import * as React from "react";

import { ChartFrame, EmptyState, LimitationNotes, MetricGrid, MetricTile } from "@/components/dashboard/primitives";
import { LazyDrawdownChart, LazyNavChart } from "@/components/dashboard/charts/lazy-charts";
import { usePrefersReducedMotion } from "@/components/dashboard/hooks";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { chartRows, dailyNavObservations, hasSeries, type ChartRow } from "@/lib/telemetry/derive";
import { formatCurrency, formatNumber, formatPercent, formatPoints, formatTimestamp, NOT_AVAILABLE } from "@/lib/telemetry/format";
import type { TelemetrySnapshot } from "@/lib/telemetry/types";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

export const SHARPE_MIN_OBSERVATIONS = 20;

export function PerformanceView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Performance" />;
  return <PerformanceContent snapshot={snapshot} />;
}

function PerformanceContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const reducedMotion = usePrefersReducedMotion();
  const rows = React.useMemo(() => chartRows(snapshot.performance.history), [snapshot.performance.history]);
  const { summary, performance } = snapshot;
  const benchmarkPublished = hasSeries(rows.map((row) => row.spy)) || summary.benchmark_return_pct !== null;
  const observations = dailyNavObservations(performance.history);
  const navSummary = describeNavChart(rows, benchmarkPublished);
  const drawdownSummary = describeDrawdown(rows, summary.max_drawdown);

  return (
    <div className="grid gap-6">
      <ViewHeader
        title="Performance"
        description="Cumulative NAV change, benchmark comparison and drawdown from the published equity history. Returns are NAV change, not money-weighted investment returns."
        ageLabel="Performance data age"
        timestamp={performance.as_of}
      />

      <MetricGrid label="Summary metrics">
        <MetricTile label="Equity" value={formatCurrency(summary.equity)} />
        <MetricTile label="Cash" value={formatCurrency(summary.cash)} />
        <MetricTile
          label="NAV change"
          value={formatPercent(summary.return_pct, { signed: true })}
          detail="Cumulative since the first published NAV point. Not a money-weighted return."
        />
        <MetricTile
          label="SPY (benchmark)"
          value={formatPercent(summary.benchmark_return_pct, { signed: true })}
          detail={summary.benchmark_return_pct === null ? "Benchmark history is not published." : "Cumulative SPY return over the same window."}
        />
        <MetricTile
          label="Max drawdown"
          value={formatPoints(summary.max_drawdown)}
          detail="Largest peak-to-trough NAV decline, in percentage points."
        />
        <MetricTile
          label="Sharpe (252, zero RF)"
          value={formatNumber(summary.sharpe, 2)}
          detail={
            summary.sharpe === null
              ? `${observations} of ${SHARPE_MIN_OBSERVATIONS} daily NAV changes required. Sharpe is not computed below the minimum.`
              : `Annualised from ${observations} daily NAV changes, zero risk-free rate.`
          }
        />
        <MetricTile label="Last cycle" value={<span className="text-xl">{formatTimestamp(summary.last_cycle_timestamp)}</span>} />
        <MetricTile
          label="Sessions published"
          value={formatNumber(performance.history.length, 0)}
          detail={performance.history.length === 0 ? "No NAV history is published; no curve is drawn." : undefined}
        />
      </MetricGrid>

      <section aria-labelledby="nav-heading" className="grid gap-4 rounded-container border border-border p-5 sm:p-6">
        <h2 id="nav-heading" className="m-0 text-base font-medium">
          NAV change and benchmark
        </h2>
        {rows.length === 0 ? (
          <EmptyState title="No NAV history published.">A flat or zero curve is never substituted for missing history.</EmptyState>
        ) : (
          <ChartFrame
            id="nav-chart"
            title="NAV change vs SPY"
            description={
              benchmarkPublished
                ? "Cumulative NAV change and SPY return since the first observation, in percentage points."
                : "Cumulative NAV change since the first observation, in percentage points. SPY history is not published, so no benchmark line is drawn."
            }
            summary={navSummary}
            table={<ChartTable rows={rows} showBenchmark={benchmarkPublished} />}
          >
            <LazyNavChart rows={rows} showBenchmark={benchmarkPublished} reducedMotion={reducedMotion} />
          </ChartFrame>
        )}
      </section>

      <section aria-labelledby="drawdown-heading" className="grid gap-4 rounded-container border border-border p-5 sm:p-6">
        <h2 id="drawdown-heading" className="m-0 text-base font-medium">
          Drawdown
        </h2>
        {rows.length === 0 ? (
          <EmptyState title="No drawdown series without NAV history." />
        ) : (
          <ChartFrame
            id="drawdown-chart"
            title="Drawdown from running NAV peak"
            description="Percentage points below the running peak. Reference lines mark 7 and 10 percentage points."
            summary={drawdownSummary}
            table={<ChartTable rows={rows} showBenchmark={false} />}
          >
            <LazyDrawdownChart rows={rows} reducedMotion={reducedMotion} />
          </ChartFrame>
        )}
      </section>

      <LimitationNotes codes={limitationsFor(snapshot, "performance")} />
    </div>
  );
}

function describeNavChart(rows: ChartRow[], benchmarkPublished: boolean): string {
  const navValues = rows.filter((row) => row.nav !== null);
  if (navValues.length === 0) return "NAV change chart: no values published.";
  const first = navValues[0];
  const last = navValues[navValues.length - 1];
  const benchmark = benchmarkPublished ? "SPY series included" : "no SPY history published";
  return `NAV change from ${formatPercent(first?.nav ?? null, { signed: true })} on ${first?.session ?? "unknown date"} to ${formatPercent(last?.nav ?? null, { signed: true })} on ${last?.session ?? "unknown date"}; ${rows.length} sessions; ${benchmark}.`;
}

function describeDrawdown(rows: ChartRow[], maxDrawdown: number | null): string {
  if (rows.length === 0) return "Drawdown chart: no values published.";
  return `Drawdown from running peak across ${rows.length} sessions; maximum drawdown ${formatPoints(maxDrawdown)}.`;
}

function ChartTable({ rows, showBenchmark }: { rows: ChartRow[]; showBenchmark: boolean }) {
  return (
    <Table className="text-xs">
      <caption className="sr-only">Daily values behind the performance charts</caption>
      <TableHeader>
        <tr>
          <TableHead>Session</TableHead>
          <TableHead className="text-right">Equity</TableHead>
          <TableHead className="text-right">NAV change</TableHead>
          {showBenchmark ? <TableHead className="text-right">SPY</TableHead> : null}
          <TableHead className="text-right">Drawdown</TableHead>
        </tr>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.session}>
            <TableCell className="figures">{row.session}</TableCell>
            <TableCell className="figures text-right">{formatCurrency(row.equity)}</TableCell>
            <TableCell className="figures text-right">{formatPercent(row.nav, { signed: true })}</TableCell>
            {showBenchmark ? <TableCell className="figures text-right">{formatPercent(row.spy, { signed: true })}</TableCell> : null}
            <TableCell className="figures text-right">{row.drawdown === null ? NOT_AVAILABLE : formatPoints(row.drawdown)}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
