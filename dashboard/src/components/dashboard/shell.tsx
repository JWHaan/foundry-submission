"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useNow } from "./hooks";
import { TelemetryProvider, useTelemetry } from "./telemetry-provider";
import { CONNECTION_COPY } from "@/lib/telemetry/connection";
import { formatClock, formatTimestamp, NOT_AVAILABLE } from "@/lib/telemetry/format";
import { SOURCE_LABEL, SOURCE_STATE_LABEL } from "@/lib/telemetry/labels";
import type { TelemetrySnapshot } from "@/lib/telemetry/types";
import { cn } from "@/lib/utils";

export const VIEWS = [
  { href: "/performance", label: "Performance" },
  { href: "/portfolio", label: "Portfolio" },
  { href: "/governance", label: "Governance" },
  { href: "/cycles", label: "Cycles" },
  { href: "/trades", label: "Trades" },
  { href: "/decisions", label: "Decisions" },
  { href: "/operations", label: "Operations" },
] as const;

export function DashboardShell({
  children,
  sampleConfigured = false,
}: {
  children: React.ReactNode;
  /** True when the server is configured for explicit sample mode (FOUNDRY_SAMPLE_MODE=1). */
  sampleConfigured?: boolean;
}) {
  return (
    <TelemetryProvider>
      <ShellFrame sampleConfigured={sampleConfigured}>{children}</ShellFrame>
    </TelemetryProvider>
  );
}

function isSynthetic(snapshot: TelemetrySnapshot | null, delivery: string | null, sampleConfigured: boolean): boolean {
  return sampleConfigured || delivery === "sample" || snapshot?.mode === "synthetic";
}

function ModeBadge({ snapshot, delivery, sampleConfigured }: { snapshot: TelemetrySnapshot | null; delivery: string | null; sampleConfigured: boolean }) {
  if (isSynthetic(snapshot, delivery, sampleConfigured)) {
    return <Badge tone="caution">Synthetic sample</Badge>;
  }
  if (!snapshot) return <Badge tone="neutral">No data</Badge>;
  if (snapshot.mode === "stub") return <Badge tone="caution">Stub</Badge>;
  return <Badge tone="ok">Live</Badge>;
}

