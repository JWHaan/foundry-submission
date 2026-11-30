"use client";

import * as React from "react";

import { EmptyState } from "@/components/dashboard/primitives";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Skeleton } from "@/components/ui/skeleton";
import type { Limitation } from "@/lib/telemetry/types";
import type { TelemetrySnapshot } from "@/lib/telemetry/types";
import { AgeBadge } from "@/components/dashboard/primitives";

export const VIEW_LIMITATIONS: Record<
  "performance" | "portfolio" | "governance" | "cycles" | "trades" | "decisions" | "operations",
  readonly Limitation[]
> = {
  performance: ["benchmark_unavailable", "insufficient_nav_history", "nav_change_not_flow_adjusted", "partial_sources", "run_mismatch"],
  portfolio: [
    "cost_basis_unavailable",
    "pnl_unavailable",
    "realized_pnl_incomplete",
    "fees_unattributed",
    "sector_unavailable",
    "targets_unavailable",
    "partial_sources",
    "run_mismatch",
  ],
  governance: ["latency_unavailable", "vetoes_truncated", "run_history_incomplete", "partial_sources", "run_mismatch"],
  cycles: ["latency_unavailable", "execution_metrics_unavailable", "partial_sources", "run_mismatch"],
  trades: ["trades_incomplete", "realized_pnl_incomplete", "fees_unattributed", "partial_sources"],
  decisions: ["decisions_incomplete", "decisions_truncated", "partial_sources"],
  operations: ["partial_sources"],
};

export function limitationsFor(snapshot: TelemetrySnapshot, view: keyof typeof VIEW_LIMITATIONS): Limitation[] {
  const relevant = new Set<Limitation>(VIEW_LIMITATIONS[view]);
  return snapshot.limitations.filter((code) => relevant.has(code));
}

export function ViewHeader({
  title,
  description,
  ageLabel,
  timestamp,
}: {
  title: string;
  description: string;
  ageLabel: string;
  timestamp: string | null | undefined;
}) {
  return (
    <header className="grid gap-3">
      <div className="grid gap-1">
        <h1 className="m-0 text-3xl font-medium tracking-tight">{title}</h1>
        <p className="m-0 max-w-3xl text-sm leading-relaxed text-muted-foreground">{description}</p>
      </div>
      <AgeBadge label={ageLabel} timestamp={timestamp} />
    </header>
  );
}

/** Rendered before the first successful load, or when no snapshot is available. Never shows invented values. */
export function ViewPlaceholder({ title }: { title: string }) {
  const { errorCode, isLoading } = useTelemetry();
  return (
    <div className="grid gap-6" aria-busy={isLoading ? "true" : undefined}>
      <h1 className="m-0 text-3xl font-medium tracking-tight">{title}</h1>
      {errorCode ? (
        <EmptyState title="No snapshot is loaded.">Error code: {errorCode}. The dashboard keeps retrying every 30 seconds.</EmptyState>
      ) : (
        <div className="grid gap-3" aria-label={`Loading ${title}`}>
          <Skeleton className="h-28" />
          <Skeleton className="h-64" />
        </div>
      )}
    </div>
  );
}
