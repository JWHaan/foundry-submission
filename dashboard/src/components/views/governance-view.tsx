"use client";

import * as React from "react";

import {
  AgeBadge,
  ChartFrame,
  EmptyState,
  LimitationNotes,
  MetricGrid,
  MetricTile,
  StatusPill,
} from "@/components/dashboard/primitives";
import { LazyCreditsChart } from "@/components/dashboard/charts/lazy-charts";
import { usePrefersReducedMotion } from "@/components/dashboard/hooks";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Card } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  creditsChartRows,
  seatsInOrder,
  seatTotalsInOrder,
  type CreditsRow,
} from "@/lib/telemetry/derive";
import { formatNumber, formatTimestamp, NOT_AVAILABLE, shortId } from "@/lib/telemetry/format";
import {
  DEGRADATION_LABEL,
  FAIL_CLOSED_LABEL,
  HEALTH_LABEL,
  RECONCILIATION_LABEL,
  SEAT_LABEL,
  SEAT_RUN_OUTCOME_LABEL,
  VETO_LABEL,
  type Tone,
} from "@/lib/telemetry/labels";
import type { RunHistory, SeatRun, SeatStatus, TelemetrySnapshot } from "@/lib/telemetry/types";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

export function GovernanceView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Governance" />;
  return <GovernanceContent snapshot={snapshot} />;
}

function GovernanceContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const { governance } = snapshot;
  const seats = seatsInOrder(governance.seats);
  const degradation = DEGRADATION_LABEL[governance.degradation];

  return (
    <div className="grid gap-6">
      <ViewHeader
        title="Governance"
        description="Named seat health, effective degradation, controls and the veto log, as published. Unknown means not observed: it is never shown as healthy, inactive or clear."
        ageLabel="Governance data age"
        timestamp={governance.as_of}
      />

      <section aria-labelledby="seats-heading" className="grid gap-4">
        <h2 id="seats-heading" className="m-0 text-base font-medium">
          Seats
        </h2>
        <ul className="m-0 grid list-none grid-cols-1 gap-3 p-0 sm:grid-cols-2 xl:grid-cols-4">
          {seats.map((seat) => (
            <li key={seat.seat}>
              <SeatCard seat={seat} />
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="controls-heading" className="grid gap-4 rounded-container border border-border p-5 sm:p-6">
        <h2 id="controls-heading" className="m-0 text-base font-medium">
          Controls and degradation
        </h2>
        <dl className="m-0 grid grid-cols-1 gap-x-6 gap-y-4 sm:grid-cols-2 xl:grid-cols-3">
          <ControlItem label="Effective degradation">
            <StatusPill tone={degradation.tone}>{degradation.label}</StatusPill>
          </ControlItem>
          <ControlItem label="Gross scale factor">
            <span className="figures text-lg">{governance.gross_scale === null ? NOT_AVAILABLE : `× ${formatNumber(governance.gross_scale, 2)}`}</span>
          </ControlItem>
          <ControlItem label="Entries frozen">
            <TriState
              value={governance.entries_frozen}
              yes={{ label: "Frozen", tone: "caution" }}
              no={{ label: "Open", tone: "ok" }}
            />
          </ControlItem>
          <ControlItem label="Kill switch">
            <TriState
              value={governance.kill_switch_active}
              yes={{ label: "Active", tone: "alert" }}
              no={{ label: "Inactive", tone: "ok" }}
            />
          </ControlItem>
          <ControlItem label="Fail-closed">
            <StatusPill tone={FAIL_CLOSED_LABEL[governance.fail_closed].tone}>{FAIL_CLOSED_LABEL[governance.fail_closed].label}</StatusPill>
          </ControlItem>
          <ControlItem label="Reconciliation">
            <StatusPill tone={RECONCILIATION_LABEL[governance.reconciliation].tone}>
              {RECONCILIATION_LABEL[governance.reconciliation].label}
            </StatusPill>
          </ControlItem>
          <ControlItem label="Raw vetoes">
            <span className="figures text-lg">{formatNumber(governance.raw_veto_count, 0)}</span>
          </ControlItem>
          <ControlItem label="Effective vetoes">
            <span className="figures text-lg">{formatNumber(governance.effective_veto_count, 0)}</span>
          </ControlItem>
          <ControlItem label="Controls observed">
            <span className="text-sm text-muted-foreground">{formatTimestamp(governance.as_of)}</span>
          </ControlItem>
        </dl>
      </section>

      <section aria-labelledby="vetoes-heading" className="grid gap-4 rounded-container border border-border p-5 sm:p-6">
        <div className="grid gap-1">
          <h2 id="vetoes-heading" className="m-0 text-base font-medium">
            Veto log
          </h2>
          <p className="m-0 text-xs text-muted-foreground">
            Closed reason codes only. Free-text rationale is never published here.
          </p>
        </div>
        {governance.vetoes.length === 0 ? (
          <EmptyState title="No vetoes in this snapshot." />
        ) : (
          <div
            role="region"
            aria-label="Veto log, scrollable"
            tabIndex={0}
            className="max-h-[420px] overflow-auto rounded-control border border-border"
          >
            <Table className="min-w-[640px] text-sm">
              <caption className="sr-only">Vetoes by observation time, cycle, symbol and closed codes</caption>
              <TableHeader className="sticky top-0 bg-card">
                <TableRow>
                  <TableHead>Observed</TableHead>
                  <TableHead>Cycle</TableHead>
                  <TableHead>Symbol</TableHead>
                  <TableHead>Codes</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {governance.vetoes.map((veto, index) => (
                  <TableRow key={`${veto.cycle_id}-${veto.symbol}-${index}`}>
                    <TableCell className="figures whitespace-nowrap">{formatTimestamp(veto.observed_at)}</TableCell>
                    <TableCell className="figures" title={veto.cycle_id}>
                      {shortId(veto.cycle_id)}
                    </TableCell>
                    <TableCell className="font-medium">{veto.symbol}</TableCell>
                    <TableCell>
                      {veto.codes.length === 0 ? (
                        <span className="text-muted-foreground">No code</span>
                      ) : (
                        <ul className="m-0 flex list-none flex-wrap gap-1.5 p-0">
                          {veto.codes.map((code) => (
                            <li key={code} className="rounded-full border border-border px-2 py-0.5 text-xs">
                              {VETO_LABEL[code]}
                            </li>
                          ))}
                        </ul>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <RunHistorySection runHistory={governance.run_history} />

      <LimitationNotes codes={limitationsFor(snapshot, "governance")} />
    </div>
  );
}

function SeatCard({ seat }: { seat: SeatStatus }) {
  const health = HEALTH_LABEL[seat.health];
  return (
    <Card className="flex h-full flex-col gap-4 p-5">
      <div className="flex items-start justify-between gap-3">
        <h3 className="m-0 text-base font-medium">{SEAT_LABEL[seat.seat]}</h3>
        <StatusPill tone={health.tone}>{health.label}</StatusPill>
      </div>
      <dl className="m-0 grid grid-cols-2 gap-x-4 gap-y-3 text-xs">
        <Metric label="Attempts" value={formatNumber(seat.attempts, 0)} />
        <Metric label="Credits" value={formatNumber(seat.credits, 2)} />
        <Metric label="Latency" value={seat.latency_ms === null ? NOT_AVAILABLE : `${formatNumber(seat.latency_ms, 0)} ms`} />
        <div className="col-span-2">
          <AgeBadge label="Observed" timestamp={seat.observed_at} />
        </div>
      </dl>
    </Card>
  );
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="grid gap-0.5">
      <dt className="uppercase tracking-[0.08em] text-muted-foreground">{label}</dt>
      <dd className="figures m-0 text-sm text-foreground">{value}</dd>
    </div>
  );
}

function ControlItem({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-1.5">
      <dt className="text-xs uppercase tracking-[0.08em] text-muted-foreground">{label}</dt>
      <dd className="m-0">{children}</dd>
    </div>
  );
}

function TriState({
  value,
  yes,
  no,
}: {
  value: boolean | null;
  yes: { label: string; tone: Tone };
  no: { label: string; tone: Tone };
}) {
  if (value === null) return <StatusPill tone="neutral">Not observed</StatusPill>;
  const state = value ? yes : no;
  return <StatusPill tone={state.tone}>{state.label}</StatusPill>;
}

function RunHistorySection({ runHistory }: { runHistory: RunHistory }) {
  const reducedMotion = usePrefersReducedMotion();
  const totals = seatTotalsInOrder(runHistory.seats);
  const chartRows = React.useMemo(() => creditsChartRows(runHistory.daily), [runHistory.daily]);

  return (
    <section aria-labelledby="runs-heading" className="grid gap-6 rounded-container border border-border p-5 sm:p-6">
      <div className="grid gap-1">
        <h2 id="runs-heading" className="m-0 text-base font-medium">
          Agent run history
        </h2>
        <p className="m-0 max-w-3xl text-xs leading-relaxed text-muted-foreground">
          The last {runHistory.cycles.length} cycles, newest first, with each seat&apos;s outcome, attempts, credits and
          seconds since the previous seat&apos;s artifact. A value that was not published reads as not available, never as
          zero. Run history as of {formatTimestamp(runHistory.as_of)}.
        </p>
      </div>

      <MetricGrid label="Seat totals across the published run history">
        {totals.map((total) => (
          <MetricTile
            key={total.seat}
            label={`${SEAT_LABEL[total.seat]} credits`}
            value={formatNumber(total.credits, 2)}
            detail={`${formatNumber(total.runs, 0)} runs · ${formatNumber(total.attempts, 0)} attempts · ${formatNumber(total.defaulted, 0)} defaulted`}
          />
        ))}
      </MetricGrid>

      {runHistory.cycles.length === 0 ? (
        <EmptyState title="No agent runs recorded.">Seat outcomes appear here once the artifacts index publishes cycles.</EmptyState>
      ) : (
        <div
          role="region"
          aria-label="Agent run history table, scrollable"
          tabIndex={0}
          className="max-h-[640px] overflow-auto rounded-control border border-border"
        >
          <Table className="min-w-[960px] text-sm">
            <caption className="sr-only">Seat outcomes per cycle, newest first, in pipeline order</caption>
            <TableHeader className="sticky top-0 bg-card">
              <TableRow>
                <TableHead>Cycle</TableHead>
                <TableHead>{SEAT_LABEL.researcher}</TableHead>
                <TableHead>{SEAT_LABEL.pm}</TableHead>
                <TableHead>{SEAT_LABEL.risk_auditor}</TableHead>
                <TableHead>{SEAT_LABEL.executor}</TableHead>
                <TableHead className="text-right">Cycle credits</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {runHistory.cycles.map((cycle) => (
                <TableRow key={cycle.cycle_id}>
                  <TableCell className="figures align-top whitespace-nowrap" title={cycle.cycle_id}>
                    {cycle.session} · {shortId(cycle.cycle_id)}
                  </TableCell>
                  {cycle.seats.map((run) => (
                    <TableCell key={run.seat} className="align-top">
                      <SeatRunCell run={run} />
                    </TableCell>
                  ))}
                  <TableCell className="figures align-top text-right">{formatNumber(cycle.credits, 2)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      {chartRows.length === 0 ? (
        <EmptyState title="No daily credit history published." />
      ) : (
        <ChartFrame
          id="credits-chart"
          title="Credits per session"
          description="Agent credits per trading session, stacked by seat. Oldest session on the left. A missing seat value leaves a gap."
          summary={describeCredits(chartRows)}
          table={<CreditsTable rows={chartRows} />}
        >
          <LazyCreditsChart rows={chartRows} reducedMotion={reducedMotion} />
        </ChartFrame>
      )}
    </section>
  );
}

function SeatRunCell({ run }: { run: SeatRun }) {
  if (run.outcome === null) return <StatusPill tone="neutral">No artifact</StatusPill>;
  const outcome = SEAT_RUN_OUTCOME_LABEL[run.outcome];
  const elapsed =
    run.elapsed_s !== null
      ? `${formatNumber(run.elapsed_s, 0)} s`
      : run.seat === "researcher"
        ? "first seat"
        : NOT_AVAILABLE;
  return (
    <div className="grid gap-1.5">
      <StatusPill tone={outcome.tone}>{outcome.label}</StatusPill>
      <span className="figures text-xs leading-relaxed text-muted-foreground">
        Attempts {formatNumber(run.attempts, 0)} · Credits {formatNumber(run.credits, 2)} · Elapsed {elapsed}
      </span>
    </div>
  );
}

function describeCredits(rows: readonly CreditsRow[]): string {
  if (rows.length === 0) return "Credits chart: no values published.";
  const first = rows[0];
  const last = rows[rows.length - 1];
  const total = rows.reduce((sum, row) => sum + (row.total ?? 0), 0);
  const missing = rows.filter((row) => row.total === null).length;
  const gap = missing > 0 ? `; ${missing} ${missing === 1 ? "session has" : "sessions have"} no published total` : "";
  return `Agent credits per session from ${first?.session ?? "unknown date"} to ${last?.session ?? "unknown date"}; ${formatNumber(total, 2)} credits across published totals${gap}.`;
}

function CreditsTable({ rows }: { rows: readonly CreditsRow[] }) {
  return (
    <Table className="text-xs">
      <caption className="sr-only">Agent credits per session, by seat</caption>
      <TableHeader>
        <TableRow>
          <TableHead>Session</TableHead>
          <TableHead className="text-right">Cycles</TableHead>
          <TableHead className="text-right">{SEAT_LABEL.researcher}</TableHead>
          <TableHead className="text-right">{SEAT_LABEL.pm}</TableHead>
          <TableHead className="text-right">{SEAT_LABEL.risk_auditor}</TableHead>
          <TableHead className="text-right">{SEAT_LABEL.executor}</TableHead>
          <TableHead className="text-right">Total</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => (
          <TableRow key={row.session}>
            <TableCell className="figures">{row.session}</TableCell>
            <TableCell className="figures text-right">{formatNumber(row.cycles, 0)}</TableCell>
            <TableCell className="figures text-right">{formatNumber(row.researcher, 2)}</TableCell>
            <TableCell className="figures text-right">{formatNumber(row.pm, 2)}</TableCell>
            <TableCell className="figures text-right">{formatNumber(row.risk_auditor, 2)}</TableCell>
            <TableCell className="figures text-right">{formatNumber(row.executor, 2)}</TableCell>
            <TableCell className="figures text-right">{formatNumber(row.total, 2)}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
