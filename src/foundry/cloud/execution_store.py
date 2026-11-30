"""Use one persistent SQLite file across runs; claims commit before allow and never auto-release."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from foundry.cloud.execution_contract import PaperAccountContext, identifier
from foundry.core.errors import PersistenceError


@dataclass(frozen=True, slots=True)
class ExecutionClaim:
    run_id: str
    intent_id: str
    claimed_at: datetime
    broker_order_id: str | None
    cancel_claimed: bool


def _timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise PersistenceError("execution timestamp must be timezone-aware")
    return value.astimezone(UTC).isoformat()


class ExecutionStore:
    def __init__(
        self,
        path: Path,
        *,
        run_id: str,
        account: PaperAccountContext,
        contract_hash: str,
    ) -> None:
        self._path = Path(path)
        if not self._path.is_absolute() or self._path.name == ":memory:":
            raise ValueError("execution state requires an absolute, persistent SQLite file path")
        self._run_id = identifier(run_id, "run_id")
        self._account = (account.acc_id, account.market)
        self._generation: str | None = None
        self.exists(self._path)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            pin = self.identity_path(self._path)
            if pin.exists():
                generation = self._verify_generation(self._path, db)
            else:
                db.execute("CREATE TABLE IF NOT EXISTS execution_identity (id TEXT NOT NULL)")
                if db.execute("SELECT 1 FROM execution_identity").fetchone() is not None:
                    raise PersistenceError("execution identity pin disappeared; reconcile manually")
                generation = uuid4().hex
                db.execute("INSERT INTO execution_identity VALUES (?)", (generation,))
                with pin.open("x", encoding="ascii") as handle:
                    handle.write(generation)
                    handle.flush()
                    os.fsync(handle.fileno())
                directory = os.open(pin.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            db.execute(
                "CREATE TABLE IF NOT EXISTS execution_runs ("
                "run_id TEXT PRIMARY KEY, acc_id TEXT NOT NULL, market INTEGER NOT NULL, "
                "contract_hash TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS execution_claims ("
                "acc_id TEXT NOT NULL, market INTEGER NOT NULL, intent_id TEXT NOT NULL, "
                "run_id TEXT NOT NULL, broker_order_id TEXT, cancel_claimed INTEGER NOT NULL "
                "DEFAULT 0, PRIMARY KEY (acc_id, market, intent_id), "
                "UNIQUE (acc_id, market, broker_order_id))"
            )
            columns = {r[1] for r in db.execute("PRAGMA table_info(execution_claims)")}
            if "claimed_at" not in columns:
                db.execute("ALTER TABLE execution_claims ADD COLUMN claimed_at TEXT")
            db.execute(
                "CREATE TABLE IF NOT EXISTS execution_confirmations ("
                "seq INTEGER PRIMARY KEY, acc_id TEXT NOT NULL, market INTEGER NOT NULL, "
                "run_id TEXT NOT NULL, body TEXT NOT NULL, decided_at TEXT NOT NULL)"
            )
            row = db.execute(
                "SELECT acc_id, market, contract_hash FROM execution_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            binding = (*self._account, contract_hash)
            if row is not None and row != binding:
                raise ValueError(
                    "run is already bound to a different account or execution contract"
                )
            db.execute(
                "INSERT OR IGNORE INTO execution_runs VALUES (?, ?, ?, ?)",
                (run_id, *binding),
            )
        self._generation = generation

    @staticmethod
    def identity_path(path: Path) -> Path:
        return path.with_name(path.name + ".identity")

    @classmethod
    def exists(cls, path: Path) -> bool:
        if cls.identity_path(path).exists() and not path.exists():
            raise PersistenceError("execution database disappeared; reconcile manually")
        return path.exists()

    @classmethod
    def _verify_generation(cls, path: Path, db: sqlite3.Connection) -> str:
        try:
            expected = cls.identity_path(path).read_text(encoding="ascii")
            rows = db.execute("SELECT id FROM execution_identity").fetchall()
        except (OSError, UnicodeError, sqlite3.Error) as exc:
            raise PersistenceError("execution identity is unreadable; reconcile manually") from exc
        if len(expected) != 32 or rows != [(expected,)]:
            raise PersistenceError("execution database identity changed; reconcile manually")
        return expected

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self.exists(self._path)
        db = sqlite3.connect(self._path, timeout=10)
        try:
            if (
                self._generation is not None
                and self._verify_generation(self._path, db) != self._generation
            ):
                raise PersistenceError("execution database replaced during use")
            db.execute("PRAGMA synchronous = FULL")
            with db:
                yield db
        finally:
            db.close()

    def claim(
        self, intent_id: str, acquire: Callable[[], str | None], now: datetime | None = None
    ) -> str | None:
        """None means committed; duplicate and limiter denials leave no new claim."""
        stamp = _timestamp(now if now is not None else datetime.now(UTC))
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM execution_claims WHERE acc_id = ? AND market = ? AND intent_id = ?",
                (*self._account, intent_id),
            ).fetchone()
            if exists:
                return "already_submitted"
            if acquire() is not None:
                return "rate_limited"
            db.execute(
                "INSERT INTO execution_claims (acc_id, market, intent_id, run_id, claimed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (*self._account, intent_id, self._run_id, stamp),
            )
        return None

    def submitted_intents(self) -> frozenset[str]:
        with self._connection() as db:
            return frozenset(
                row[0]
                for row in db.execute(
                    "SELECT intent_id FROM execution_claims WHERE acc_id = ? AND market = ?",
                    self._account,
                )
            )

    def register_broker_order(self, intent_id: str, broker_order_id: str) -> None:
        """Harness-only reconciliation input, never trusted from an agent report."""
        identifier(broker_order_id, "broker_order_id")
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT broker_order_id FROM execution_claims "
                "WHERE acc_id = ? AND market = ? AND intent_id = ? AND run_id = ?",
                (*self._account, intent_id, self._run_id),
            ).fetchone()
            if row is None:
                raise ValueError("broker registration requires a claim in this run/account")
            if row[0] is not None and row[0] != broker_order_id:
                raise ValueError("cannot replace an intent's registered broker ID")
            try:
                db.execute(
                    "UPDATE execution_claims SET broker_order_id = ? "
                    "WHERE acc_id = ? AND market = ? AND intent_id = ? AND run_id = ?",
                    (broker_order_id, *self._account, intent_id, self._run_id),
                )
            except sqlite3.IntegrityError:
                raise ValueError("broker ID already belongs to another intent") from None

    def record_confirmation(self, body: dict[str, Any], *, now: datetime) -> None:
        with self._connection() as db:
            db.execute(
                "INSERT INTO execution_confirmations (acc_id, market, run_id, body, decided_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (*self._account, self._run_id, json.dumps(body, sort_keys=True), _timestamp(now)),
            )

    @staticmethod
    @contextmanager
    def _read_connection(path: Path, account: PaperAccountContext) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            ExecutionStore._verify_generation(Path(path), db)
            bindings = db.execute("SELECT DISTINCT acc_id, market FROM execution_runs").fetchall()
            if any(row != (account.acc_id, account.market) for row in bindings):
                raise ValueError("execution database contains another account binding")
            yield db
        finally:
            db.close()

    @classmethod
    def read_claims(cls, path: Path, *, account: PaperAccountContext) -> tuple[ExecutionClaim, ...]:
        with cls._read_connection(path, account) as db:
            rows = db.execute(
                "SELECT run_id, intent_id, claimed_at, broker_order_id, cancel_claimed "
                "FROM execution_claims WHERE acc_id = ? AND market = ? ORDER BY intent_id",
                (account.acc_id, account.market),
            ).fetchall()
        claims = []
        for run_id, intent_id, stamp, broker_id, cancelled in rows:
            if stamp is None:
                raise ValueError(
                    "legacy execution claim has no timestamp; manual reconciliation required"
                )
            claimed_at = datetime.fromisoformat(stamp)
            _timestamp(claimed_at)
            if type(cancelled) is not int or cancelled not in (0, 1):
                raise ValueError("invalid cancellation claim")
            claims.append(ExecutionClaim(run_id, intent_id, claimed_at, broker_id, bool(cancelled)))
        return tuple(claims)

    @classmethod
    def read_confirmations(
        cls, path: Path, *, account: PaperAccountContext
    ) -> tuple[dict[str, Any], ...]:
        with cls._read_connection(path, account) as db:
            rows = db.execute(
                "SELECT seq, run_id, body, decided_at FROM execution_confirmations "
                "WHERE acc_id = ? AND market = ? ORDER BY seq",
                (account.acc_id, account.market),
            ).fetchall()
        return tuple(
            {"seq": seq, "run_id": run, "body": json.loads(body), "decided_at": stamp}
            for seq, run, body, stamp in rows
        )

    def broker_intent(self, broker_order_id: str) -> str | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT intent_id FROM execution_claims "
                "WHERE acc_id = ? AND market = ? AND broker_order_id = ? AND run_id = ?",
                (*self._account, broker_order_id, self._run_id),
            ).fetchone()
            return row[0] if row else None

    def claim_cancel(self, broker_order_id: str) -> bool:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "UPDATE execution_claims SET cancel_claimed = 1 "
                "WHERE acc_id = ? AND market = ? AND broker_order_id = ? AND run_id = ? "
                "AND cancel_claimed = 0",
                (*self._account, broker_order_id, self._run_id),
            )
        return cursor.rowcount == 1
