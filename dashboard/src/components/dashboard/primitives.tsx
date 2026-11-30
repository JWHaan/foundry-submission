"use client";

import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { useNow } from "./hooks";
import { classifyAge, type AgeInfo } from "@/lib/telemetry/freshness";
import { formatAge, formatTimestamp, NOT_AVAILABLE } from "@/lib/telemetry/format";
import { LIMITATION_LABEL, TONE_TEXT, type Tone } from "@/lib/telemetry/labels";
import type { Limitation } from "@/lib/telemetry/types";
import { cn } from "@/lib/utils";

/** Status pill: always carries text; tone only reinforces it. */
export function StatusPill({ tone, children, className }: { tone: Tone; children: React.ReactNode; className?: string }) {
  return (
    <Badge tone={tone} className={className}>
      <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
      {children}
    </Badge>
  );
}

/** Source-timestamp age with a live ticking clock. Amber after five minutes; unknown when invalid. */
export function AgeBadge({ label, timestamp }: { label: string; timestamp: string | null | undefined }) {
  const now = useNow(1_000);
  if (now === null) {
    return <AgeText label={label} info={{ state: "unknown", ageMs: null, reason: "missing" }} timestamp={timestamp} pending />;
  }
  return <AgeText label={label} info={classifyAge(timestamp, now)} timestamp={timestamp} />;
}

function AgeText({
  label,
  info,
  timestamp,
  pending = false,
}: {
  label: string;
  info: AgeInfo;
  timestamp: string | null | undefined;
  pending?: boolean;
}) {
  const tone: Tone = info.state === "fresh" ? "ok" : info.state === "stale" ? "caution" : "neutral";
  const stateText = pending
    ? "checking"
    : info.state === "fresh"
      ? "fresh"
      : info.state === "stale"
        ? "stale over 5 min"
        : info.reason === "future"
          ? "invalid: timestamp in future"
          : info.reason === "unparseable"
            ? "invalid timestamp"
            : "unknown";
  return (
    <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
      <span>{label}</span>
      <StatusPill tone={tone}>
        <span className="figures normal-case tracking-normal">{pending ? "--" : info.state === "unknown" ? NOT_AVAILABLE : formatAge(info.ageMs)}</span>
        <span className="normal-case tracking-normal">{stateText}</span>
      </StatusPill>
      <span className="figures" title="Source observation time">
        as of {formatTimestamp(timestamp)}
      </span>
    </span>
  );
}

export function MetricTile({
  label,
  value,
  detail,
  tone,
  className,
}: {
  label: string;
  value: React.ReactNode;
  detail?: React.ReactNode;
  tone?: Tone;
  className?: string;
}) {
  return (
    <Card className={cn("flex min-w-0 flex-col gap-2 p-5", className)}>
      <dt className="text-xs uppercase tracking-[0.08em] text-muted-foreground">{label}</dt>
      <dd className={cn("figures m-0 text-2xl leading-tight tracking-tight", tone && TONE_TEXT[tone])}>
        {value}
      </dd>
      {detail ? <p className="m-0 text-xs leading-relaxed text-muted-foreground">{detail}</p> : null}
    </Card>
  );
}

export function MetricGrid({ children, label }: { children: React.ReactNode; label: string }) {
  return (
    <dl aria-label={label} className="m-0 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
      {children}
    </dl>
  );
}

export function LimitationNotes({ codes }: { codes: readonly Limitation[] }) {
  if (codes.length === 0) return null;
  return (
    <section aria-labelledby="limitations-heading" className="rounded-container border border-border p-5">
      <h2 id="limitations-heading" className="mb-2 text-xs uppercase tracking-[0.08em] text-muted-foreground">
        Publisher limitations
      </h2>
      <ul className="m-0 grid list-none gap-1.5 p-0 text-sm">
        {codes.map((code) => (
          <li key={code} className="flex gap-2 leading-relaxed">
            <span aria-hidden="true" className="text-muted-foreground">
              —
            </span>
            <span>{LIMITATION_LABEL[code]}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function EmptyState({ title, children }: { title: string; children?: React.ReactNode }) {
  return (
    <div role="status" className="rounded-container border border-dashed border-border p-6 text-sm">
      <p className="m-0 font-medium">{title}</p>
      {children ? <div className="mt-1 text-muted-foreground">{children}</div> : null}
    </div>
  );
}

/** Figure wrapper: visible title, description, the chart itself, and a keyboard-operable table alternative. */
export function ChartFrame({
  id,
  title,
  description,
  summary,
  children,
  table,
}: {
  id: string;
  title: string;
  description: string;
  summary: string;
  children: React.ReactNode;
  table: React.ReactNode;
}) {
  const [open, setOpen] = React.useState(false);
  return (
    <figure aria-labelledby={`${id}-title`} aria-describedby={`${id}-desc`} className="m-0 grid gap-3">
      <figcaption className="grid gap-1">
        <span id={`${id}-title`} className="text-sm font-medium">
          {title}
        </span>
        <span id={`${id}-desc`} className="text-xs leading-relaxed text-muted-foreground">
          {description}
        </span>
      </figcaption>
      <div role="img" aria-label={summary} className="min-h-[280px] w-full min-w-0 overflow-hidden">
        {children}
      </div>
      <Collapsible open={open} onOpenChange={setOpen}>
        <CollapsibleTrigger className="inline-flex h-8 items-center rounded-control border border-border px-3 text-xs text-foreground hover:bg-accent focus-visible:outline-2 focus-visible:outline-ring">
          {open ? "Hide chart data table" : "Show chart data table"}
        </CollapsibleTrigger>
        <CollapsibleContent className="mt-3 max-h-[360px] overflow-auto rounded-control border border-border">
          {table}
        </CollapsibleContent>
      </Collapsible>
    </figure>
  );
}

export function ChartSkeleton({ label }: { label: string }) {
  return (
    <div role="status" aria-label={label} className="flex h-[280px] items-center justify-center text-xs text-muted-foreground">
      {label}
    </div>
  );
}