function ShellFrame({ children, sampleConfigured }: { children: React.ReactNode; sampleConfigured: boolean }) {
  const telemetry = useTelemetry();
  const pathname = usePathname();
  const clock = useNow(1_000);
  const { snapshot, delivery, connection, lastSuccessAt, refresh } = telemetry;
  const synthetic = isSynthetic(snapshot, delivery, sampleConfigured);

  return (
    <div className="flex min-h-dvh flex-col">
      <a
        href="#main"
        className="sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-50 focus:rounded-control focus:bg-foreground focus:px-3 focus:py-2 focus:text-background"
      >
        Skip to content
      </a>

      <header className="border-b border-border">
        <div className="mx-auto flex w-full max-w-[1280px] flex-col gap-4 px-4 py-5 sm:px-6 lg:px-8">
          <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
            <div className="flex flex-wrap items-center gap-3">
              <span className="text-lg font-medium tracking-tight">Foundry</span>
              <span className="text-xs uppercase tracking-[0.08em] text-muted-foreground">Read-only telemetry</span>
              <ModeBadge snapshot={snapshot} delivery={delivery} sampleConfigured={sampleConfigured} />
            </div>
            <div className="figures flex flex-wrap items-center gap-x-4 gap-y-2 text-xs text-muted-foreground">
              <span>
                Clock <time>{formatClock(clock)}</time>
              </span>
              <span title="Time of the last successful fetch. Separate from source data age.">
                Last fetch <time>{lastSuccessAt ? formatClock(lastSuccessAt) : NOT_AVAILABLE}</time>
              </span>
              <span className="inline-flex items-center gap-2" role="status">
                <span
                  aria-hidden="true"
                  className={cn(
                    "size-1.5 rounded-full bg-current",
                    connection.kind === "connected" && "text-tone-ok",
                    connection.kind === "error_with_last_good" && "text-tone-caution",
                    connection.kind === "error_no_data" && "text-tone-alert",
                    connection.kind === "connecting" && "text-tone-neutral",
                  )}
                />
                {CONNECTION_COPY[connection.kind]}
              </span>
              <Button variant="outline" size="sm" onClick={refresh}>
                Refresh
              </Button>
            </div>
          </div>

          <nav aria-label="Dashboard views">
            <ul className="m-0 grid list-none grid-cols-2 gap-2 p-0 sm:flex sm:flex-wrap">
              {VIEWS.map((view) => {
                const active = pathname === view.href;
                return (
                  <li key={view.href}>
                    <Link
                      href={view.href}
                      aria-current={active ? "page" : undefined}
                      className={cn(
                        "flex h-9 items-center justify-center rounded-control border px-4 text-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
                        active
                          ? "border-foreground bg-foreground text-background"
                          : "border-border text-foreground hover:bg-accent",
                      )}
                    >
                      {view.label}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </nav>
        </div>
      </header>

      <div className="mx-auto flex w-full max-w-[1280px] flex-col gap-3 px-4 pt-5 sm:px-6 lg:px-8">
        {synthetic ? (
          <div role="note" className="rounded-container border border-tone-caution/50 bg-card px-5 py-3 text-sm">
            <strong className="font-medium text-tone-caution">Synthetic sample.</strong>{" "}
            Bundled illustrative fixture data. It is not live Foundry state and must not inform decisions.
          </div>
        ) : null}
        {snapshot?.mode === "stub" ? (
          <div role="note" className="rounded-container border border-tone-caution/50 bg-card px-5 py-3 text-sm">
            <strong className="font-medium text-tone-caution">Stub publication.</strong> Publisher output is
            placeholder data; unavailable values stay marked as not available.
          </div>
        ) : null}
        {connection.kind === "error_with_last_good" ? (
          <div role="alert" className="rounded-container border border-tone-alert/50 bg-card px-5 py-3 text-sm">
            <strong className="font-medium text-tone-alert">Connection error.</strong> Showing the last good
            snapshot (error code: <span className="figures">{connection.code}</span>). Retrying every 30 seconds.
          </div>
        ) : null}
        {connection.kind === "error_no_data" ? (
          <div role="alert" className="rounded-container border border-tone-alert/50 bg-card px-5 py-3 text-sm">
            <strong className="font-medium text-tone-alert">Telemetry unavailable.</strong> No snapshot is loaded
            (error code: <span className="figures">{connection.code}</span>). Retrying every 30 seconds.
          </div>
        ) : null}
        {snapshot ? <SourceStrip snapshot={snapshot} /> : null}
      </div>

      <main id="main" tabIndex={-1} className="mx-auto grid w-full max-w-[1280px] grid-cols-[minmax(0,1fr)] gap-6 px-4 py-6 outline-none sm:px-6 lg:px-8">
        {children}
      </main>

      <footer className="mx-auto w-full max-w-[1280px] px-4 pb-10 text-xs text-muted-foreground sm:px-6 lg:px-8">
        Read-only view of published snapshots. No trading or control actions exist in this interface. Timestamps
        are source observation times, in UTC.
      </footer>
    </div>
  );
}

function SourceStrip({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const entries = (Object.keys(SOURCE_LABEL) as Array<keyof typeof SOURCE_LABEL>).map((key) => ({
    key,
    label: SOURCE_LABEL[key],
    source: snapshot.sources[key],
  }));
  return (
    <section aria-label="Source status" className="rounded-container border border-border px-5 py-3">
      <ul className="m-0 flex list-none flex-wrap gap-x-6 gap-y-2 p-0 text-xs">
        {entries.map((entry) => {
          const state = SOURCE_STATE_LABEL[entry.source.state];
          return (
            <li key={entry.key} className="flex flex-wrap items-center gap-2">
              <span className="text-muted-foreground">{entry.label}</span>
              <span className={cn("uppercase tracking-[0.08em]", state.tone === "ok" ? "text-tone-ok" : state.tone === "caution" ? "text-tone-caution" : state.tone === "alert" ? "text-tone-alert" : "text-tone-neutral")}>
                {state.label}
              </span>
              <span className="figures text-muted-foreground">{formatTimestamp(entry.source.observed_at)}</span>
            </li>
          );
        })}
      </ul>
      <p className="mt-2 mb-0 text-xs text-muted-foreground">
        Source timestamps: the age shown on each view is measured from its own source observation time, not from
        publication time.
      </p>
    </section>
  );
}
