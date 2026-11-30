import { createHash } from "node:crypto";
import { mkdtemp, mkdir, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { loadTelemetry } from "@/lib/server/telemetry-source";
import { readSourceConfig } from "@/lib/server/config";
import { MAX_MANIFEST_BYTES, MAX_SNAPSHOT_BYTES } from "@/lib/telemetry/types";

const SYNTHETIC = await readFile(join(process.cwd(), "contract", "fixtures", "synthetic.json"));
const SHA_PATTERN = /^[a-f0-9]{64}$/;

function sha(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

function manifestFor(snapshotBytes: Uint8Array, publishedAt = "2026-11-20T15:00:00Z", overrides: Record<string, unknown> = {}) {
  const digest = sha(snapshotBytes);
  return Buffer.from(
    JSON.stringify({ schema_version: "1", snapshot: `snapshot.${digest}.json`, sha256: digest, published_at: publishedAt, ...overrides }),
  );
}

describe("source configuration", () => {
  it("requires exactly one source", () => {
    expect(readSourceConfig({})).toEqual({ kind: "error", code: "not_configured" });
    expect(readSourceConfig({ FOUNDRY_SNAPSHOT_DIR: "/abs/dir", FOUNDRY_SAMPLE_MODE: "1" })).toEqual({
      kind: "error",
      code: "config_invalid",
    });
  });

  it("requires absolute local directories", () => {
    expect(readSourceConfig({ FOUNDRY_SNAPSHOT_DIR: "relative/dir" })).toEqual({ kind: "error", code: "config_invalid" });
  });

  it("accepts only fixed Azure hostnames over HTTPS with read-only SAS", () => {
    const base = "https://fooaccount.blob.core.windows.net/telemetry";
    expect(readSourceConfig({ FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sv=2024&sp=r&sr=c&sig=abc123" }).kind).toBe("azure");
    expect(readSourceConfig({ FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "?sv=2024&sp=rl&sr=c&sig=abc123" }).kind).toBe("azure");
    const rejected = [
      { FOUNDRY_AZURE_BLOB_BASE_URL: "http://fooaccount.blob.core.windows.net/telemetry", FOUNDRY_AZURE_READ_SAS: "sp=r&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: "https://evil.example.com/telemetry", FOUNDRY_AZURE_READ_SAS: "sp=r&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: `${base}?sig=leak`, FOUNDRY_AZURE_READ_SAS: "sp=r&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: "https://user:pw@fooaccount.blob.core.windows.net/telemetry", FOUNDRY_AZURE_READ_SAS: "sp=r&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sp=rw&sr=c&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sp=l&sr=c&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sp=rrr&sr=c&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sp=r&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sp=r&ss=b&srt=sco&sig=abc123" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: "sp=r&sr=c" },
      { FOUNDRY_AZURE_BLOB_BASE_URL: base },
    ];
    for (const env of rejected) {
      expect(readSourceConfig(env)).toEqual({ kind: "error", code: "config_invalid" });
    }
  });
});

describe("local snapshot directory", () => {
  let directory: string;

  beforeEach(async () => {
    directory = await mkdtemp(join(tmpdir(), "foundry-dashboard-test-"));
  });

  afterEach(async () => {
    await rm(directory, { recursive: true, force: true });
  });

  const env = () => ({ FOUNDRY_SNAPSHOT_DIR: directory });

  async function publish(snapshotBytes: Uint8Array, manifest: Buffer) {
    const name = `snapshot.${sha(snapshotBytes)}.json`;
    await writeFile(join(directory, name), snapshotBytes);
    await writeFile(join(directory, "manifest.json"), manifest);
    return name;
  }

  it("loads a verified snapshot and reports the local delivery", async () => {
    await publish(SYNTHETIC, manifestFor(SYNTHETIC));
    const result = await loadTelemetry({ env: env() });
    expect(result).toMatchObject({ ok: true, delivery: "local" });
    if (result.ok) expect(result.snapshot.mode).toBe("synthetic");
  });

  it("rejects a snapshot whose bytes do not match the manifest digest", async () => {
    const name = await publish(SYNTHETIC, manifestFor(SYNTHETIC));
    await writeFile(join(directory, name), Buffer.concat([SYNTHETIC, Buffer.from("\n")]));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "hash_mismatch" });
  });

  it("rejects a manifest whose snapshot name disagrees with its digest", async () => {
    const digest = sha(SYNTHETIC);
    await writeFile(join(directory, `snapshot.${digest}.json`), SYNTHETIC);
    const bad = Buffer.from(
      JSON.stringify({ schema_version: "1", snapshot: `snapshot.${"0".repeat(64)}.json`, sha256: digest, published_at: "2026-11-20T15:00:00Z" }),
    );
    await writeFile(join(directory, "manifest.json"), bad);
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "hash_mismatch" });
  });

  it.each([
    ["path traversal filename", { snapshot: "../snapshot.json" }],
    ["unexpected extra manifest field", { path: "/private/x" }],
    ["uppercase digest", { sha256: "A".repeat(64) }],
  ])("rejects manifest with %s", async (_name, overrides) => {
    const bytes = manifestFor(SYNTHETIC, "2026-11-20T15:00:00Z", overrides);
    await writeFile(join(directory, "manifest.json"), bytes);
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "manifest_invalid" });
  });

  it("rejects malformed JSON in the manifest", async () => {
    await writeFile(join(directory, "manifest.json"), "{not json");
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "manifest_invalid" });
  });

  it("reports a missing manifest as source unavailable, not as sample data", async () => {
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "source_unavailable" });
  });

  it("reports a missing snapshot file", async () => {
    await writeFile(join(directory, "manifest.json"), manifestFor(SYNTHETIC));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "snapshot_missing" });
  });

  it("refuses an oversized manifest before parsing it", async () => {
    await writeFile(join(directory, "manifest.json"), Buffer.alloc(MAX_MANIFEST_BYTES + 1, 0x20));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "too_large" });
  });

  it("refuses an oversized snapshot before hashing it", async () => {
    const huge = Buffer.alloc(MAX_SNAPSHOT_BYTES + 1, 0x20);
    const name = `snapshot.${sha(huge)}.json`;
    await writeFile(join(directory, name), huge);
    await writeFile(join(directory, "manifest.json"), manifestFor(huge));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "too_large" });
  });

  it("refuses a manifest that is a symlink", async () => {
    const real = join(directory, "real-manifest.json");
    await writeFile(real, manifestFor(SYNTHETIC));
    await symlink(real, join(directory, "manifest.json"));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "source_unavailable" });
  });

  it("refuses a directory where the manifest should be", async () => {
    await mkdir(join(directory, "manifest.json"));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "source_unavailable" });
  });

  it("reports a missing configured directory as unavailable and does not fall back to sample data", async () => {
    const missing = join(directory, "absent");
    const result = await loadTelemetry({ env: { FOUNDRY_SNAPSHOT_DIR: missing } });
    expect(result).toEqual({ ok: false, code: "source_unavailable" });
  });

  it("rejects snapshots that fail the schema even when the digest matches", async () => {
    const tampered = Buffer.from(SYNTHETIC.toString("utf8").replace('"schema_version": "1"', '"schema_version": "1", "extra": true'));
    await publish(tampered, manifestFor(tampered));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "snapshot_invalid" });
  });

  it("rejects metadata mismatches between manifest and snapshot", async () => {
    await publish(SYNTHETIC, manifestFor(SYNTHETIC, "2026-11-19T15:00:00Z"));
    expect(await loadTelemetry({ env: env() })).toEqual({ ok: false, code: "metadata_mismatch" });
  });

  it("never reports sample data when a live source fails", async () => {
    const result = await loadTelemetry({ env: { FOUNDRY_SNAPSHOT_DIR: join(directory, "nope") } });
    expect(result.ok).toBe(false);
  });

  it("does not include paths or raw messages in failure results", async () => {
    const result = await loadTelemetry({ env: { FOUNDRY_SNAPSHOT_DIR: join(directory, "nope") } });
    expect(JSON.stringify(result)).not.toContain(directory);
  });
});

