#!/usr/bin/env node
// Reproducible copy of the frozen telemetry contract into the dashboard.
//
//   node scripts/sync-contract.mjs          copy from the parent repository and rewrite the lock file
//   node scripts/sync-contract.mjs --check  verify committed copies against the lock file and,
//                                           when the parent repository is present, the source bytes
//
// The dashboard is deployed as its own Vercel root, so runtime code never reads outside this
// directory. Only this build-time script touches the parent tree.

import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const dashboardRoot = resolve(here, "..");
const sourceDir = resolve(dashboardRoot, "..", "tests", "telemetry", "fixtures");
const lockPath = join(dashboardRoot, "contract", "contract.lock.json");

const files = [
  { source: "telemetry.schema.json", target: "contract/telemetry.schema.json" },
  { source: "manifest.schema.json", target: "contract/manifest.schema.json" },
  { source: "synthetic.json", target: "contract/fixtures/synthetic.json" },
  { source: "unavailable.json", target: "contract/fixtures/unavailable.json" },
];

const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");
const mode = process.argv.includes("--check") ? "check" : "sync";
const failures = [];
const sourcePresent = existsSync(sourceDir);

if (mode === "sync") {
  if (!sourcePresent) {
    console.error("contract sync requires the parent repository fixtures; none found next to dashboard/.");
    process.exit(1);
  }
  const lock = { description: "SHA-256 of frozen telemetry contract copies", files: {} };
  for (const file of files) {
    const bytes = readFileSync(join(sourceDir, file.source));
    const targetPath = join(dashboardRoot, file.target);
    mkdirSync(dirname(targetPath), { recursive: true });
    writeFileSync(targetPath, bytes);
    lock.files[file.target] = { sha256: sha256(bytes), bytes: bytes.length };
  }
  writeFileSync(lockPath, `${JSON.stringify(lock, null, 2)}\n`);
  console.log(`synced ${files.length} contract files and wrote ${lockPath.replace(dashboardRoot, "dashboard")}`);
  process.exit(0);
}

// --check
if (!existsSync(lockPath)) {
  console.error("contract.lock.json is missing; run npm run contract:sync from a checkout that has the parent repository.");
  process.exit(1);
}
const lock = JSON.parse(readFileSync(lockPath, "utf8"));
for (const file of files) {
  const targetPath = join(dashboardRoot, file.target);
  if (!existsSync(targetPath)) {
    failures.push(`${file.target}: missing`);
    continue;
  }
  const copyBytes = readFileSync(targetPath);
  const locked = lock.files?.[file.target];
  if (!locked || locked.sha256 !== sha256(copyBytes)) {
    failures.push(`${file.target}: does not match contract.lock.json`);
  }
  if (sourcePresent) {
    const sourceBytes = readFileSync(join(sourceDir, file.source));
    if (!sourceBytes.equals(copyBytes)) {
      failures.push(`${file.target}: differs from parent repository ${file.source}; run contract:sync`);
    }
  }
}
if (failures.length > 0) {
  for (const failure of failures) console.error(`contract check failed: ${failure}`);
  process.exit(1);
}
console.log(
  sourcePresent
    ? "contract check passed: copies match the lock file and parent repository bytes"
    : "contract check passed: copies match the lock file (parent repository not present, source comparison skipped)",
);
