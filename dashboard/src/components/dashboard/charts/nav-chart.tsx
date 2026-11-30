"use client";

import * as React from "react";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { ChartRow } from "@/lib/telemetry/derive";
import { formatPercent } from "@/lib/telemetry/format";

export interface NavChartProps {
  rows: ChartRow[];
  showBenchmark: boolean;
  reducedMotion: boolean;
}

const AXIS_STYLE = { fill: "rgb(244 244 240 / 0.66)", fontSize: 11 };
const GRID_STROKE = "rgb(145 137 137 / 0.2)";

/** NAV change (cumulative, percentage points) against SPY, when the benchmark series is published. */
export default function NavChart({ rows, showBenchmark, reducedMotion }: NavChartProps) {
  return (
    <ResponsiveContainer width="100%" height={280}>
      <LineChart data={rows} margin={{ top: 12, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid stroke={GRID_STROKE} vertical={false} />
        <XAxis dataKey="session" tick={AXIS_STYLE} tickLine={false} axisLine={{ stroke: GRID_STROKE }} minTickGap={24} />
        <YAxis
          tick={AXIS_STYLE}
          tickLine={false}
          axisLine={false}
          width={56}
          tickFormatter={(value: number) => formatPercent(value, { digits: 1 })}
        />
        <ReferenceLine y={0} stroke="rgb(244 244 240 / 0.3)" />
        <Tooltip
          contentStyle={{ background: "#222221", border: "1px solid rgb(145 137 137 / 0.2)", borderRadius: 12, fontSize: 12 }}
          labelStyle={{ color: "#f4f4f0" }}
          formatter={(value) => formatPercent(typeof value === "number" ? value : Number(value), { signed: true })}
        />
        <Legend wrapperStyle={{ fontSize: 12, color: "rgb(244 244 240 / 0.66)" }} />
        <Line
          name="NAV change"
          type="monotone"
          dataKey="nav"
          stroke="#f4f4f0"
          strokeWidth={2}
          dot={false}
          connectNulls={false}
          isAnimationActive={!reducedMotion}
        />
        {showBenchmark ? (
          <Line
            name="SPY"
            type="monotone"
            dataKey="spy"
            stroke="#9a9292"
            strokeWidth={1.5}
            strokeDasharray="4 4"
            dot={false}
            connectNulls={false}
            isAnimationActive={!reducedMotion}
          />
        ) : null}
      </LineChart>
    </ResponsiveContainer>
  );
}
