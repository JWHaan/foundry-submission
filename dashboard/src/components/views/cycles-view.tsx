"use client";

import * as React from "react";

import { EmptyState, LimitationNotes, MetricGrid, MetricTile, StatusPill } from "@/components/dashboard/primitives";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { cyclesSectionTimestamp, fillRateView } from "@/lib/telemetry/derive";
import {
  formatQuantity,
  formatSlippage,
  formatNumber,
  formatPercent,
  formatTimestamp,
  NOT_AVAILABLE,
  shortId,
} from "@/lib/telemetry/format";
import {
  BLOCK_REASON_LABEL,
  CYCLE_STATUS_LABEL,
  STOP_REASON_LABEL,
  INTENT_STATUS_LABEL,
  STAGE_ORDER,
  STAGE_STATUS_LABEL,
  type Tone,
} from "@/lib/telemetry/labels";
import type { Cycle, TelemetrySnapshot } from "@/lib/telemetry/types";
import { cn } from "@/lib/utils";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

export function CyclesView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Cycles" />;
  return <CyclesContent snapshot={snapshot} />;
}

const TONE_TEXT_CLASS: Record<Tone, string> = {
  ok: "text-tone-ok",
  caution: "text-tone-caution",
  alert: "text-tone-alert",
  neutral: "text-tone-neutral",
};

function CyclesContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const cycles = React.useMemo(
    () => [...snapshot.cycles].sort((a, b) => Date.parse(b.observed_at) - Date.parse(a.observed_at)),
    [snapshot.cycles],
  );
  const [selectedId, setSelectedId] = React.useState<string | null>(null);
  const selected: Cycle | null = cycles.find((cycle) => cycle.cycle_id === selectedId) ?? cycles[0] ?? null;
  const sectionTimestamp = cyclesSectionTimestamp(snapshot);

  return (
    <div className="grid gap-6">
      <ViewHeader
        title="Cycles"
        description="Recent cycles, stage progress, intent outcomes, fill rate and slippage. Stage latencies are not published, so none are shown."
        ageLabel="Cycles data age"
        timestamp={sectionTimestamp}
      />

      {cycles.length === 0 ? (
        <EmptyState title="No cycles published.">Cycle status and intents appear here once the cycle source is available.</EmptyState>
      ) : (
        <div className="grid gap-6 xl:grid-cols-[minmax(0,320px)_minmax(0,1fr)]">
          <section aria-labelledby="timeline-heading" className="grid content-start gap-3">
            <h2 id="timeline-heading" className="m-0 text-base font-medium">
              Recent cycles
            </h2>
            <ol className="m-0 grid max-h-[640px] list-none gap-2 overflow-auto p-0 pr-1" aria-label="Cycles, newest first">
              {cycles.map((cycle) => {
                const active = selected?.cycle_id === cycle.cycle_id;
                const status = CYCLE_STATUS_LABEL[cycle.status];
                return (
                  <li key={cycle.cycle_id}>
                    <button
                      type="button"
                      aria-pressed={active}
                      onClick={() => setSelectedId(cycle.cycle_id)}
                      className={cn(
                        "grid w-full gap-2 rounded-container border p-4 text-left transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
                        active ? "border-foreground bg-accent" : "border-border hover:bg-accent",
                      )}
                    >
                      <span className="flex flex-wrap items-center justify-between gap-2">
                        <span className="figures text-sm" title={cycle.cycle_id}>
                          {cycle.session} · {shortId(cycle.cycle_id)}
                        </span>
                        <StatusPill tone={status.tone}>{status.label}</StatusPill>
                      </span>
                      <span className="figures text-xs text-muted-foreground">{formatTimestamp(cycle.observed_at)}</span>
                      {cycle.stop_reason ? (
                        <span className="text-xs text-tone-alert">{STOP_REASON_LABEL[cycle.stop_reason]}</span>
                      ) : null}
                      <StageStrip cycle={cycle} />
                    </button>
                  </li>
                );
              })}
            </ol>
          </section>

          {selected ? <CycleDetail cycle={selected} /> : null}
        </div>
      )}

      <LimitationNotes codes={limitationsFor(snapshot, "cycles")} />
    </div>
  );
}

// Rendered as spans (not list items) because it sits inside the cycle selector button.
function StageStrip({ cycle }: { cycle: Cycle }) {
  const byStage = new Map(cycle.stages.map((stage) => [stage.stage, stage]));
  return (
    <span className="grid grid-cols-5 gap-1 sm:grid-cols-10" aria-hidden="true">
      {STAGE_ORDER.map((stage) => {
        const record = byStage.get(stage);
        const label = record ? STAGE_STATUS_LABEL[record.status] : { label: "Not reported", tone: "neutral" as const };
        return (
          <span
            key={stage}
            className="grid gap-0.5 rounded-control border border-border px-1.5 py-1 text-center"
            title={record ? `${stage}: ${label.label} at ${formatTimestamp(record.observed_at)}` : `${stage}: not reported`}
          >
            <span className="text-[10px] uppercase tracking-[0.04em] text-muted-foreground">{stage}</span>
            <span className={cn("text-[10px]", TONE_TEXT_CLASS[label.tone])}>{label.label}</span>
          </span>
        );
      })}
    </span>
  );
}

