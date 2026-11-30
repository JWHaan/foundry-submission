"use client";

import * as React from "react";

import { EmptyState, LimitationNotes, MetricGrid, MetricTile, StatusPill } from "@/components/dashboard/primitives";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { formatCurrency, formatNumber, formatPercent, formatPoints, formatTimestamp, NOT_AVAILABLE } from "@/lib/telemetry/format";
import {
  JOB_LABEL,
  JOB_OUTCOME_LABEL,
  PREP_ISSUE_LABEL,
  STRATEGY_STATUS_TONE,
  TRANSITION_CAUSE_LABEL,
} from "@/lib/telemetry/labels";
import type { JobName, JobRun, TelemetrySnapshot } from "@/lib/telemetry/types";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

export function OperationsView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Operations" />;
  return <OperationsContent snapshot={snapshot} />;
}

/** Wall-clock duration of a finished job, e.g. "13m 20s". Null while running or unknown. */
export function jobDuration(job: Pick<JobRun, "started_at" | "finished_at">): string | null {
  if (!job.finished_at) return null;
  const ms = Date.parse(job.finished_at) - Date.parse(job.started_at);
  if (!Number.isFinite(ms) || ms < 0) return null;
  const seconds = Math.round(ms / 1000);
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return h > 0 ? `${h}h ${m}m` : m > 0 ? `${m}m ${s}s` : `${s}s`;
}

const JOB_FILTERS: readonly { value: "all" | JobName; label: string }[] = [
  { value: "all", label: "All" },
  { value: "cycle", label: "Cycle" },
  { value: "prepare", label: "Data prep" },
  { value: "eod", label: "End of day" },
  { value: "backup", label: "Backup" },
  { value: "preflight", label: "Preflight" },
  { value: "rehearsal", label: "Rehearsal" },
];

function OperationsContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const ops = snapshot.operations;
  const [jobFilter, setJobFilter] = React.useState<"all" | JobName>("all");
  const jobs = jobFilter === "all" ? ops.jobs : ops.jobs.filter((job) => job.job === jobFilter);
  const lastPrep = ops.data_preparations[0] ?? null;
  const lastCycle = ops.jobs.find((job) => job.job === "cycle") ?? null;
  const lastEod = ops.end_of_day[0] ?? null;

  return (
    <div className="grid gap-6">
      <ViewHeader
        title="Operations"
        description="What happened on the trading host: every scheduled job run, each morning's market-data preparation, strategy status changes and end-of-day reports. Reasons are shown as fixed codes; no logs or error text are published."
        ageLabel="Operations data age"
        timestamp={snapshot.sources.operations.observed_at}
      />

      <MetricGrid label="Operations summary">
        <MetricTile
          label="Strategy status"
          value={
            ops.strategy_status ? (
              <StatusPill tone={STRATEGY_STATUS_TONE[ops.strategy_status]}>{ops.strategy_status}</StatusPill>
            ) : (
              NOT_AVAILABLE
            )
          }
          detail="Lifecycle state the cycle reads before trading."
        />
        <MetricTile
          label="Latest data preparation"
          value={
            lastPrep ? (
              <StatusPill tone={lastPrep.quality_ok ? "ok" : "alert"}>{lastPrep.quality_ok ? "Passed" : "Failed"}</StatusPill>
            ) : (
              NOT_AVAILABLE
            )
          }
          detail={
            lastPrep
              ? `${lastPrep.session}: ${formatNumber(lastPrep.eligible_count, 0)} of ${formatNumber(lastPrep.total_members, 0)} names eligible${
                  lastPrep.issue ? `. ${PREP_ISSUE_LABEL[lastPrep.issue]}` : ""
                }`
              : "No preparation recorded yet."
          }
        />
        <MetricTile
          label="Latest cycle job"
          value={
            lastCycle ? (
              <StatusPill tone={JOB_OUTCOME_LABEL[lastCycle.outcome].tone}>{JOB_OUTCOME_LABEL[lastCycle.outcome].label}</StatusPill>
            ) : (
              NOT_AVAILABLE
            )
          }
          detail={lastCycle ? `Started ${formatTimestamp(lastCycle.started_at)}` : "No cycle run recorded yet."}
        />
        <MetricTile
          label="Latest end of day"
          value={lastEod ? formatCurrency(lastEod.nav) : NOT_AVAILABLE}
          detail={
            lastEod
              ? `${lastEod.session}: day ${formatPercent(lastEod.daily_return_pct, { signed: true, digits: 2 })}, drawdown ${formatPoints(lastEod.drawdown_pct)}`
              : "No end-of-day report yet."
          }
        />
      </MetricGrid>

      <section aria-labelledby="jobs-heading" className="grid gap-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h2 id="jobs-heading" className="m-0 text-base font-medium">
            Job runs
          </h2>
          <div role="group" aria-label="Filter job runs" className="flex gap-1 rounded-control border border-border p-1">
            {JOB_FILTERS.map((option) => (
              <button
                key={option.value}
                type="button"
                aria-pressed={jobFilter === option.value}
                onClick={() => setJobFilter(option.value)}
                className={
                  "rounded-control px-3 py-1 text-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring " +
                  (jobFilter === option.value ? "bg-accent text-foreground" : "text-muted-foreground hover:bg-accent")
                }
              >
                {option.label}
              </button>
            ))}
          </div>
        </div>
        {jobs.length === 0 ? (
          <EmptyState title="No job runs recorded.">Scheduled runs appear here as soon as the host starts them.</EmptyState>
        ) : (
          <div className="max-h-[480px] overflow-auto rounded-control border border-border" tabIndex={0} role="region" aria-label="Job runs table, scrollable">
            <Table className="min-w-[760px] whitespace-nowrap text-sm">
              <caption className="sr-only">Scheduled job runs, newest first</caption>
              <TableHeader className="sticky top-0 bg-card">
                <TableRow>
                  <TableHead>Job</TableHead>
                  <TableHead>Started</TableHead>
                  <TableHead>Finished</TableHead>
                  <TableHead className="text-right">Duration</TableHead>
                  <TableHead>Outcome</TableHead>
                  <TableHead className="text-right">Exit code</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {jobs.map((job) => {
                  const outcome = JOB_OUTCOME_LABEL[job.outcome];
                  return (
                    <TableRow key={`${job.job}-${job.started_at}`}>
                      <TableCell className="font-medium">{JOB_LABEL[job.job]}</TableCell>
                      <TableCell className="figures">{formatTimestamp(job.started_at)}</TableCell>
                      <TableCell className="figures">{job.finished_at ? formatTimestamp(job.finished_at) : NOT_AVAILABLE}</TableCell>
                      <TableCell className="figures text-right">{jobDuration(job) ?? NOT_AVAILABLE}</TableCell>
                      <TableCell>
                        <StatusPill tone={outcome.tone}>{outcome.label}</StatusPill>
                      </TableCell>
                      <TableCell className="figures text-right">{job.exit_code ?? NOT_AVAILABLE}</TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section aria-labelledby="prep-heading" className="grid gap-3">
        <h2 id="prep-heading" className="m-0 text-base font-medium">
          Market-data preparation
        </h2>
        {ops.data_preparations.length === 0 ? (
          <EmptyState title="No preparations recorded." />
        ) : (
          <div className="overflow-x-auto rounded-control border border-border">
            <Table className="min-w-[720px] whitespace-nowrap text-sm">
              <caption className="sr-only">Market-data preparation per session, newest first</caption>
              <TableHeader>
                <TableRow>
                  <TableHead>Session</TableHead>
                  <TableHead>Prepared</TableHead>
                  <TableHead>Result</TableHead>
                  <TableHead className="text-right">Eligible</TableHead>
                  <TableHead className="text-right">Excluded</TableHead>
                  <TableHead>Issue</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {ops.data_preparations.map((prep) => (
                  <TableRow key={prep.session}>
                    <TableCell className="figures">{prep.session}</TableCell>
                    <TableCell className="figures">{prep.prepared_at ? formatTimestamp(prep.prepared_at) : NOT_AVAILABLE}</TableCell>
                    <TableCell>
                      <StatusPill tone={prep.quality_ok ? "ok" : "alert"}>{prep.quality_ok ? "Passed" : "Failed"}</StatusPill>
                    </TableCell>
                    <TableCell className="figures text-right">
                      {formatNumber(prep.eligible_count, 0)} / {formatNumber(prep.total_members, 0)}
                    </TableCell>
                    <TableCell className="figures text-right">{formatNumber(prep.excluded_count, 0)}</TableCell>
                    <TableCell className="text-muted-foreground">{prep.issue ? PREP_ISSUE_LABEL[prep.issue] : "None"}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section aria-labelledby="eod-heading" className="grid gap-3">
        <h2 id="eod-heading" className="m-0 text-base font-medium">
          End-of-day reports
        </h2>
        {ops.end_of_day.length === 0 ? (
          <EmptyState title="No end-of-day reports yet.">The first report is written after the first trading session closes.</EmptyState>
        ) : (
          <div className="overflow-x-auto rounded-control border border-border">
            <Table className="min-w-[820px] whitespace-nowrap text-sm">
              <caption className="sr-only">End-of-day reports, newest first</caption>
              <TableHeader>
                <TableRow>
                  <TableHead>Session</TableHead>
                  <TableHead className="text-right">NAV</TableHead>
                  <TableHead className="text-right">Day</TableHead>
                  <TableHead className="text-right">Drawdown</TableHead>
                  <TableHead>Strategy</TableHead>
                  <TableHead>Reconciliation</TableHead>
                  <TableHead className="text-right">Fills</TableHead>
                  <TableHead className="text-right">Fees</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {ops.end_of_day.map((report) => (
                  <TableRow key={report.session}>
                    <TableCell className="figures">{report.session}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(report.nav)}</TableCell>
                    <TableCell className="figures text-right">{formatPercent(report.daily_return_pct, { signed: true, digits: 2 })}</TableCell>
                    <TableCell className="figures text-right">{formatPoints(report.drawdown_pct)}</TableCell>
                    <TableCell>
                      <StatusPill tone={STRATEGY_STATUS_TONE[report.strategy_status]}>{report.strategy_status}</StatusPill>
                    </TableCell>
                    <TableCell>
                      <StatusPill tone={report.reconciliation === "clean" ? "ok" : report.reconciliation === "break" ? "alert" : "neutral"}>
                        {report.reconciliation === "clean" ? "Clean" : report.reconciliation === "break" ? "Break" : "Unknown"}
                      </StatusPill>
                    </TableCell>
                    <TableCell className="figures text-right">{formatNumber(report.fills, 0)}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(report.fees)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section aria-labelledby="transitions-heading" className="grid gap-3">
        <h2 id="transitions-heading" className="m-0 text-base font-medium">
          Strategy status changes
        </h2>
        {ops.transitions.length === 0 ? (
          <EmptyState title="No status changes recorded." />
        ) : (
          <ol className="m-0 grid list-none gap-2 p-0" aria-label="Strategy status changes, newest first">
            {ops.transitions.map((change, index) => (
              <li
                key={`${change.occurred_at}-${index}`}
                className="flex flex-wrap items-center gap-3 rounded-control border border-border px-4 py-3 text-sm"
              >
                <span className="figures text-muted-foreground">{formatTimestamp(change.occurred_at)}</span>
                <StatusPill tone={STRATEGY_STATUS_TONE[change.from_status]}>{change.from_status}</StatusPill>
                <span aria-hidden="true">→</span>
                <span className="sr-only">to</span>
                <StatusPill tone={STRATEGY_STATUS_TONE[change.to_status]}>{change.to_status}</StatusPill>
                <span className="text-muted-foreground">{TRANSITION_CAUSE_LABEL[change.cause]}</span>
              </li>
            ))}
          </ol>
        )}
      </section>

      <LimitationNotes codes={limitationsFor(snapshot, "operations")} />
    </div>
  );
}
