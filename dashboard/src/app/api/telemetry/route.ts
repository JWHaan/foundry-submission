import { headers } from "next/headers";
import { NextResponse } from "next/server";

import { readAuthConfig, unauthorizedResponse, unconfiguredResponse, verifyBasicAuthorization } from "@/lib/auth/basic-auth";
import { loadTelemetry } from "@/lib/server/telemetry-source";
import type { TelemetryApiFailure, TelemetryApiSuccess } from "@/lib/telemetry/types";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";
export const fetchCache = "force-no-store";

// Same-origin, authenticated, private JSON. No CORS headers are emitted, so cross-origin
// browsers cannot read the response even with credentials.
const PRIVATE_HEADERS = {
  "Cache-Control": "private, no-store, max-age=0",
  "Content-Type": "application/json; charset=utf-8",
  Vary: "Authorization",
  "X-Robots-Tag": "noindex, nofollow, noarchive",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
};

export async function GET(): Promise<Response> {
  const auth = readAuthConfig(process.env);
  if (auth.status !== "configured") return unconfiguredResponse();

  const requestHeaders = await headers();
  const allowed = await verifyBasicAuthorization(requestHeaders.get("authorization"), auth.config);
  if (!allowed) return unauthorizedResponse();

  const result = await loadTelemetry();
  if (!result.ok) {
    const failure: TelemetryApiFailure = { ok: false, error: "telemetry_unavailable", code: result.code };
    return NextResponse.json(failure, { status: 503, headers: PRIVATE_HEADERS });
  }
  const success: TelemetryApiSuccess = { ok: true, delivery: result.delivery, snapshot: result.snapshot };
  return NextResponse.json(success, { status: 200, headers: PRIVATE_HEADERS });
}
