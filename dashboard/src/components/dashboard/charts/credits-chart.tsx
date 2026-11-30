"use client";

import * as React from "react";
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

import type { CreditsRow } from "@/lib/telemetry/derive";
import { formatNumber } from "@/lib/telemetry/format";

export interface CreditsChartProps {
  rows: CreditsRow[];
  reducedMotion: boolean;
}

const AXIS_STYLE = { fill: "rgb(244 244 240 / 0.66)", fontSize: 11 };
const GRID_STROKE = "rgb(145 137 137 / 0.2)";

/** Seats in pipeline order. Each session's bar stacks the four seats; a null seat leaves a gap, never zero. */
export const CREDIT_SERIES = [
  { key: "researcher", name: "Researcher", fill: "#f4f4f0" },
  { key: "pm", name: "PM", fill: "#9a9292" },
  { key: "risk_auditor", name: "Risk auditor", fill: "#e3b15c" },
  { key: "executor", name: "Executor", fill: "#8fb8a8" },
] as const;

/** Agent credits per trading session, stacked by seat. */
export default function CreditsChart({ rows, reducedMotion }: CreditsChartProps) {
  return (
    <ResponsiveContainer width="100%" height={280}>
      <BarChart data={rows} margin={{ top: 12, right: 16, bottom: 0, left: 0 }}>
        <CartesianGrid stroke={GRID_STROKE} vertical={false} />
        <XAxis dataKey="session" tick={AXIS_STYLE} tickLine={false} axisLine={{ stroke: GRID_STROKE }} minTickGap={24} />
        <YAxis tick={AXIS_STYLE} tickLine={false} axisLine={false} width={56} tickFormatter={(value: number) => formatNumber(value, 0)} />
        <Tooltip
          contentStyle={{ background: "#222221", border: "1px solid rgb(145 137 137 / 0.2)", borderRadius: 12, fontSize: 12 }}
          labelStyle={{ color: "#f4f4f0" }}
          formatter={(value) => formatNumber(typeof value === "number" ? value : Number(value), 2)}
        />
        <Legend wrapperStyle={{ fontSize: 12, color: "rgb(244 244 240 / 0.66)" }} />
        {CREDIT_SERIES.map((series) => (
          <Bar
            key={series.key}
            name={series.name}
            dataKey={series.key}
            stackId="credits"
            fill={series.fill}
            isAnimationActive={!reducedMotion}
          />
        ))}
      </BarChart>
    </ResponsiveContainer>
  );
}
