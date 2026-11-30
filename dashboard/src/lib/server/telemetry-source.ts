import "server-only";

import { createHash } from "node:crypto";
import { constants as fsConstants } from "node:fs";
import { lstat, open, stat } from "node:fs/promises";
import path from "node:path";

import { ContractValidationError, parseManifest, parseSnapshot } from "@/lib/telemetry/contract";
import {
  MAX_MANIFEST_BYTES,
  MAX_SNAPSHOT_BYTES,
  type Manifest,
  type TelemetryErrorCode,
  type TelemetrySnapshot,
} from "@/lib/telemetry/types";

import { readSourceConfig, type SourceConfig } from "./config";
import syntheticFixture from "../../../contract/fixtures/synthetic.json";

export const MANIFEST_NAME = "manifest.json";
const FETCH_TIMEOUT_MS = 10_000;

export type DeliveryKind = "local" | "azure" | "sample";

export type TelemetryLoadResult =
  | { ok: true; delivery: DeliveryKind; snapshot: TelemetrySnapshot }
  | { ok: false; code: TelemetryErrorCode };

/** Internal error carrying only a closed code. Messages and paths never leave the server. */
class LoadError extends Error {
  readonly code: TelemetryErrorCode;

  constructor(code: TelemetryErrorCode) {
    super(code);
    this.name = "LoadError";
    this.code = code;
  }
}

type ByteSource = (name: string, maxBytes: number) => Promise<Uint8Array | null>;

export interface LoadOptions {
  env?: Record<string, string | undefined>;
  fetchImpl?: typeof fetch;
}

/**
 * Loads the latest published snapshot from the single configured source.
 *
 * Verification order: manifest (bounded size, schema), snapshot bytes (bounded size, exact
 * SHA-256 equal to the manifest and to the filename), JSON + schema, then metadata consistency.
 * Failure never falls back to the bundled sample; sample mode must be requested explicitly.
 */
export async function loadTelemetry(options: LoadOptions = {}): Promise<TelemetryLoadResult> {
  const config = readSourceConfig(options.env ?? process.env);
  try {
    switch (config.kind) {
      case "error":
        return { ok: false, code: config.code };
      case "sample":
        return { ok: true, delivery: "sample", snapshot: parseSnapshot(syntheticFixture) };
      case "local":
        return await loadFrom(readLocalFile(config.directory), "local");
      case "azure":
        return await loadFrom(readAzureBlob(config, options.fetchImpl ?? fetch), "azure");
    }
  } catch (error) {
    return { ok: false, code: codeFor(error) };
  }
}

async function loadFrom(readBytes: ByteSource, delivery: DeliveryKind): Promise<TelemetryLoadResult> {
  const manifestBytes = await readBytes(MANIFEST_NAME, MAX_MANIFEST_BYTES);
  if (manifestBytes === null) throw new LoadError("source_unavailable");
  const manifest = parseManifestBytes(manifestBytes);
  assertSnapshotName(manifest);

  // The filename must name the digest it is expected to have before anything is fetched...
  if (manifest.snapshot !== `snapshot.${manifest.sha256}.json`) throw new LoadError("hash_mismatch");

  const snapshotBytes = await readBytes(manifest.snapshot, MAX_SNAPSHOT_BYTES);
  if (snapshotBytes === null) throw new LoadError("snapshot_missing");

  // ...and the exact bytes must hash to it.
  const actual = createHash("sha256").update(snapshotBytes).digest("hex");
  if (actual !== manifest.sha256) throw new LoadError("hash_mismatch");

  let snapshot: TelemetrySnapshot;
  try {
    snapshot = parseSnapshot(parseJson(snapshotBytes, "snapshot_invalid"));
  } catch (error) {
    if (error instanceof LoadError) throw error;
    throw new LoadError("snapshot_invalid");
  }
  assertMetadata(manifest, snapshot);
  return { ok: true, delivery, snapshot };
}

