"""Read-only access to Foundry runtime SQLite sources for telemetry projection.

Rules enforced here:

- Every database is opened with an escaped ``file:`` URI carrying ``mode=ro``.
  ``PRAGMA query_only = ON`` is set before any read, then an authorizer denies
  everything except SELECT-style reads and transaction control. Writes, DDL,
  ATTACH/DETACH, temp objects, PRAGMAs (including the ones that disable
  protection) and ANALYZE/REINDEX are refused by SQLite itself.
- Nothing here calls a store constructor. Those create schemas; this module
  never does, so a missing file stays missing.
- Each source is read in one short explicit transaction with a bounded busy
  timeout. Sources are independent: this module makes no global-consistency claim.
- Only explicit columns are selected. Free text (notes, rationale, evidence,
  raw broker metadata, transcript text, summaries beyond the keys we need) is
  never loaded into the returned values.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from foundry.core.enums import BrokerOrderStatus
from foundry.core.ids import content_hash
from foundry.domain.order import BrokerPosition
from foundry.ledger.store import FillRecord, _fill_digest, snapshot_digest

#: Busy timeout for one source read. A live writer is never waited on for long.
READ_TIMEOUT_SECONDS = 2.0
#: Hard bound on the ledger positions accepted into one snapshot (model capacity).
MAX_POSITIONS = 1000
#: Hard bound on intents accepted per cycle (model capacity).
MAX_INTENTS_PER_CYCLE = 1000
#: Primary SQLite result codes meaning "another connection holds the lock".
_BUSY_CODES = frozenset({5, 6})  # SQLITE_BUSY, SQLITE_LOCKED

_ALLOWED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
        sqlite3.SQLITE_TRANSACTION,
    }
)
_DENIED_FUNCTIONS = frozenset({"load_extension", "readfile", "writefile"})
_SYMBOL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")
_VALID_STAGES = frozenset({"guard", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "wait_open"})
_VALID_PROGRESS = frozenset({"started", "done", "failed"})


class SourceUnavailable(Exception):
    """A source cannot be used; ``state`` is one of the closed source states."""

    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


# ----------------------------------------------------------------- connection


def _authorize(action: int, arg1: str | None, arg2: str | None, dbname: str | None, _: Any) -> int:
    if action == sqlite3.SQLITE_FUNCTION:
        denied = (arg2 or "").lower() in _DENIED_FUNCTIONS
        return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and dbname not in (None, "main"):
        return sqlite3.SQLITE_DENY  # no reads from temp or attached schemas
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _classify(exc: sqlite3.Error) -> str:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and (int(code) & 0xFF) in _BUSY_CODES:
        return "busy"
    return "invalid"


def _open_readonly(path: Path) -> sqlite3.Connection:
    """Open an existing rollback-journal database without creating SQLite sidecars."""

    if not path.is_file():
        raise SourceUnavailable("missing")
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError as exc:
        raise SourceUnavailable("invalid") from exc
    # SQLite can create or modify WAL sidecars even with mode=ro; reject before opening.
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise SourceUnavailable("invalid")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=READ_TIMEOUT_SECONDS, isolation_level=None)
    except sqlite3.Error as exc:
        raise SourceUnavailable(_classify(exc)) from exc
    try:
        conn.execute("PRAGMA query_only = ON")
        mode = conn.execute("PRAGMA query_only").fetchone()
        if mode is None or mode[0] != 1:
            raise SourceUnavailable("invalid")
        conn.set_authorizer(_authorize)
    except sqlite3.Error as exc:
        conn.close()
        raise SourceUnavailable(_classify(exc)) from exc
    except SourceUnavailable:
        conn.close()
        raise
    return conn


#: Attempts at a stable private copy of a WAL source before it is reported busy.
WAL_COPY_ATTEMPTS = 3


def _is_wal(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    return header[:16] == b"SQLite format 3\x00" and header[18:20] == b"\x02\x02"


def _fingerprint(paths: tuple[Path, ...]) -> tuple[tuple[int, int] | None, ...]:
    out = []
    for item in paths:
        try:
            st = item.stat()
        except FileNotFoundError:
            out.append(None)
            continue
        out.append((st.st_size, st.st_mtime_ns))
    return tuple(out)


@contextmanager
def _wal_snapshot(path: Path) -> Iterator[Path]:
    """A private rollback-journal copy of a WAL database; the source is never opened.

    The ledger and progress stores run in WAL mode (concurrent execution writes).
    Opening them directly, even read-only, can create or touch ``-shm``/``-wal``
    sidecars in the runtime directory, so the main file and its WAL are copied
    byte-for-byte into a temporary directory, the copy is checkpointed back to
    rollback-journal mode there, and the strict read-only path reads the copy.
    A copy is accepted only when neither source file changed while it was taken.
    """

    sources = (path, path.with_name(path.name + "-wal"))
    with tempfile.TemporaryDirectory(prefix="foundry-telemetry-") as tmp:
        copy = Path(tmp) / path.name
        for _ in range(WAL_COPY_ATTEMPTS):
            for leftover in Path(tmp).iterdir():
                leftover.unlink()
            before = _fingerprint(sources)
            try:
                shutil.copyfile(sources[0], copy)
                if before[1] is not None:
                    shutil.copyfile(sources[1], Path(tmp) / sources[1].name)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise SourceUnavailable("invalid") from exc
            if _fingerprint(sources) != before:
                continue
            try:
                conn = sqlite3.connect(copy, isolation_level=None)
                try:
                    mode = conn.execute("PRAGMA journal_mode = DELETE").fetchone()
                    check = conn.execute("PRAGMA quick_check").fetchone()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            if mode and mode[0] == "delete" and check and check[0] == "ok":
                yield copy
                return
        raise SourceUnavailable("busy")


@contextmanager
def _read_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    if path.is_file() and _is_wal(path):
        with _wal_snapshot(path) as copy, _read_transaction(copy) as conn:
            yield conn
        return
    conn = _open_readonly(path)
    try:
        try:
            conn.execute("BEGIN")
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        raise SourceUnavailable(_classify(exc)) from exc
    finally:
        conn.close()


def _tables(conn: sqlite3.Connection) -> frozenset[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return frozenset(name for (name,) in rows)


def _require_tables(conn: sqlite3.Connection, names: frozenset[str]) -> None:
    if not names <= _tables(conn):
        raise SourceUnavailable("invalid")


# ------------------------------------------------------------------- parsing


def _aware(text: object) -> datetime:
    if not isinstance(text, str):
        raise SourceUnavailable("invalid")
    try:
        value = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SourceUnavailable("invalid") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise SourceUnavailable("invalid")
    return value


def _finite(value: object) -> float:
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError as exc:
            raise SourceUnavailable("invalid") from exc
        if not math.isfinite(number):
            raise SourceUnavailable("invalid")
        return number
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise SourceUnavailable("invalid")
    try:
        number = float(value)
    except OverflowError as exc:
        raise SourceUnavailable("invalid") from exc
    if not math.isfinite(number):
        raise SourceUnavailable("invalid")
    return number


def _json_object(text: object) -> dict[str, Any]:
    if not isinstance(text, str):
        raise SourceUnavailable("invalid")
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise SourceUnavailable("invalid") from exc
    if not isinstance(value, dict):
        raise SourceUnavailable("invalid")
    return value


def _verified(text: object, sha256: object) -> dict[str, Any]:
    payload = _json_object(text)
    if content_hash(payload) != sha256:
        raise SourceUnavailable("invalid")
    return payload


def _symbol(value: object) -> str:
    if not isinstance(value, str) or not value or value[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        raise SourceUnavailable("invalid")
    if len(value) > 15 or any(char not in _SYMBOL_CHARS for char in value):
        raise SourceUnavailable("invalid")
    return value


def _session(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise SourceUnavailable("invalid")
    return value


def _side(value: object) -> str:
    if value == "BUY":
        return "buy"
    if value == "SELL":
        return "sell"
    raise SourceUnavailable("invalid")


# -------------------------------------------------------------------- ledger


@dataclass(frozen=True, slots=True)
class PositionRow:
    symbol: str
    quantity: float
    market_price: float


@dataclass(frozen=True, slots=True)
class SnapshotRow:
    observed_at: datetime
    run_id: str
    cash: float
    positions: tuple[PositionRow, ...]


@dataclass(frozen=True, slots=True)
class NavRow:
    session: str
    nav: float
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class IntentRow:
    intent_id: str
    run_id: str
    symbol: str
    side: str
    current_qty: float
    delta_qty: float
    reference_price: float


@dataclass(frozen=True, slots=True)
class ApprovalRow:
    intent_id: str
    run_id: str
    symbol: str
    side: str
    quantity: float
    reference_price: float
    engine_allowed: bool


@dataclass(frozen=True, slots=True)
class BrokerRow:
    intent_id: str
    status: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class FillRow:
    broker_order_id: str
    intent_id: str
    cumulative_quantity: float
    cumulative_notional: float
    observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FeeRow:
    broker_order_ids: tuple[str, ...]
    amount: float


@dataclass(frozen=True, slots=True)
class EventRow:
    kind: str
    intent_id: str | None
    reason: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class LedgerData:
    observed_at: datetime | None
    snapshot: SnapshotRow | None
    navs: tuple[NavRow, ...]
    intents: tuple[IntentRow, ...]
    approvals: tuple[ApprovalRow, ...]
    submitted: frozenset[str]
    broker_latest: tuple[BrokerRow, ...]
    fills: tuple[FillRow, ...]
    events: tuple[EventRow, ...]
    fees: tuple[FeeRow, ...] = ()
    baseline: SnapshotRow | None = None


_LEDGER_TABLES = frozenset(
    {
        "ledger_meta",
        "intents",
        "approvals",
        "submissions",
        "broker_orders",
        "fills",
        "positions_snapshot",
        "nav_daily",
        "ledger_events",
    }
)


def _snapshot_row(row: tuple[Any, ...] | None) -> SnapshotRow | None:
    """Parse and digest-verify one ``positions_snapshot`` row."""

    if row is None:
        return None
    raw_positions, cash_raw, sha256, observed_text, run_id = row
    try:
        loaded = json.loads(raw_positions) if isinstance(raw_positions, str) else None
    except ValueError as exc:
        raise SourceUnavailable("invalid") from exc
    if not isinstance(loaded, list) or len(loaded) > MAX_POSITIONS:
        raise SourceUnavailable("invalid")
    positions: list[PositionRow] = []
    verified: list[BrokerPosition] = []
    try:
        for item in loaded:
            if not isinstance(item, dict):
                raise SourceUnavailable("invalid")
            symbol = _symbol(item.get("symbol"))
            price = _finite(item.get("market_price"))
            if price < 0:
                raise SourceUnavailable("invalid")
            # The digest covers the stored JSON values exactly (int stays int), so verify
            # with those values; the projection uses floats.
            verified.append(
                BrokerPosition(
                    symbol=symbol,
                    quantity=item.get("quantity"),
                    market_price=item.get("market_price"),
                )
            )
            positions.append(PositionRow(symbol, _finite(item.get("quantity")), price))
        if len({p.symbol for p in positions}) != len(positions):
            raise SourceUnavailable("invalid")
        cash = _finite(cash_raw)
        digest = snapshot_digest(tuple(verified), cash)
    except (ValueError, TypeError) as exc:
        raise SourceUnavailable("invalid") from exc
    if digest != sha256 or not isinstance(run_id, str) or not run_id:
        raise SourceUnavailable("invalid")
    ordered = tuple(sorted(positions, key=lambda p: p.symbol))
    return SnapshotRow(_aware(observed_text), run_id, cash, ordered)


def _ledger_snapshot(conn: sqlite3.Connection) -> SnapshotRow | None:
    return _snapshot_row(
        conn.execute(
            "SELECT positions, cash, sha256, observed_at, run_id FROM positions_snapshot "
            "ORDER BY snapshot_id DESC LIMIT 1"
        ).fetchone()
    )


def _ledger_baseline(conn: sqlite3.Connection) -> SnapshotRow | None:
    """The snapshot marked ``is_baseline``; the schema's unique index allows at most one."""

    rows = conn.execute(
        "SELECT positions, cash, sha256, observed_at, run_id FROM positions_snapshot "
        "WHERE is_baseline = 1"
    ).fetchall()
    if len(rows) > 1:
        raise SourceUnavailable("invalid")
    return _snapshot_row(rows[0] if rows else None)


