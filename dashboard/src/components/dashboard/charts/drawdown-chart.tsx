"use client";

import * as React from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { ChartRow } from "@/lib/telemetry/derive";
import { formatPoints } from "@/lib/telemetry/format";

export interface DrawdownChartProps {
  rows: ChartRow[];
  reducedMotion: boolean;
}

export const DRAWDOWN_REFERENCE_LINES = [7, 10] as const;

const AXIS_STYLE = { fill: "rgb(244 244 240 / 0.66)", fontSize: 11 };
const GRID_STROKE = "rgb(145 137 137 / 0.2)";

/**
 * Drawdown from the running NAV peak, in percentage points. The axis is inverted so deeper drawdowns
 * extend downward; reference lines at 7 and 10 percentage points mark review thresholds.
 */
export default function DrawdownChart({ rows, reducedMotion }: DrawdownChartProps) {
  return (
    <ResponsiveContainer width="100%" height={280}>
      <AreaChart data={rows} margin={{ top: 12, right: 40, bottom: 0, left: 0 }}>
        <CartesianGrid stroke={GRID_STROKE} vertical={false} />
        <XAxis dataKey="session" tick={AXIS_STYLE} tickLine={false} axisLine={{ stroke: GRID_STROKE }} minTickGap={24} />
        <YAxis
          reversed
          domain={[0, (max: number) => Math.max(12, Math.ceil(max))]}
          tick={AXIS_STYLE}
          tickLine={false}
          axisLine={false}
          width={56}
          tickFormatter={(value: number) => `${value} pp`}
        />
        {DRAWDOWN_REFERENCE_LINES.map((level) => (
          <ReferenceLine
            key={level}
            y={level}
            stroke={level === 10 ? "#e7836f" : "#e3b15c"}
            strokeDasharray="6 4"
            label={{ value: `${level} pp`, position: "right", fill: "rgb(244 244 240 / 0.66)", fontSize: 11 }}
          />
        ))}
        <Tooltip
          contentStyle={{ background: "#222221", border: "1px solid rgb(145 137 137 / 0.2)", borderRadius: 12, fontSize: 12 }}
          labelStyle={{ color: "#f4f4f0" }}
          formatter={(value) => formatPoints(typeof value === "number" ? value : Number(value))}
        />
        <Area
          name="Drawdown"
          type="monotone"
          dataKey="drawdown"
          stroke="#e7836f"
          fill="#e7836f"
          fillOpacity={0.22}
          strokeWidth={1.75}
          connectNulls={false}
          isAnimationActive={!reducedMotion}
        />
      </AreaChart>
    </ResponsiveContainer>
  );
}
