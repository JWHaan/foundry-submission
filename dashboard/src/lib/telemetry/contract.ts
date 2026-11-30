import "server-only";

// Runtime validation for the frozen telemetry contract. Runs on the server only: AJV compiles
// validators with `new Function`, which the browser CSP deliberately does not allow.
//
// Layers:
//   1. JSON Schema (contract/telemetry.schema.json, copied from the Python models) via AJV 2020
//      with ajv-formats: closed field sets, types, bounds, patterns, enums, RFC 3339 date-time.
//   2. Semantic checks the schema cannot express: every number finite (JSON text such as 1e400
//      parses to Infinity), session dates that exist on the calendar, and exactly one status per
//      seat (the Python `distinct_seats` model validator).

import Ajv2020, { type ValidateFunction } from "ajv/dist/2020";
import addFormats from "ajv-formats";

import manifestSchema from "../../../contract/manifest.schema.json";
import telemetrySchema from "../../../contract/telemetry.schema.json";

import { SEAT_NAMES, type Manifest, type TelemetrySnapshot } from "./types";

export class ContractValidationError extends Error {
  /** Internal path of the first failing element (JSON pointer). Never sent to clients. */
  readonly path: string;

  constructor(message: string, path = "") {
    super(message);
    this.name = "ContractValidationError";
    this.path = path;
  }
}

const ajv = new Ajv2020({ allErrors: false, strict: true, strictTypes: false, validateFormats: true });
addFormats(ajv);

const validateSnapshotSchema: ValidateFunction = ajv.compile(telemetrySchema);
const validateManifestSchema: ValidateFunction = ajv.compile(manifestSchema);

function firstErrorPath(validate: ValidateFunction): string {
  return validate.errors?.[0]?.instancePath ?? "";
}

function assertFiniteNumbers(value: unknown, path: string): void {
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new ContractValidationError("non-finite number", path);
    return;
  }
  if (Array.isArray(value)) {
    value.forEach((item, index) => assertFiniteNumbers(item, `${path}/${index}`));
    return;
  }
  if (value !== null && typeof value === "object") {
    for (const [key, item] of Object.entries(value)) assertFiniteNumbers(item, `${path}/${key}`);
  }
}

function isCalendarDate(session: string): boolean {
  const [yearText, monthText, dayText] = session.split("-");
  const year = Number(yearText);
  const month = Number(monthText);
  const day = Number(dayText);
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
}

function assertSnapshotSemantics(snapshot: TelemetrySnapshot): void {
  assertFiniteNumbers(snapshot, "");

  const seats = snapshot.governance.seats.map((seat) => seat.seat);
  const distinct = new Set(seats);
  if (distinct.size !== SEAT_NAMES.length || SEAT_NAMES.some((name) => !distinct.has(name))) {
    throw new ContractValidationError("exactly one status per seat is required", "/governance/seats");
  }

  snapshot.performance.history.forEach((point, index) => {
    if (!isCalendarDate(point.session)) {
      throw new ContractValidationError("invalid session date", `/performance/history/${index}/session`);
    }
  });
  snapshot.cycles.forEach((cycle, index) => {
    if (!isCalendarDate(cycle.session)) {
      throw new ContractValidationError("invalid session date", `/cycles/${index}/session`);
    }
  });
  snapshot.operations.data_preparations.forEach((prep, index) => {
    if (!isCalendarDate(prep.session)) {
      throw new ContractValidationError("invalid session date", `/operations/data_preparations/${index}/session`);
    }
  });
  snapshot.operations.end_of_day.forEach((report, index) => {
    if (!isCalendarDate(report.session)) {
      throw new ContractValidationError("invalid session date", `/operations/end_of_day/${index}/session`);
    }
  });
  snapshot.trades.forEach((trade, index) => {
    if (!isCalendarDate(trade.session)) {
      throw new ContractValidationError("invalid session date", `/trades/${index}/session`);
    }
  });

  snapshot.governance.run_history.cycles.forEach((cycle, index) => {
    if (!isCalendarDate(cycle.session)) {
      throw new ContractValidationError("invalid session date", `/governance/run_history/cycles/${index}/session`);
    }
    const order = cycle.seats.map((seat) => seat.seat);
    if (order.length !== SEAT_NAMES.length || SEAT_NAMES.some((name, position) => order[position] !== name)) {
      throw new ContractValidationError(
        "seats must be listed once each in pipeline order",
        `/governance/run_history/cycles/${index}/seats`,
      );
    }
  });
  snapshot.governance.run_history.daily.forEach((day, index) => {
    if (!isCalendarDate(day.session)) {
      throw new ContractValidationError("invalid session date", `/governance/run_history/daily/${index}/session`);
    }
  });

  snapshot.decisions.rows.forEach((row, index) => {
    if (row.session !== null && !isCalendarDate(row.session)) {
      throw new ContractValidationError("invalid session date", `/decisions/rows/${index}/session`);
    }
    if (row.reason_code !== null && !row.reason_codes.includes(row.reason_code)) {
      throw new ContractValidationError("reason_code must also appear in reason_codes", `/decisions/rows/${index}/reason_code`);
    }
  });
}

/** Validates an unknown JSON value as a TelemetrySnapshot (schema version "1"). */
export function parseSnapshot(value: unknown): TelemetrySnapshot {
  if (!validateSnapshotSchema(value)) {
    throw new ContractValidationError("snapshot does not match contract", firstErrorPath(validateSnapshotSchema));
  }
  const snapshot = value as TelemetrySnapshot;
  assertSnapshotSemantics(snapshot);
  return snapshot;
}

/** Validates an unknown JSON value as a Manifest. */
export function parseManifest(value: unknown): Manifest {
  if (!validateManifestSchema(value)) {
    throw new ContractValidationError("manifest does not match contract", firstErrorPath(validateManifestSchema));
  }
  const manifest = value as Manifest;
  assertFiniteNumbers(manifest, "");
  const published = Date.parse(manifest.published_at);
  if (!Number.isFinite(published) || !isCalendarDate(manifest.published_at.slice(0, 10))) {
    throw new ContractValidationError("manifest timestamp invalid", "/published_at");
  }
  return manifest;
}
