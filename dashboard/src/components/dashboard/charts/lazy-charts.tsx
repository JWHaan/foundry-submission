"use client";

import dynamic from "next/dynamic";

import { ChartSkeleton } from "../primitives";

// Recharts is heavy: both charts load only on the views that render them, never on the server, and
// reserve the same 280px height as the placeholder so layout does not jump.
export const LazyNavChart = dynamic(() => import("./nav-chart"), {
  ssr: false,
  loading: () => <ChartSkeleton label="Loading NAV chart" />,
});

export const LazyDrawdownChart = dynamic(() => import("./drawdown-chart"), {
  ssr: false,
  loading: () => <ChartSkeleton label="Loading drawdown chart" />,
});

export const LazyCreditsChart = dynamic(() => import("./credits-chart"), {
  ssr: false,
  loading: () => <ChartSkeleton label="Loading credits chart" />,
});
