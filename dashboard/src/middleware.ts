import { NextResponse, type NextRequest } from "next/server";

import { readAuthConfig, unauthorizedResponse, unconfiguredResponse, verifyBasicAuthorization } from "@/lib/auth/basic-auth";

// First line of defense: every path (pages, API, Next assets) requires Basic auth.
// Missing or malformed configuration denies access. Route handlers and layouts repeat the check
// (defense in depth), so a middleware bypass alone cannot expose telemetry.
export async function middleware(request: NextRequest): Promise<Response> {
  const auth = readAuthConfig(process.env);
  if (auth.status !== "configured") return unconfiguredResponse();

  const allowed = await verifyBasicAuthorization(request.headers.get("authorization"), auth.config);
  if (!allowed) return unauthorizedResponse();

  return NextResponse.next();
}

export const config = {
  matcher: ["/:path*"],
};