describe("explicit sample mode", () => {
  it("serves the bundled synthetic fixture only when requested", async () => {
    const result = await loadTelemetry({ env: { FOUNDRY_SAMPLE_MODE: "1" } });
    expect(result).toMatchObject({ ok: true, delivery: "sample" });
    if (result.ok) expect(result.snapshot.mode).toBe("synthetic");
  });

  it("is not used when sample mode is not requested", async () => {
    expect(await loadTelemetry({ env: {} })).toEqual({ ok: false, code: "not_configured" });
  });
});

describe("azure blob source (fake fetch)", () => {
  const base = "https://fooaccount.blob.core.windows.net/telemetry";
  const sas = "sv=2024-11-04&sp=r&sr=c&sig=TESTSIGNATURE";
  const env = { FOUNDRY_AZURE_BLOB_BASE_URL: base, FOUNDRY_AZURE_READ_SAS: sas };

  function responder(files: Record<string, Uint8Array | "404" | "redirect">) {
    return vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
      const url = new URL(String(input));
      expect(url.origin).toBe("https://fooaccount.blob.core.windows.net");
      expect(init?.redirect).toBe("error");
      expect(init?.credentials).toBe("omit");
      const name = url.pathname.split("/").pop() ?? "";
      expect(url.search).toBe(`?${sas}`);
      const entry = files[name];
      if (entry === undefined || entry === "404") return new Response("", { status: 404 });
      if (entry === "redirect") return new Response("", { status: 302, headers: { Location: "https://elsewhere.test/?sig=x" } });
      return new Response(Buffer.from(entry), { status: 200, headers: { "Content-Length": String(entry.byteLength) } });
    });
  }

  it("fetches the manifest and the named snapshot with the SAS and no redirects", async () => {
    const fetchImpl = responder({ "manifest.json": manifestFor(SYNTHETIC), [`snapshot.${sha(SYNTHETIC)}.json`]: SYNTHETIC });
    const result = await loadTelemetry({ env, fetchImpl: fetchImpl as unknown as typeof fetch });
    expect(result).toMatchObject({ ok: true, delivery: "azure" });
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it("reports a missing blob as snapshot_missing and a missing manifest as unavailable", async () => {
    const onlyManifest = responder({ "manifest.json": manifestFor(SYNTHETIC) });
    expect(await loadTelemetry({ env, fetchImpl: onlyManifest as unknown as typeof fetch })).toEqual({
      ok: false,
      code: "snapshot_missing",
    });
    const none = responder({});
    expect(await loadTelemetry({ env, fetchImpl: none as unknown as typeof fetch })).toEqual({
      ok: false,
      code: "source_unavailable",
    });
  });

  it("refuses redirects (which could forward the SAS) as unavailable", async () => {
    const fetchImpl = responder({ "manifest.json": "redirect" });
    expect(await loadTelemetry({ env, fetchImpl: fetchImpl as unknown as typeof fetch })).toEqual({
      ok: false,
      code: "source_unavailable",
    });
  });

  it("refuses declared oversized bodies and streams that grow beyond the limit", async () => {
    const declared = vi.fn(async () =>
      new Response("", { status: 200, headers: { "Content-Length": String(MAX_MANIFEST_BYTES + 10) } }),
    );
    expect(await loadTelemetry({ env, fetchImpl: declared as unknown as typeof fetch })).toEqual({ ok: false, code: "too_large" });

    const streamed = vi.fn(async () => {
      const chunk = new Uint8Array(MAX_MANIFEST_BYTES + 1);
      return new Response(new ReadableStream({ start: (controller) => controller.enqueue(chunk) }), { status: 200 });
    });
    expect(await loadTelemetry({ env, fetchImpl: streamed as unknown as typeof fetch })).toEqual({ ok: false, code: "too_large" });
  });

  it("maps timeouts to source_timeout and network failures to a generic code without leaking the SAS", async () => {
    const timeout = vi.fn(async () => {
      throw new DOMException("timed out", "TimeoutError");
    });
    expect(await loadTelemetry({ env, fetchImpl: timeout as unknown as typeof fetch })).toEqual({
      ok: false,
      code: "source_timeout",
    });

    const network = vi.fn(async () => {
      throw new TypeError(`failed fetching https://fooaccount.blob.core.windows.net/telemetry?${sas}`);
    });
    const result = await loadTelemetry({ env, fetchImpl: network as unknown as typeof fetch });
    expect(result).toEqual({ ok: false, code: "source_unavailable" });
    expect(JSON.stringify(result)).not.toContain("TESTSIGNATURE");
  });

  it("produces digests in the expected format for test fixtures", () => {
    expect(sha(SYNTHETIC)).toMatch(SHA_PATTERN);
  });
});
