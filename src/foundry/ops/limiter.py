"""Persisted submission limiter: one SQLite row per acquired order slot."""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import TracebackType
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
RATE_LIMIT_MINUTE = "rate_limit_minute"
RATE_LIMIT_SESSION = "rate_limit_session"
_WINDOW = timedelta(seconds=60)
#: A slot stamped up to this far after the supplied ``now`` (the clock stepped back) still
#: counts against the minute window. Slots further ahead are not treated as recent, so a
#: bad stamp cannot block submissions for longer than this plus the window.
_CLOCK_STEP_TOLERANCE = timedelta(minutes=5)
_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

_log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS submission_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    acquired_at_utc TEXT NOT NULL,
    et_session TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS submission_slots_acquired ON submission_slots (acquired_at_utc);
CREATE INDEX IF NOT EXISTS submission_slots_session ON submission_slots (et_session);
"""


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{name} must be positive, got {value}")
    return value


def _stamp(moment: datetime) -> str:
    """Fixed-width UTC text so string comparison matches chronological order."""
    return moment.astimezone(UTC).strftime(_STAMP_FORMAT)


class SqliteSubmissionLimiter:
    """Implements ``cloud.gate_confirm.SubmissionLimiter`` with durable counts.

    Refusals never insert a row. Each ``acquire`` runs its count-and-insert inside one
    ``BEGIN IMMEDIATE`` transaction, so concurrent writers cannot both take the last slot.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        per_minute: int = 10,
        per_session: int = 150,
    ) -> None:
        self._per_minute = _positive_int(per_minute, "per_minute")
        self._per_session = _positive_int(per_session, "per_session")
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit mode: transactions are opened explicitly with BEGIN IMMEDIATE.
        self._conn: sqlite3.Connection | None = sqlite3.connect(self._path, isolation_level=None)
        try:
            self._conn.executescript(_SCHEMA)
        except BaseException:
            self._conn.close()
            self._conn = None
            raise

    @property
    def path(self) -> Path:
        return self._path

    def acquire(self, now: datetime) -> str | None:
        """Consume one slot. Returns None when allowed, else the refusal reason."""
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("acquire() requires a timezone-aware datetime")
        conn = self._connection()
        utc_now = now.astimezone(UTC)
        stamp = _stamp(utc_now)
        session = utc_now.astimezone(ET).date().isoformat()
        window_start = _stamp(utc_now - _WINDOW)
        window_end = _stamp(utc_now + _CLOCK_STEP_TOLERANCE)

        conn.execute("BEGIN IMMEDIATE")
        try:
            reason = self._decide(conn, window_start, window_end, session)
            if reason is None:
                conn.execute(
                    "INSERT INTO submission_slots (acquired_at_utc, et_session) VALUES (?, ?)",
                    (stamp, session),
                )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        if reason is not None:
            _log.warning("submission refused: %s (session %s)", reason, session)
        return reason

    def count(self, session: date) -> int:
        """Number of slots acquired in the given ET session."""
        row = (
            self._connection()
            .execute(
                "SELECT COUNT(*) FROM submission_slots WHERE et_session = ?",
                (session.isoformat(),),
            )
            .fetchone()
        )
        return int(row[0])

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> SqliteSubmissionLimiter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("submission limiter is closed")
        return self._conn

    def _decide(
        self, conn: sqlite3.Connection, window_start: str, window_end: str, session: str
    ) -> str | None:
        in_minute = conn.execute(
            "SELECT COUNT(*) FROM submission_slots "
            "WHERE acquired_at_utc > ? AND acquired_at_utc <= ?",
            (window_start, window_end),
        ).fetchone()[0]
        if in_minute >= self._per_minute:
            return RATE_LIMIT_MINUTE
        in_session = conn.execute(
            "SELECT COUNT(*) FROM submission_slots WHERE et_session = ?",
            (session,),
        ).fetchone()[0]
        if in_session >= self._per_session:
            return RATE_LIMIT_SESSION
        return None


__all__ = ["RATE_LIMIT_MINUTE", "RATE_LIMIT_SESSION", "SqliteSubmissionLimiter"]
