// Deterministic formatting: fixed locale and UTC so server and client render identical text
// (no hydration mismatch). Null inputs always render NOT_AVAILABLE, never zero.

export const NOT_AVAILABLE = "Not available";

const USD = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatCurrency(value: number | null): string {
  return value === null ? NOT_AVAILABLE : USD.format(value);
}

export function formatNumber(value: number | null, maximumFractionDigits = 2): string {
  if (value === null) return NOT_AVAILABLE;
  return new Intl.NumberFormat("en-US", { maximumFractionDigits, minimumFractionDigits: 0 }).format(value);
}

export function formatSigned(value: number | null, maximumFractionDigits = 2): string {
  if (value === null) return NOT_AVAILABLE;
  return new Intl.NumberFormat("en-US", {
    maximumFractionDigits,
    minimumFractionDigits: 0,
    signDisplay: "exceptZero",
  }).format(value);
}

/** Percent value already expressed in percentage points (e.g. 3.18 means 3.18%). */
export function formatPercent(value: number | null, options: { signed?: boolean; digits?: number } = {}): string {
  if (value === null) return NOT_AVAILABLE;
  const digits = options.digits ?? 2;
  const body = new Intl.NumberFormat("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
    signDisplay: options.signed ? "exceptZero" : "auto",
  }).format(value);
  return `${body}%`;
}

/** Drawdown and max-drawdown magnitudes, in percentage points. */
export function formatPoints(value: number | null, digits = 2): string {
  if (value === null) return NOT_AVAILABLE;
  return `${new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(value)} pp`;
}

/** Slippage in basis points; positive is adverse (paid more than the reference price). */
export function formatSlippage(value: number | null): { text: string; direction: "adverse" | "favourable" | "flat" | null } {
  if (value === null) return { text: NOT_AVAILABLE, direction: null };
  const rounded = Math.round(value * 100) / 100;
  if (rounded > 0) {
    return { text: `+${formatNumber(rounded, 2)} bps`, direction: "adverse" };
  }
  if (rounded < 0) {
    return { text: `${formatNumber(rounded, 2)} bps`, direction: "favourable" };
  }
  return { text: "0 bps", direction: "flat" };
}

export function formatQuantity(value: number | null): string {
  return formatSigned(value, 4);
}

/** `2026-11-20 15:00:00 UTC` */
export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return NOT_AVAILABLE;
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return NOT_AVAILABLE;
  return `${new Date(ms).toISOString().replace("T", " ").slice(0, 19)} UTC`;
}

/** `15:00:00 UTC` */
export function formatClock(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return "--:--:-- UTC";
  return `${new Date(ms).toISOString().slice(11, 19)} UTC`;
}

/** Compact age such as `45s`, `4m 59s`, `1h 02m`, `2d 03h`. */
export function formatAge(ageMs: number | null): string {
  if (ageMs === null || !Number.isFinite(ageMs)) return NOT_AVAILABLE;
  const totalSeconds = Math.floor(Math.max(0, ageMs) / 1000);
  const days = Math.floor(totalSeconds / 86_400);
  const hours = Math.floor((totalSeconds % 86_400) / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (days > 0) return `${days}d ${String(hours).padStart(2, "0")}h`;
  if (hours > 0) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (minutes > 0) return `${minutes}m ${String(seconds).padStart(2, "0")}s`;
  return `${seconds}s`;
}

/** Shortens opaque public IDs for display; the full ID remains in a title/aria label. */
export function shortId(id: string): string {
  return id.length > 12 ? `${id.slice(0, 12)}…` : id;
}
