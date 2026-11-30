// Data age is computed from SOURCE timestamps (the section's as_of / observed_at), never from
// published_at. Republishing old data therefore never makes it look fresh.

/** Source data older than this (strictly greater) is shown as stale (amber). */
export const STALE_AFTER_MS = 5 * 60 * 1000;
/** Timestamps this far ahead of the browser clock are treated as invalid (clock skew allowance). */
export const FUTURE_TOLERANCE_MS = 60 * 1000;

export type AgeState = "fresh" | "stale" | "unknown";
export type AgeReason = "missing" | "future" | "unparseable" | null;

export interface AgeInfo {
  state: AgeState;
  /** Non-negative age in milliseconds; null when unknown. */
  ageMs: number | null;
  reason: AgeReason;
}

export function classifyAge(sourceTimestamp: string | null | undefined, nowMs: number): AgeInfo {
  if (!sourceTimestamp) return { state: "unknown", ageMs: null, reason: "missing" };
  const observed = Date.parse(sourceTimestamp);
  if (!Number.isFinite(observed)) return { state: "unknown", ageMs: null, reason: "unparseable" };
  const rawAge = nowMs - observed;
  if (rawAge < -FUTURE_TOLERANCE_MS) return { state: "unknown", ageMs: null, reason: "future" };
  const ageMs = Math.max(0, rawAge);
  return { state: ageMs > STALE_AFTER_MS ? "stale" : "fresh", ageMs, reason: null };
}

/** Latest valid timestamp among the given values, or null when none is valid. */
export function latestTimestamp(values: ReadonlyArray<string | null | undefined>): string | null {
  let latest: string | null = null;
  let latestMs = Number.NEGATIVE_INFINITY;
  for (const value of values) {
    if (!value) continue;
    const ms = Date.parse(value);
    if (Number.isFinite(ms) && ms > latestMs) {
      latest = value;
      latestMs = ms;
    }
  }
  return latest;
}
