"use client";

import * as React from "react";
import useSWR from "swr";

import type { TelemetryApiSuccess, TelemetrySnapshot } from "@/lib/telemetry/types";
import { describeConnection, type ConnectionView } from "@/lib/telemetry/connection";

export const TELEMETRY_ENDPOINT = "/api/telemetry";
export const POLL_INTERVAL_MS = 30_000;

export class TelemetryRequestError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string) {
    super("telemetry request failed");
    this.name = "TelemetryRequestError";
    this.status = status;
    this.code = code;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/** A successful response plus the browser time it was received (last successful fetch, not data age). */
export type FetchedTelemetry = TelemetryApiSuccess & { fetchedAt: number };

async function fetchTelemetry(url: string): Promise<FetchedTelemetry> {
  const response = await fetch(url, {
    cache: "no-store",
    credentials: "same-origin",
    headers: { Accept: "application/json" },
  });
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const code = isRecord(body) && typeof body.code === "string" ? body.code : "request_failed";
    throw new TelemetryRequestError(response.status, code);
  }
  if (!isRecord(body) || body.ok !== true || !isRecord(body.snapshot)) {
    throw new TelemetryRequestError(response.status, "invalid_response");
  }
  return { ...(body as unknown as TelemetryApiSuccess), fetchedAt: Date.now() };
}

export interface TelemetryState {
  snapshot: TelemetrySnapshot | null;
  delivery: TelemetryApiSuccess["delivery"] | null;
  /** Last successful fetch time (ms since epoch). Separate from source data age. */
  lastSuccessAt: number | null;
  isLoading: boolean;
  /** Closed or generic error code of the most recent failed request; null after a success. */
  errorCode: string | null;
  connection: ConnectionView;
  refresh: () => void;
}

const TelemetryContext = React.createContext<TelemetryState | null>(null);

export function TelemetryProvider({ children }: { children: React.ReactNode }) {
  const { data, error, isLoading, mutate } = useSWR<FetchedTelemetry, TelemetryRequestError>(
    TELEMETRY_ENDPOINT,
    fetchTelemetry,
    {
      refreshInterval: POLL_INTERVAL_MS,
      // Keep the last good payload on screen while a later request fails; SWR retains `data`.
      keepPreviousData: true,
      dedupingInterval: 2_000,
      revalidateOnFocus: true,
      shouldRetryOnError: true,
    },
  );

  const hasData = data !== undefined;
  const errorCode = error ? error.code : null;
  const value = React.useMemo<TelemetryState>(
    () => ({
      snapshot: data?.snapshot ?? null,
      delivery: data?.delivery ?? null,
      lastSuccessAt: data?.fetchedAt ?? null,
      isLoading,
      errorCode,
      connection: describeConnection({ hasData, isLoading, errorCode }),
      refresh: () => {
        void mutate();
      },
    }),
    [data, errorCode, hasData, isLoading, mutate],
  );

  return <TelemetryContext.Provider value={value}>{children}</TelemetryContext.Provider>;
}

export function useTelemetry(): TelemetryState {
  const context = React.useContext(TelemetryContext);
  if (!context) throw new Error("useTelemetry must be used inside TelemetryProvider");
  return context;
}