function CycleDetail({ cycle }: { cycle: Cycle }) {
  const fill = fillRateView(cycle);
  const slippage = formatSlippage(cycle.slippage_bps);
  const fillDetail =
    fill.reason === "no_intents"
      ? "No intents were recorded in this cycle."
      : fill.reason === "not_published"
        ? "Fill rate is not published for this cycle."
        : "Cumulative filled shares over approved shares, per cycle; not notional-weighted.";
  const slippageDetail =
    slippage.direction === "adverse"
      ? "Positive is adverse: filled above the reference price for buys, or below it for sells."
      : slippage.direction === "favourable"
        ? "Negative is favourable relative to the reference price."
        : slippage.direction === "flat"
          ? "No slippage relative to the reference price."
          : "Slippage is not published for this cycle.";

  return (
    <section aria-labelledby="cycle-detail-heading" className="grid content-start gap-6">
      <div className="grid gap-1">
        <h2 id="cycle-detail-heading" className="m-0 text-base font-medium">
          Cycle {cycle.session}
        </h2>
        <p className="figures m-0 text-xs text-muted-foreground" title={cycle.cycle_id}>
          {cycle.cycle_id}
        </p>
      </div>

      <MetricGrid label="Cycle execution summary">
        <MetricTile
          label="Fill rate"
          value={fill.pct === null ? NOT_AVAILABLE : formatPercent(fill.pct, { digits: 1 })}
          detail={fillDetail}
        />
        <MetricTile
          label="Slippage (reference)"
          value={slippage.text}
          tone={slippage.direction === "adverse" ? "alert" : undefined}
          detail={slippageDetail}
        />
        <MetricTile label="Intents" value={formatNumber(cycle.intents.length, 0)} detail="Intent rows published for this cycle." />
        <MetricTile
          label="Status"
          value={<span className="text-xl">{CYCLE_STATUS_LABEL[cycle.status].label}</span>}
          detail={
            cycle.stop_reason
              ? `${STOP_REASON_LABEL[cycle.stop_reason]}. Observed ${formatTimestamp(cycle.observed_at)}`
              : `Observed ${formatTimestamp(cycle.observed_at)}`
          }
        />
      </MetricGrid>

      <section aria-labelledby="stages-heading" className="grid gap-3">
        <h3 id="stages-heading" className="m-0 text-sm font-medium">
          Stages
        </h3>
        {cycle.stages.length === 0 ? (
          <EmptyState title="No stage records published for this cycle." />
        ) : (
          <div className="overflow-x-auto rounded-control border border-border">
            <Table className="min-w-[420px] text-sm">
              <caption className="sr-only">Stage status and observation time for the selected cycle</caption>
              <TableHeader>
                <TableRow>
                  <TableHead>Stage</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead>Observed</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {cycle.stages.map((stage) => {
                  const status = STAGE_STATUS_LABEL[stage.status];
                  return (
                    <TableRow key={stage.stage}>
                      <TableCell className="figures">{stage.stage}</TableCell>
                      <TableCell>
                        <StatusPill tone={status.tone}>{status.label}</StatusPill>
                      </TableCell>
                      <TableCell className="figures whitespace-nowrap">{formatTimestamp(stage.observed_at)}</TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section aria-labelledby="intents-heading" className="grid gap-3">
        <h3 id="intents-heading" className="m-0 text-sm font-medium">
          Intents
        </h3>
        {cycle.intents.length === 0 ? (
          <EmptyState title="No intents in this cycle." />
        ) : (
          <div className="max-h-[480px] overflow-auto rounded-control border border-border" tabIndex={0} role="region" aria-label="Intents table, scrollable">
            <Table className="min-w-[760px] text-sm">
              <caption className="sr-only">Intent outcomes for the selected cycle</caption>
              <TableHeader className="sticky top-0 bg-card">
                <TableRow>
                  <TableHead>Symbol</TableHead>
                  <TableHead>Side</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="text-right">Requested</TableHead>
                  <TableHead className="text-right">Filled</TableHead>
                  <TableHead className="text-right">Slippage</TableHead>
                  <TableHead>Block reason</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {cycle.intents.map((intent) => {
                  const status = INTENT_STATUS_LABEL[intent.status];
                  const intentSlippage = formatSlippage(intent.slippage_bps);
                  return (
                    <TableRow key={intent.intent_id}>
                      <TableCell className="font-medium">{intent.symbol}</TableCell>
                      <TableCell className="capitalize">{intent.side}</TableCell>
                      <TableCell>
                        <StatusPill tone={status.tone}>{status.label}</StatusPill>
                      </TableCell>
                      <TableCell className="figures text-right">{formatQuantity(intent.requested_qty)}</TableCell>
                      <TableCell className="figures text-right">{formatQuantity(intent.filled_qty)}</TableCell>
                      <TableCell className={cn("figures text-right", intentSlippage.direction === "adverse" && "text-tone-alert")}>
                        {intentSlippage.text}
                      </TableCell>
                      <TableCell className="text-muted-foreground">
                        {intent.block_reason ? BLOCK_REASON_LABEL[intent.block_reason] : NOT_AVAILABLE}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </section>
    </section>
  );
}