def _ledger_intents(conn: sqlite3.Connection) -> tuple[IntentRow, ...]:
    out = []
    for intent_id, payload_text, sha256, run_id in conn.execute(
        "SELECT intent_id, payload, sha256, run_id FROM intents ORDER BY rowid"
    ):
        payload = _verified(payload_text, sha256)
        if payload.get("intent_id") != intent_id:
            raise SourceUnavailable("invalid")
        out.append(
            IntentRow(
                intent_id=intent_id,
                run_id=run_id,
                symbol=_symbol(payload.get("symbol")),
                side=_side(payload.get("side")),
                current_qty=_finite(payload.get("current_qty")),
                delta_qty=_finite(payload.get("delta_qty")),
                reference_price=_finite(payload.get("reference_price")),
            )
        )
    return tuple(out)


def _ledger_approvals(conn: sqlite3.Connection) -> tuple[ApprovalRow, ...]:
    out = []
    for intent_id, payload_text, sha256, run_id in conn.execute(
        "SELECT intent_id, payload, sha256, run_id FROM approvals ORDER BY rowid"
    ):
        payload = _verified(payload_text, sha256)
        order = payload.get("order")
        if not isinstance(order, dict) or order.get("intent_id") != intent_id:
            raise SourceUnavailable("invalid")
        allowed = payload.get("engine_allowed")
        if not isinstance(allowed, bool):
            raise SourceUnavailable("invalid")
        out.append(
            ApprovalRow(
                intent_id=intent_id,
                run_id=run_id,
                symbol=_symbol(order.get("symbol")),
                side=_side(order.get("side")),
                quantity=_finite(order.get("quantity")),
                reference_price=_finite(order.get("reference_price")),
                engine_allowed=allowed,
            )
        )
    return tuple(out)


