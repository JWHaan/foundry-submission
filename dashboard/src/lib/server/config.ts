import "server-only";

import path from "node:path";

// Snapshot-source environment contract (server-only; none use the NEXT_PUBLIC_ prefix).
// Basic-auth variables (FOUNDRY_DASHBOARD_USER / FOUNDRY_DASHBOARD_PASSWORD) live in
// src/lib/auth/basic-auth.ts so Edge middleware can read them.
//
//   Exactly one snapshot source must be configured:
//   FOUNDRY_SNAPSHOT_DIR          Absolute path to a private local directory containing manifest.json
//                                 and snapshot.<sha256>.json. Never served directly.
//   FOUNDRY_AZURE_BLOB_BASE_URL   https://<account>.blob.core.windows.net/<container> (no query string)
//   FOUNDRY_AZURE_READ_SAS        Read-only container/blob SAS query string (sp=r or sp=rl only).
//                                 Used only in server-side fetches; never sent to the browser.
//   FOUNDRY_SAMPLE_MODE=1         Explicit bundled synthetic fixture, always labelled synthetic.
//                                 Never used as a silent fallback for a failed live source.

export const ENV = {
  snapshotDir: "FOUNDRY_SNAPSHOT_DIR",
  azureBaseUrl: "FOUNDRY_AZURE_BLOB_BASE_URL",
  azureReadSas: "FOUNDRY_AZURE_READ_SAS",
  sampleMode: "FOUNDRY_SAMPLE_MODE",
} as const;

export type SourceConfig =
  | { kind: "local"; directory: string }
  | { kind: "azure"; baseUrl: URL; sas: string }
  | { kind: "sample" }
  | { kind: "error"; code: "not_configured" | "config_invalid" };

const AZURE_HOST = /^[a-z0-9]{3,24}\.blob\.core\.windows\.net$/;
const AZURE_CONTAINER = /^\/[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$/;
const SAS_CHARS = /^[A-Za-z0-9%&=._~+\-:/*]{8,2048}$/;

function parseAzure(baseText: string, sasText: string): SourceConfig {
  let baseUrl: URL;
  try {
    baseUrl = new URL(baseText.replace(/\/+$/, ""));
  } catch {
    return { kind: "error", code: "config_invalid" };
  }
  const validBase =
    baseUrl.protocol === "https:" &&
    AZURE_HOST.test(baseUrl.hostname) &&
    baseUrl.port === "" &&
    baseUrl.username === "" &&
    baseUrl.password === "" &&
    baseUrl.search === "" &&
    baseUrl.hash === "" &&
    AZURE_CONTAINER.test(baseUrl.pathname);
  if (!validBase) return { kind: "error", code: "config_invalid" };

  const sas = sasText.startsWith("?") ? sasText.slice(1) : sasText;
  if (!SAS_CHARS.test(sas)) return { kind: "error", code: "config_invalid" };
  const parameters = new URLSearchParams(sas);
  const permissions = parameters.get("sp");
  const resource = parameters.get("sr");
  if (
    (permissions !== "r" && permissions !== "rl") ||
    (resource !== "c" && resource !== "b") ||
    parameters.has("ss") ||
    parameters.has("srt") ||
    !sas.includes("sig=")
  ) {
    return { kind: "error", code: "config_invalid" };
  }
  return { kind: "azure", baseUrl: new URL(baseUrl.href), sas };
}

/** Resolves the single configured snapshot source. Multiple or partial settings are rejected. */
export function readSourceConfig(env: Record<string, string | undefined>): SourceConfig {
  const directory = env[ENV.snapshotDir];
  const azureBase = env[ENV.azureBaseUrl];
  const azureSas = env[ENV.azureReadSas];
  const sample = env[ENV.sampleMode];

  const azureConfigured = Boolean(azureBase || azureSas);
  const sampleRequested = sample !== undefined && sample !== "";
  if (sampleRequested && sample !== "1") return { kind: "error", code: "config_invalid" };
  const modes = [Boolean(directory), azureConfigured, sample === "1"].filter(Boolean).length;
  if (modes === 0) return { kind: "error", code: "not_configured" };
  if (modes > 1) return { kind: "error", code: "config_invalid" };

  if (directory) {
    if (!path.isAbsolute(directory) || directory.length > 1024 || directory.includes("\u0000")) {
      return { kind: "error", code: "config_invalid" };
    }
    return { kind: "local", directory: path.normalize(directory) };
  }
  if (azureConfigured) {
    if (!azureBase || !azureSas) return { kind: "error", code: "config_invalid" };
    return parseAzure(azureBase, azureSas);
  }
  return { kind: "sample" };
}
