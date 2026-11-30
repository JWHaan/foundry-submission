"use client";

import * as React from "react";

import { EmptyState, LimitationNotes, MetricGrid, MetricTile, StatusPill } from "@/components/dashboard/primitives";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  countDecisionsByOutcome,
  countDecisionsByReason,
  filterDecisions,
  sortDecisionsNewestFirst,
  type DecisionFilter,
} from "@/lib/telemetry/derive";
import { formatNumber, formatQuantity, NOT_AVAILABLE, shortId } from "@/lib/telemetry/format";
import {
  DECISION_OUTCOME_LABEL,
  DECISION_REASON_LABEL,
  DECISION_STAGE_LABEL,
  PM_RULING_LABEL,
} from "@/lib/telemetry/labels";
import {
  DECISION_OUTCOMES,
  DECISION_STAGES,
  type Decision,
  type TelemetrySnapshot,
} from "@/lib/telemetry/types";
import { cn } from "@/lib/utils";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

export function DecisionsView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Decisions" />;
  return <DecisionsContent snapshot={snapshot} />;
}

const DEFAULT_FILTER: DecisionFilter = { outcome: "all", stage: "all", symbol: "" };

function DecisionsContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const [filter, setFilter] = React.useState<DecisionFilter>(DEFAULT_FILTER);
  const rows = React.useMemo(() => sortDecisionsNewestFirst(snapshot.decisions.rows), [snapshot.decisions.rows]);
  const visible = React.useMemo(() => filterDecisions(rows, filter), [rows, filter]);
  const outcomeCounts = React.useMemo(() => countDecisionsByOutcome(rows), [rows]);
  const reasonCounts = React.useMemo(() => countDecisionsByReason(visible), [visible]);

  return (
    <div className="grid gap-6">
      <ViewHeader
        title="Decisions"
        description="This page answers what was rejected and why. Each row is one symbol decision in one cycle: the stage that decided it, its outcome and a closed reason code. No free-text rationale is published."
        ageLabel="Decisions data age"
        timestamp={snapshot.decisions.as_of}
      />

      <MetricGrid label="Decision totals">
        <MetricTile label="Decisions published" value={formatNumber(rows.length, 0)} detail="Rows in the decision log for this snapshot." />
        <MetricTile label="Showing" value={formatNumber(visible.length, 0)} detail="Rows matching the current filters." />
        <MetricTile
          label="Vetoed or blocked"
          value={formatNumber(outcomeCounts.vetoed + outcomeCounts.blocked, 0)}
          detail="Decisions stopped before a broker order: by a veto, a gate or the risk engine."
        />
        <MetricTile label="Filled" value={formatNumber(outcomeCounts.filled, 0)} detail="Decisions whose order filled." />
      </MetricGrid>

      <section aria-labelledby="filters-heading" className="grid gap-4">
        <h2 id="filters-heading" className="sr-only">
          Filters
        </h2>
        <div role="group" aria-label="Filter by outcome" className="flex flex-wrap gap-1 rounded-control border border-border p-1">
          <OutcomeButton
            label="All"
            count={rows.length}
            active={filter.outcome === "all"}
            onClick={() => setFilter((current) => ({ ...current, outcome: "all" }))}
          />
          {DECISION_OUTCOMES.map((outcome) => (
            <OutcomeButton
              key={outcome}
              label={DECISION_OUTCOME_LABEL[outcome].label}
              count={outcomeCounts[outcome]}
              active={filter.outcome === outcome}
              onClick={() => setFilter((current) => ({ ...current, outcome }))}
            />
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-2 text-sm text-muted-foreground">
            Stage
            <select
              aria-label="Filter by stage"
              value={filter.stage}
              onChange={(event) =>
                setFilter((current) => ({ ...current, stage: event.target.value as DecisionFilter["stage"] }))
              }
              className="rounded-control border border-border bg-transparent px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
            >
              <option value="all">All stages</option>
              {DECISION_STAGES.map((stage) => (
                <option key={stage} value={stage}>
                  {DECISION_STAGE_LABEL[stage]}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2 text-sm text-muted-foreground">
            Symbol
            <input
              type="search"
              aria-label="Search decisions by symbol"
              value={filter.symbol}
              onChange={(event) => setFilter((current) => ({ ...current, symbol: event.target.value }))}
              placeholder="e.g. AAPL"
              maxLength={15}
              autoComplete="off"
              spellCheck={false}
              className="w-32 rounded-control border border-border bg-transparent px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
            />
          </label>
        </div>
      </section>

      {rows.length === 0 ? (
        <EmptyState title="No decisions published.">
          Decisions appear here once the decision log records a cycle. Nothing is inferred from trades or targets.
        </EmptyState>
      ) : visible.length === 0 ? (
        <EmptyState title="No decisions match these filters." />
      ) : (
        <div
          role="region"
          aria-label="Decision log table, scrollable"
          tabIndex={0}
          className="max-h-[640px] overflow-auto rounded-control border border-border"
        >
          <Table className="min-w-[1080px] whitespace-nowrap text-sm">
            <caption className="sr-only">Symbol decisions, newest cycle first</caption>
            <TableHeader className="sticky top-0 bg-card">
              <TableRow>
                <TableHead>Cycle</TableHead>
                <TableHead>Session</TableHead>
                <TableHead>Symbol</TableHead>
                <TableHead>Side</TableHead>
                <TableHead>Stage</TableHead>
                <TableHead>Outcome</TableHead>
                <TableHead>Reason</TableHead>
                <TableHead>PM ruling</TableHead>
                <TableHead className="text-right">Requested</TableHead>
                <TableHead className="text-right">Filled</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {visible.map((row, index) => (
                <DecisionRow key={`${row.cycle_id}-${row.symbol}-${index}`} row={row} />
              ))}
            </TableBody>
          </Table>
        </div>
      )}

      <section aria-labelledby="reasons-heading" className="grid gap-4 rounded-container border border-border p-5 sm:p-6">
        <div className="grid gap-1">
          <h2 id="reasons-heading" className="m-0 text-base font-medium">
            Reasons in this view
          </h2>
          <p className="m-0 text-xs text-muted-foreground">
            Counted by primary reason code for the rows currently shown. Rows without a reason are not counted.
          </p>
        </div>
        {reasonCounts.length === 0 ? (
          <EmptyState title="No reason codes in this view." />
        ) : (
          <div className="overflow-x-auto rounded-control border border-border" tabIndex={0} role="region" aria-label="Reason counts, scrollable">
            <Table className="min-w-[360px] text-sm">
              <caption className="sr-only">Primary reason codes and row counts for the current view</caption>
              <TableHeader>
                <TableRow>
                  <TableHead>Reason</TableHead>
                  <TableHead className="text-right">Rows</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {reasonCounts.map((entry) => (
                  <TableRow key={entry.reason}>
                    <TableCell>{DECISION_REASON_LABEL[entry.reason]}</TableCell>
                    <TableCell className="figures text-right">{formatNumber(entry.count, 0)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <LimitationNotes codes={limitationsFor(snapshot, "decisions")} />
    </div>
  );
}

function OutcomeButton({
  label,
  count,
  active,
  onClick,
}: {
  label: string;
  count: number;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={cn(
        "inline-flex items-center gap-2 rounded-control px-3 py-1 text-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
        active ? "bg-accent text-foreground" : "text-muted-foreground hover:bg-accent",
      )}
    >
      <span>{label}</span>
      <span className="figures text-xs text-muted-foreground">{formatNumber(count, 0)}</span>
    </button>
  );
}

function DecisionRow({ row }: { row: Decision }) {
  const outcome = DECISION_OUTCOME_LABEL[row.outcome];
  const extraReasons = Math.max(0, row.reason_codes.length - 1);
  return (
    <TableRow>
      <TableCell className="figures text-muted-foreground" title={row.cycle_id}>
        {shortId(row.cycle_id)}
      </TableCell>
      <TableCell className="figures">{row.session ?? NOT_AVAILABLE}</TableCell>
      <TableCell className="font-medium">{row.symbol}</TableCell>
      <TableCell className={cn("capitalize", row.side === null && "text-muted-foreground")}>{row.side ?? NOT_AVAILABLE}</TableCell>
      <TableCell>
        {row.stage ? DECISION_STAGE_LABEL[row.stage] : <span className="text-muted-foreground">Not decided yet</span>}
      </TableCell>
      <TableCell>
        <StatusPill tone={outcome.tone}>{outcome.label}</StatusPill>
      </TableCell>
      <TableCell title={row.reason_codes.map((code) => DECISION_REASON_LABEL[code]).join(", ") || undefined}>
        {row.reason_code ? (
          <>
            {DECISION_REASON_LABEL[row.reason_code]}
            {extraReasons > 0 ? <span className="text-xs text-muted-foreground"> +{extraReasons} more</span> : null}
          </>
        ) : (
          <span className="text-muted-foreground">None</span>
        )}
      </TableCell>
      <TableCell>{row.pm_ruling ? PM_RULING_LABEL[row.pm_ruling] : <span className="text-muted-foreground">{NOT_AVAILABLE}</span>}</TableCell>
      <TableCell className="figures text-right">{formatQuantity(row.requested_qty)}</TableCell>
      <TableCell className="figures text-right">{formatQuantity(row.filled_qty)}</TableCell>
    </TableRow>
  );
}