def _ledger_broker(conn: sqlite3.Connection) -> tuple[BrokerRow, ...]:
    """Latest broker observation per intent, by observation order."""

    latest: dict[str, BrokerRow] = {}
    for intent_id, payload_text, sha256, observed_text in conn.execute(
        "SELECT intent_id, payload, sha256, observed_at FROM broker_orders ORDER BY observation_id"
    ):
        payload = _json_object(payload_text)
        if content_hash({"payload": payload, "observed_at": observed_text}) != sha256:
            raise SourceUnavailable("invalid")
        if payload.get("intent_id") != intent_id:
            raise SourceUnavailable("invalid")
        try:
            status = BrokerOrderStatus(payload.get("status")).value
        except ValueError as exc:
            raise SourceUnavailable("invalid") from exc
        latest[intent_id] = BrokerRow(intent_id, status, _aware(observed_text))
    return tuple(latest.values())


def _ledger_fills(conn: sqlite3.Connection) -> tuple[FillRow, ...]:
    """Cumulative fills: only the newest row per broker order is a coherent total."""

    out = []
    rows = conn.execute(
        "SELECT f.broker_order_id, f.intent_id, f.cumulative_quantity, f.cumulative_notional, "
        "f.observed_at, f.sha256 FROM fills AS f "
        "JOIN (SELECT broker_order_id, MAX(fill_id) AS newest FROM fills "
        "GROUP BY broker_order_id) AS latest ON f.fill_id = latest.newest"
    ).fetchall()
    for broker_order_id, intent_id, quantity, notional, observed_text, sha256 in rows:
        try:
            record = FillRecord(
                broker_order_id=broker_order_id,
                intent_id=intent_id,
                cumulative_quantity=quantity,
                cumulative_notional=notional,
                observed_at=_aware(observed_text),
            )
            digest = _fill_digest(record)
        except (ValueError, TypeError) as exc:
            raise SourceUnavailable("invalid") from exc
        if digest != sha256:
            raise SourceUnavailable("invalid")
        out.append(
            FillRow(
                broker_order_id,
                intent_id,
                float(quantity),
                float(notional),
                record.observed_at,
            )
        )
    return tuple(out)


