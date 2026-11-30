import { headers } from "next/headers";
import { notFound } from "next/navigation";
import type { ReactNode } from "react";

import { DashboardShell } from "@/components/dashboard/shell";
import { readAuthConfig, verifyBasicAuthorization } from "@/lib/auth/basic-auth";
import { readSourceConfig } from "@/lib/server/config";

// Defense in depth: middleware already requires Basic auth. This layout repeats the check on the
// server, so every dashboard page is unreachable without valid credentials even if middleware is
// bypassed. Failure renders no data (404), and the response is never cached.
export const dynamic = "force-dynamic";

export default async function DashboardLayout({ children }: { children: ReactNode }) {
  const auth = readAuthConfig(process.env);
  const requestHeaders = await headers();
  const allowed =
    auth.status === "configured" && (await verifyBasicAuthorization(requestHeaders.get("authorization"), auth.config));
  if (!allowed) notFound();

  // Known before any data loads, so synthetic mode is marked on first paint, not only after fetch.
  const sampleConfigured = readSourceConfig(process.env).kind === "sample";
  return <DashboardShell sampleConfigured={sampleConfigured}>{children}</DashboardShell>;
}