function parseManifestBytes(bytes: Uint8Array): Manifest {
  try {
    return parseManifest(parseJson(bytes, "manifest_invalid"));
  } catch (error) {
    if (error instanceof LoadError || error instanceof ContractValidationError) throw new LoadError("manifest_invalid");
    throw error;
  }
}

function assertSnapshotName(manifest: Manifest): void {
  if (path.basename(manifest.snapshot) !== manifest.snapshot) throw new LoadError("manifest_invalid");
}

function assertMetadata(manifest: Manifest, snapshot: TelemetrySnapshot): void {
  if (
    snapshot.schema_version !== manifest.schema_version ||
    Date.parse(snapshot.published_at) !== Date.parse(manifest.published_at)
  ) {
    throw new LoadError("metadata_mismatch");
  }
}

function parseJson(bytes: Uint8Array, code: TelemetryErrorCode): unknown {
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) as unknown;
  } catch {
    throw new LoadError(code);
  }
}

function codeFor(error: unknown): TelemetryErrorCode {
  if (error instanceof LoadError) return error.code;
  if (error instanceof ContractValidationError) return "snapshot_invalid";
  if (error instanceof DOMException && (error.name === "TimeoutError" || error.name === "AbortError")) {
    return "source_timeout";
  }
  return "source_unavailable";
}

/** Reads a fixed-name file from the configured private directory. Symlinks and non-files are refused. */
function readLocalFile(directory: string): ByteSource {
  return async (name, maxBytes) => {
    if (path.basename(name) !== name) throw new LoadError("manifest_invalid");
    const directoryStat = await stat(directory).catch(() => null);
    if (!directoryStat?.isDirectory()) throw new LoadError("source_unavailable");

    const filePath = path.join(directory, name);
    const entry = await lstat(filePath).catch((error: NodeJS.ErrnoException) => {
      if (error.code === "ENOENT") return null;
      throw new LoadError("source_unavailable");
    });
    if (entry === null) return null;
    if (!entry.isFile()) throw new LoadError("source_unavailable");
    if (entry.size > maxBytes) throw new LoadError("too_large");

    const handle = await open(filePath, fsConstants.O_RDONLY | (fsConstants.O_NOFOLLOW ?? 0));
    try {
      const bytes = await handle.readFile();
      if (bytes.length > maxBytes) throw new LoadError("too_large");
      return new Uint8Array(bytes);
    } finally {
      await handle.close();
    }
  };
}

/**
 * Fetches a named blob from the fixed Azure container with the read-only SAS. Redirects are refused
 * so the SAS can never be forwarded, the response is size-bounded while streaming, and the request
 * is time-bounded.
 */
function readAzureBlob(config: Extract<SourceConfig, { kind: "azure" }>, fetchImpl: typeof fetch): ByteSource {
  return async (name, maxBytes) => {
    if (!/^(manifest\.json|snapshot\.[a-f0-9]{64}\.json)$/.test(name)) throw new LoadError("manifest_invalid");
    const url = new URL(config.baseUrl.href);
    url.pathname = `${config.baseUrl.pathname.replace(/\/$/, "")}/${name}`;
    url.search = config.sas;

    const response = await fetchImpl(url, {
      method: "GET",
      redirect: "error",
      cache: "no-store",
      credentials: "omit",
      referrerPolicy: "no-referrer",
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    });
    if (response.status === 404) return null;
    if (!response.ok || response.redirected) throw new LoadError("source_unavailable");

    const declared = Number(response.headers.get("content-length") ?? "0");
    if (Number.isFinite(declared) && declared > maxBytes) {
      await response.body?.cancel().catch(() => undefined);
      throw new LoadError("too_large");
    }
    return readBounded(response, maxBytes);
  };
}

async function readBounded(response: Response, maxBytes: number): Promise<Uint8Array> {
  if (!response.body) return new Uint8Array();
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => undefined);
      throw new LoadError("too_large");
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}