def _fee_row(payload: dict[str, Any]) -> FeeRow:
    ids = payload.get("broker_order_ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        raise SourceUnavailable("invalid")
    amount = _finite(payload.get("amount"))
    if amount < 0:
        raise SourceUnavailable("invalid")
    return FeeRow(tuple(ids), amount)


def _ledger_events(conn: sqlite3.Connection) -> tuple[tuple[EventRow, ...], tuple[FeeRow, ...]]:
    out, fees = [], []
    for event_id, kind, intent_id, payload_text, sha256, occurred_text in conn.execute(
        "SELECT event_id, kind, intent_id, payload, sha256, occurred_at FROM ledger_events "
        "WHERE kind IN ('blocks', 'cancels', 'fees') ORDER BY sequence"
    ):
        payload = _json_object(payload_text)
        expected = content_hash(
            {
                "event_id": event_id,
                "kind": kind,
                "intent_id": intent_id,
                "payload": payload,
                "occurred_at": occurred_text,
            }
        )
        if expected != sha256:
            raise SourceUnavailable("invalid")
        if kind == "fees":
            fees.append(_fee_row(payload))
        elif kind == "blocks":
            reason = payload.get("reason")
            detail = payload.get("detail")
            out.append(
                EventRow(
                    kind,
                    intent_id,
                    reason=reason if isinstance(reason, str) else None,
                    detail=detail if isinstance(detail, str) else None,
                )
            )
        else:
            out.append(EventRow(kind, intent_id))
    return tuple(out), tuple(fees)


def read_ledger(path: Path) -> LedgerData:
    with _read_transaction(path) as conn:
        _require_tables(conn, _LEDGER_TABLES)
        meta = dict(conn.execute("SELECT key, value FROM ledger_meta").fetchall())
        if meta.get("schema_version") not in {"1", "2"}:
            raise SourceUnavailable("invalid")
        snapshot = _ledger_snapshot(conn)
        baseline = _ledger_baseline(conn)
        navs = tuple(
            NavRow(_session(session), _finite(nav), _aware(observed_text))
            for session, nav, observed_text in conn.execute(
                "SELECT session, nav, observed_at FROM nav_daily ORDER BY session"
            )
        )
        intents = _ledger_intents(conn)
        approvals = _ledger_approvals(conn)
        submitted = frozenset(
            intent_id for (intent_id,) in conn.execute("SELECT intent_id FROM submissions")
        )
        broker = _ledger_broker(conn)
        fills = _ledger_fills(conn)
        events, fees = _ledger_events(conn)
    if snapshot is None and not navs and not intents:
        raise SourceUnavailable("empty")
    stamps = [snapshot.observed_at] if snapshot else []
    stamps += [nav.observed_at for nav in navs]
    return LedgerData(
        observed_at=max(stamps) if stamps else None,
        snapshot=snapshot,
        navs=navs,
        intents=intents,
        approvals=approvals,
        submitted=submitted,
        broker_latest=broker,
        fills=fills,
        events=events,
        fees=fees,
        baseline=baseline,
    )


# ----------------------------------------------------------------- artifacts


@dataclass(frozen=True, slots=True)
class ArtifactRow:
    run_id: str
    cycle_date: str
    producer: str
    outcome: str | None
    attempts: int | None
    cost_credits: float | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class VetoRow:
    run_id: str
    symbol: str
    codes: tuple[str, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ArtifactData:
    observed_at: datetime | None
    artifacts: tuple[ArtifactRow, ...]
    vetoes: tuple[VetoRow, ...]
    veto_overflow: bool


#: Newest-first veto rows read; one extra row detects that the log was truncated.
VETO_READ_LIMIT = 500


def read_artifacts(path: Path) -> ArtifactData:
    with _read_transaction(path) as conn:
        _require_tables(conn, frozenset({"artifacts", "reasoning"}))
        artifacts = []
        for run_id, cycle_date, producer, outcome, attempts, credits, created in conn.execute(
            "SELECT run_id, cycle_date, producer, outcome, attempts, cost_credits, created_at "
            "FROM artifacts ORDER BY created_at, artifact_id"
        ):
            artifacts.append(
                ArtifactRow(
                    run_id=run_id,
                    cycle_date=_session(cycle_date),
                    producer=str(producer),
                    outcome=outcome if isinstance(outcome, str) else None,
                    attempts=attempts if isinstance(attempts, int) else None,
                    cost_credits=_finite(credits) if credits is not None else None,
                    created_at=_aware(created),
                )
            )
        veto_rows = conn.execute(
            "SELECT run_id, symbol, codes, created_at FROM reasoning "
            "WHERE seat = 'researcher' AND action = 'veto' "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (VETO_READ_LIMIT + 1,),
        ).fetchall()
    vetoes = []
    for run_id, symbol, codes_text, created in veto_rows[:VETO_READ_LIMIT]:
        try:
            codes = json.loads(codes_text)
        except (TypeError, ValueError) as exc:
            raise SourceUnavailable("invalid") from exc
        if not isinstance(codes, list) or not all(isinstance(c, str) for c in codes):
            raise SourceUnavailable("invalid")
        vetoes.append(VetoRow(run_id, _symbol(symbol), tuple(codes), _aware(created)))
    stamps = [a.created_at for a in artifacts]
    return ArtifactData(
        observed_at=max(stamps) if stamps else None,
        artifacts=tuple(artifacts),
        vetoes=tuple(vetoes),
        veto_overflow=len(veto_rows) > VETO_READ_LIMIT,
    )


# -------------------------------------------------------------------- cycles


@dataclass(frozen=True, slots=True)
class RunRow:
    run_id: str
    session: str
    created_at: datetime
    summary: dict[str, Any] | None
    stages: tuple[tuple[str, str, datetime], ...]


@dataclass(frozen=True, slots=True)
class CycleData:
    observed_at: datetime | None
    runs: tuple[RunRow, ...]


def read_cycles(path: Path) -> CycleData:
    with _read_transaction(path) as conn:
        _require_tables(conn, frozenset({"cycle_runs", "cycle_progress", "cycle_summaries"}))
        runs: dict[str, dict[str, Any]] = {}
        for run_id, session, created in conn.execute(
            "SELECT run_id, session, created_at FROM cycle_runs"
        ):
            runs[run_id] = {"session": _session(session), "created_at": _aware(created)}
        if not runs:
            raise SourceUnavailable("empty")
        stages: dict[str, list[tuple[str, str, datetime]]] = {run_id: [] for run_id in runs}
        for run_id, stage, status, updated in conn.execute(
            "SELECT run_id, stage, status, updated_at FROM cycle_progress"
        ):
            if run_id not in runs or stage not in _VALID_STAGES or status not in _VALID_PROGRESS:
                raise SourceUnavailable("invalid")
            stages[run_id].append((stage, status, _aware(updated)))
        summaries: dict[str, dict[str, Any]] = {}
        for run_id, text in conn.execute("SELECT run_id, summary FROM cycle_summaries"):
            if run_id in runs:
                summaries[run_id] = _json_object(text)
    rows = tuple(
        RunRow(
            run_id=run_id,
            session=data["session"],
            created_at=data["created_at"],
            summary=summaries.get(run_id),
            stages=tuple(stages[run_id]),
        )
        for run_id, data in runs.items()
    )
    stamps = [s[2] for row in rows for s in row.stages] + [row.created_at for row in rows]
    return CycleData(observed_at=max(stamps), runs=rows)


# ------------------------------------------------------------------ controls


@dataclass(frozen=True, slots=True)
class ControlData:
    observed_at: datetime | None
    active: bool


def read_controls(path: Path) -> ControlData:
    with _read_transaction(path) as conn:
        _require_tables(conn, frozenset({"kill_switch_state", "kill_switch_events"}))
        state = conn.execute("SELECT active FROM kill_switch_state WHERE id = 1").fetchone()
        if state is None:
            raise SourceUnavailable("empty")
        if state[0] not in (0, 1):
            raise SourceUnavailable("invalid")
        last = conn.execute("SELECT MAX(recorded_at) FROM kill_switch_events").fetchone()[0]
    observed = _aware(last) if last is not None else None
    return ControlData(observed_at=observed, active=bool(state[0]))


__all__ = [
    "MAX_INTENTS_PER_CYCLE",
    "MAX_POSITIONS",
    "READ_TIMEOUT_SECONDS",
    "SourceUnavailable",
    "read_artifacts",
    "read_controls",
    "read_cycles",
    "read_ledger",
]
