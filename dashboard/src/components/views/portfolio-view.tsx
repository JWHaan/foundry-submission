"use client";

import * as React from "react";

import { EmptyState, LimitationNotes, MetricGrid, MetricTile } from "@/components/dashboard/primitives";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  filterPositions,
  sectorBreakdown,
  sortPositions,
  toPositionRows,
  UNKNOWN_SECTOR,
  type PositionSortKey,
} from "@/lib/telemetry/derive";
import {
  formatCurrency,
  formatNumber,
  formatPercent,
  formatQuantity,
  formatTimestamp,
  NOT_AVAILABLE,
  shortId,
} from "@/lib/telemetry/format";
import type { TelemetrySnapshot } from "@/lib/telemetry/types";
import { cn } from "@/lib/utils";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

type SortState = { key: PositionSortKey; direction: "asc" | "desc" };

/** Positive P&L reads as ok and negative as alert; unknown and zero stay untinted. */
function signTone(value: number | null): "ok" | "alert" | undefined {
  if (value === null || value === 0) return undefined;
  return value > 0 ? "ok" : "alert";
}

const COLUMNS: Array<{ key: PositionSortKey; label: string; numeric: boolean; hint?: string }> = [
  { key: "symbol", label: "Symbol", numeric: false },
  { key: "qty", label: "Quantity", numeric: true, hint: "Signed; negative is short" },
  { key: "avg_price", label: "Avg price", numeric: true },
  { key: "current_price", label: "Last price", numeric: true },
  { key: "market_value", label: "Market value", numeric: true, hint: "Derived: quantity × last price" },
  { key: "pnl", label: "P&L", numeric: true },
  { key: "sector", label: "Sector", numeric: false },
];

export function PortfolioView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Portfolio" />;
  return <PortfolioContent snapshot={snapshot} />;
}

function PortfolioContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const { portfolio } = snapshot;
  const rows = React.useMemo(() => toPositionRows(portfolio.positions), [portfolio.positions]);
  const [query, setQuery] = React.useState("");
  const [sort, setSort] = React.useState<SortState>({ key: "symbol", direction: "asc" });
  const visible = React.useMemo(
    () => sortPositions(filterPositions(rows, query), sort.key, sort.direction),
    [rows, query, sort],
  );
  const sectors = React.useMemo(() => sectorBreakdown(rows), [rows]);

  const toggleSort = (key: PositionSortKey) => {
    setSort((current) =>
      current.key === key
        ? { key, direction: current.direction === "asc" ? "desc" : "asc" }
        : { key, direction: key === "symbol" || key === "sector" ? "asc" : "desc" },
    );
  };

  return (
    <div className="grid grid-cols-[minmax(0,1fr)] gap-6">
      <ViewHeader
        title="Portfolio"
        description="Observed positions as published by the ledger, sector coverage, and post-gate planned targets. Planned targets are not holdings."
        ageLabel="Portfolio data age"
        timestamp={portfolio.as_of}
      />

      <MetricGrid label="Exposure and coverage">
        <MetricTile label="Gross exposure" value={formatPercent(portfolio.gross_exposure_pct)} detail="As published." />
        <MetricTile label="Net exposure" value={formatPercent(portfolio.net_exposure_pct, { signed: true })} detail="As published." />
        <MetricTile label="Observed positions" value={formatNumber(portfolio.positions.length, 0)} />
        <MetricTile
          label="Post-gate targets"
          value={formatNumber(portfolio.target_allocations.length, 0)}
          detail="Planned allocations after the gate. Not holdings."
        />
      </MetricGrid>

      <MetricGrid label="Profit and loss">
        <MetricTile
          label="Unrealised P&L"
          value={formatCurrency(snapshot.summary.unrealized_pnl)}
          tone={signTone(snapshot.summary.unrealized_pnl)}
          detail="Open positions at average cost. Not available unless every open share is explained by recorded fills."
        />
        <MetricTile
          label="Realised P&L"
          value={formatCurrency(snapshot.summary.realized_pnl)}
          tone={signTone(snapshot.summary.realized_pnl)}
          detail="Average-cost P&L from closing fills. Not available when any closing fill cannot be costed."
        />
        <MetricTile
          label="Fees"
          value={formatCurrency(snapshot.summary.fees)}
          detail="Recorded broker fees across published trades."
        />
        <MetricTile
          label="Net P&L"
          value={formatCurrency(snapshot.summary.net_pnl)}
          tone={signTone(snapshot.summary.net_pnl)}
          detail="Realised plus unrealised, less fees. Not available unless all three are known."
        />
      </MetricGrid>

      <section aria-labelledby="positions-heading" className="grid grid-cols-[minmax(0,1fr)] gap-4 rounded-container border border-border p-5 sm:p-6">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div className="grid gap-1">
            <h2 id="positions-heading" className="m-0 text-base font-medium">
              Holdings
            </h2>
            <p className="m-0 text-xs text-muted-foreground">
              Cost basis and P&L appear only when the ledger publishes them. Otherwise they read as not available.
            </p>
          </div>
          <div className="w-full sm:w-72">
            <label htmlFor="position-search" className="sr-only">
              Search positions by symbol or sector
            </label>
            <Input
              id="position-search"
              type="search"
              placeholder="Search symbol or sector"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              autoComplete="off"
              spellCheck={false}
            />
          </div>
        </div>

        {rows.length === 0 ? (
          <EmptyState title="No observed positions in this snapshot.">Nothing is inferred from targets or history.</EmptyState>
        ) : visible.length === 0 ? (
          <EmptyState title={`No positions match "${query.trim()}".`} />
        ) : (
          <div className="max-h-[520px] overflow-auto rounded-control border border-border" tabIndex={0} role="region" aria-label="Holdings table, scrollable">
            <Table className="min-w-[860px] text-sm">
              <caption className="sr-only">Observed positions. Use the column buttons to sort.</caption>
              <TableHeader className="sticky top-0 bg-card">
                <TableRow>
                  {COLUMNS.map((column) => {
                    const active = sort.key === column.key;
                    const ariaSort = active ? (sort.direction === "asc" ? "ascending" : "descending") : "none";
                    return (
                      <TableHead
                        key={column.key}
                        aria-sort={ariaSort}
                        className={cn(column.numeric && "text-right")}
                        title={column.hint}
                      >
                        <button
                          type="button"
                          onClick={() => toggleSort(column.key)}
                          className={cn(
                            "inline-flex items-center gap-1 rounded-sm uppercase tracking-[0.08em] hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring",
                            active && "text-foreground",
                          )}
                        >
                          {column.label}
                          <span aria-hidden="true">{active ? (sort.direction === "asc" ? "▲" : "▼") : "↕"}</span>
                        </button>
                      </TableHead>
                    );
                  })}
                </TableRow>
              </TableHeader>
              <TableBody>
                {visible.map((row, index) => (
                  <TableRow key={`${row.symbol}-${index}`}>
                    <TableCell className="font-medium">{row.symbol}</TableCell>
                    <TableCell className={cn("figures text-right", row.qty < 0 && "text-tone-alert")}>
                      {formatQuantity(row.qty)}
                    </TableCell>
                    <TableCell className="figures text-right">{formatCurrency(row.avg_price)}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(row.current_price)}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(row.market_value)}</TableCell>
                    <TableCell
                      className={cn(
                        "figures text-right",
                        row.pnl !== null && row.pnl > 0 && "text-tone-ok",
                        row.pnl !== null && row.pnl < 0 && "text-tone-alert",
                      )}
                    >
                      {formatCurrency(row.pnl)}
                    </TableCell>
                    <TableCell>{row.sector ?? <span className="text-muted-foreground">Unknown</span>}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section aria-labelledby="sector-heading" className="grid grid-cols-[minmax(0,1fr)] gap-4 rounded-container border border-border p-5 sm:p-6">
        <div className="grid gap-1">
          <h2 id="sector-heading" className="m-0 text-base font-medium">
            Sector breakdown
          </h2>
          <p className="m-0 text-xs text-muted-foreground">
            {sectors.classified} of {sectors.total} observed positions have a published sector. Shares are of gross
            market value across observed positions, not of equity. Positions without a sector are grouped under Unknown.
          </p>
        </div>
        {sectors.rows.length === 0 ? (
          <EmptyState title="No positions to classify." />
        ) : (
          <div className="overflow-x-auto rounded-control border border-border" tabIndex={0} role="region" aria-label="Sector breakdown, scrollable">
            <Table className="min-w-[640px] text-sm">
              <caption className="sr-only">Sector share of observed gross market value</caption>
              <TableHeader>
                <TableRow>
                  <TableHead>Sector</TableHead>
                  <TableHead className="text-right">Positions</TableHead>
                  <TableHead className="text-right">Gross market value</TableHead>
                  <TableHead>Share of gross</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {sectors.rows.map((row) => (
                  <TableRow key={row.sector}>
                    <TableCell>{row.isUnknown ? `${UNKNOWN_SECTOR} (no published sector)` : row.sector}</TableCell>
                    <TableCell className="figures text-right">{formatNumber(row.count, 0)}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(row.grossValue)}</TableCell>
                    <TableCell className="min-w-[160px]">
                      <div className="flex items-center gap-3">
                        <div aria-hidden="true" className="h-1.5 flex-1 rounded-full bg-accent">
                          <div
                            className={cn("h-full rounded-full", row.isUnknown ? "bg-tone-neutral" : "bg-foreground")}
                            style={{ width: `${Math.min(100, row.sharePct ?? 0)}%` }}
                          />
                        </div>
                        <span className="figures w-16 text-right">{row.sharePct === null ? NOT_AVAILABLE : formatPercent(row.sharePct, { digits: 1 })}</span>
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </section>

      <section aria-labelledby="targets-heading" className="grid grid-cols-[minmax(0,1fr)] gap-4 rounded-container border border-dashed border-border p-5 sm:p-6">
        <div className="flex flex-wrap items-center gap-3">
          <h2 id="targets-heading" className="m-0 text-base font-medium">
            Post-gate planned targets
          </h2>
          <span className="rounded-full border border-border px-2.5 py-0.5 text-[11px] uppercase tracking-[0.08em] text-muted-foreground">
            Planned, not holdings
          </span>
        </div>
        <p className="m-0 text-xs leading-relaxed text-muted-foreground">
          These allocations come from the cycle after the gate. They are not filled or held positions and are not
          included in the holdings above.
        </p>
        {portfolio.target_allocations.length === 0 ? (
          <EmptyState title="No post-gate targets published.">No planned allocations are shown for this snapshot.</EmptyState>
        ) : (
          <Card className="overflow-x-auto rounded-control border-border bg-transparent">
            <Table className="min-w-[560px] text-sm">
              <caption className="sr-only">Post-gate planned targets, not holdings</caption>
              <TableHeader>
                <TableRow>
                  <TableHead>Symbol</TableHead>
                  <TableHead className="text-right">Target quantity</TableHead>
                  <TableHead className="text-right">Planned allocation</TableHead>
                  <TableHead>Cycle</TableHead>
                  <TableHead>Basis</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {portfolio.target_allocations.map((target) => (
                  <TableRow key={`${target.cycle_id}-${target.symbol}`}>
                    <TableCell className="font-medium">{target.symbol}</TableCell>
                    <TableCell className="figures text-right">{formatQuantity(target.target_qty)}</TableCell>
                    <TableCell className="figures text-right">{formatPercent(target.allocation_pct)}</TableCell>
                    <TableCell className="figures" title={target.cycle_id}>
                      {shortId(target.cycle_id)}
                    </TableCell>
                    <TableCell className="text-xs uppercase tracking-[0.08em] text-muted-foreground">Post-gate plan</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </Card>
        )}
        <p className="m-0 text-xs text-muted-foreground">Portfolio as of {formatTimestamp(portfolio.as_of)}.</p>
      </section>

      <LimitationNotes codes={limitationsFor(snapshot, "portfolio")} />
    </div>
  );
}
