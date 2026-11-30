"use client";

import * as React from "react";

import { EmptyState, LimitationNotes, MetricGrid, MetricTile, StatusPill } from "@/components/dashboard/primitives";
import { useTelemetry } from "@/components/dashboard/telemetry-provider";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import {
  formatCurrency,
  formatNumber,
  formatSlippage,
  formatTimestamp,
  NOT_AVAILABLE,
  shortId,
} from "@/lib/telemetry/format";
import type { TelemetrySnapshot, Trade, TradeKind } from "@/lib/telemetry/types";
import { cn } from "@/lib/utils";

import { ViewHeader, ViewPlaceholder, limitationsFor } from "./common";

export function TradesView() {
  const { snapshot } = useTelemetry();
  if (!snapshot) return <ViewPlaceholder title="Trades" />;
  return <TradesContent snapshot={snapshot} />;
}

type KindFilter = "all" | TradeKind;

const KIND_FILTERS: readonly { value: KindFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "strategy", label: "Strategy" },
  { value: "verification", label: "Verification" },
];

const KIND_LABEL: Record<TradeKind, { label: string; tone: "neutral" | "caution" }> = {
  strategy: { label: "Strategy", tone: "neutral" },
  verification: { label: "Verification", tone: "caution" },
};

export interface TradeTotals {
  count: number;
  bought: number;
  sold: number;
  /** Null when no trade in the set carries a recorded fee. */
  fees: number | null;
}

export function tradeTotals(trades: readonly Trade[]): TradeTotals {
  let bought = 0;
  let sold = 0;
  let fees: number | null = null;
  for (const trade of trades) {
    if (trade.side === "buy") bought += trade.notional;
    else sold += trade.notional;
    if (trade.fee !== null) fees = (fees ?? 0) + trade.fee;
  }
  return { count: trades.length, bought, sold, fees };
}

export function filterTrades(trades: readonly Trade[], kind: KindFilter, symbol: string): Trade[] {
  const needle = symbol.trim().toUpperCase();
  return trades.filter(
    (trade) => (kind === "all" || trade.kind === kind) && (needle === "" || trade.symbol.includes(needle)),
  );
}

function TradesContent({ snapshot }: { snapshot: TelemetrySnapshot }) {
  const [kind, setKind] = React.useState<KindFilter>("all");
  const [symbol, setSymbol] = React.useState("");
  const trades = React.useMemo(() => filterTrades(snapshot.trades, kind, symbol), [snapshot.trades, kind, symbol]);
  const totals = tradeTotals(trades);
  const timestamp = snapshot.sources.ledger.observed_at;

  return (
    <div className="grid gap-6">
      <ViewHeader
        title="Trades"
        description="Every filled broker order from the ledger, newest first: one row per order with its cumulative quantity and average fill price. Verification rows are pipeline test orders, not strategy trades."
        ageLabel="Ledger data age"
        timestamp={timestamp}
      />

      <MetricGrid label="Trade totals for the current filter">
        <MetricTile label="Orders filled" value={formatNumber(totals.count, 0)} detail="Rows matching the current filter." />
        <MetricTile label="Bought" value={formatCurrency(totals.count ? totals.bought : null)} detail="Total buy notional at fill prices." />
        <MetricTile label="Sold" value={formatCurrency(totals.count ? totals.sold : null)} detail="Total sell notional at fill prices, including short sales." />
        <MetricTile
          label="Fees"
          value={formatCurrency(totals.fees)}
          detail="Broker fees recorded by reconciliation, split across orders by notional."
        />
      </MetricGrid>

      <div className="flex flex-wrap items-center gap-3">
        <div role="group" aria-label="Filter by trade kind" className="flex gap-1 rounded-control border border-border p-1">
          {KIND_FILTERS.map((option) => (
            <button
              key={option.value}
              type="button"
              aria-pressed={kind === option.value}
              onClick={() => setKind(option.value)}
              className={cn(
                "rounded-control px-3 py-1 text-sm transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring",
                kind === option.value ? "bg-accent text-foreground" : "text-muted-foreground hover:bg-accent",
              )}
            >
              {option.label}
            </button>
          ))}
        </div>
        <label className="flex items-center gap-2 text-sm text-muted-foreground">
          Symbol
          <input
            type="search"
            value={symbol}
            onChange={(event) => setSymbol(event.target.value)}
            placeholder="e.g. AAPL"
            maxLength={15}
            className="w-32 rounded-control border border-border bg-transparent px-2 py-1 text-sm text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
          />
        </label>
      </div>

      {snapshot.trades.length === 0 ? (
        <EmptyState title="No trades published.">Filled orders appear here once the ledger records them.</EmptyState>
      ) : trades.length === 0 ? (
        <EmptyState title="No trades match this filter." />
      ) : (
        <div className="max-h-[640px] overflow-auto rounded-control border border-border" tabIndex={0} role="region" aria-label="Trades table, scrollable">
          <Table className="min-w-[1160px] whitespace-nowrap text-sm">
            <caption className="sr-only">Filled broker orders, newest first</caption>
            <TableHeader className="sticky top-0 bg-card">
              <TableRow>
                <TableHead>Filled</TableHead>
                <TableHead>Symbol</TableHead>
                <TableHead>Side</TableHead>
                <TableHead className="text-right">Qty</TableHead>
                <TableHead className="text-right">Avg price</TableHead>
                <TableHead className="text-right">Notional</TableHead>
                <TableHead className="text-right">Fee</TableHead>
                <TableHead
                  className="text-right"
                  title="Average-cost P&L from the part of this order that closed a position. Not available for opening orders or when the cost is unknown."
                >
                  Realised P&amp;L
                </TableHead>
                <TableHead className="text-right">Slippage</TableHead>
                <TableHead>Kind</TableHead>
                <TableHead>Cycle</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {trades.map((trade) => {
                const slippage = formatSlippage(trade.slippage_bps);
                const kindLabel = KIND_LABEL[trade.kind];
                return (
                  <TableRow key={trade.trade_id}>
                    <TableCell className="figures whitespace-nowrap">
                      {trade.observed_at ? formatTimestamp(trade.observed_at) : trade.session}
                    </TableCell>
                    <TableCell className="font-medium">{trade.symbol}</TableCell>
                    <TableCell className={cn("capitalize", trade.side === "sell" && "text-tone-caution")}>{trade.side}</TableCell>
                    <TableCell className="figures text-right">{formatNumber(trade.qty, 4)}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(trade.avg_price)}</TableCell>
                    <TableCell className="figures text-right">{formatCurrency(trade.notional)}</TableCell>
                    <TableCell className="figures text-right">{trade.fee === null ? NOT_AVAILABLE : formatCurrency(trade.fee)}</TableCell>
                    <TableCell
                      className={cn(
                        "figures text-right",
                        trade.realized_pnl !== null && trade.realized_pnl > 0 && "text-tone-ok",
                        trade.realized_pnl !== null && trade.realized_pnl < 0 && "text-tone-alert",
                      )}
                    >
                      {formatCurrency(trade.realized_pnl)}
                    </TableCell>
                    <TableCell className={cn("figures text-right", slippage.direction === "adverse" && "text-tone-alert")}>
                      {slippage.text}
                    </TableCell>
                    <TableCell>
                      <StatusPill tone={kindLabel.tone}>{kindLabel.label}</StatusPill>
                    </TableCell>
                    <TableCell className="figures text-muted-foreground" title={trade.cycle_id}>
                      {trade.session} · {shortId(trade.cycle_id)}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}

      <LimitationNotes codes={limitationsFor(snapshot, "trades")} />
    </div>
  );
}
