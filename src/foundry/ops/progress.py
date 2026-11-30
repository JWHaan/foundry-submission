"""Durable cycle identity, stage claims, summaries and process exclusion."""

from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.types import Stage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cycle_runs (
    run_id        TEXT PRIMARY KEY,
    session       TEXT NOT NULL,
    attempt       INTEGER NOT NULL DEFAULT 1,
    strategy_id   TEXT NOT NULL,
    strategy_hash TEXT NOT NULL,
    data_cutoff   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (session, attempt)
);
CREATE TABLE IF NOT EXISTS cycle_progress (
    run_id      TEXT NOT NULL REFERENCES cycle_runs (run_id),
    stage       TEXT NOT NULL,
    status      TEXT NOT NULL,
    artifact_id TEXT,
    reason      TEXT,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (run_id, stage)
);
CREATE TABLE IF NOT EXISTS cycle_summaries (
    run_id  TEXT PRIMARY KEY REFERENCES cycle_runs (run_id),
    summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cycle_skips (
    session     TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retry_authorizations (
    token_hash      TEXT PRIMARY KEY,
    session         TEXT NOT NULL,
    attempt         INTEGER NOT NULL,
    parent_run_id   TEXT NOT NULL,
    account_id      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    nonce           TEXT NOT NULL,
    payload         TEXT NOT NULL,
    signature       TEXT NOT NULL,
    consumed_at     TEXT NOT NULL,
    consumed_run_id TEXT NOT NULL
);
"""

#: v1 -> v2 upgrade for a ``cycle_runs`` table created with ``UNIQUE (session)``.
#:
#: The new table is built under a scratch name and renamed in, never the other
#: way around: on SQLite >= 3.25 ``ALTER TABLE x RENAME TO y`` rewrites the
#: foreign-key text of every dependent table to point at ``y``, so renaming the
#: live table would leave ``cycle_progress``/``cycle_summaries`` referencing a
#: dropped name and every later insert failing under ``foreign_keys = ON``.
#: The whole migration is one transaction, so a crash cannot strand it.
_MIGRATE_CYCLE_RUNS_V1 = """
BEGIN IMMEDIATE;
CREATE TABLE cycle_runs_v2 (
    run_id        TEXT PRIMARY KEY,
    session       TEXT NOT NULL,
    attempt       INTEGER NOT NULL DEFAULT 1,
    strategy_id   TEXT NOT NULL,
    strategy_hash TEXT NOT NULL,
    data_cutoff   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (session, attempt)
);
INSERT INTO cycle_runs_v2 (run_id, session, attempt, strategy_id, strategy_hash,
    data_cutoff, created_at)
    SELECT run_id, session, 1, strategy_id, strategy_hash, data_cutoff, created_at
    FROM cycle_runs;
DROP TABLE cycle_runs;
ALTER TABLE cycle_runs_v2 RENAME TO cycle_runs;
PRAGMA user_version = 2;
COMMIT;
"""

_SCHEMA_VERSION = 2

_STAGES = frozenset(s.value for s in Stage) | {"guard", "wait_open"}
_STATUSES = frozenset({"started", "done", "failed"})


class ProgressError(Exception):
    """The progress store refuses the write (wrong order, changed pin)."""


@dataclass(frozen=True, slots=True)
class StageProgress:
    """One row of ``cycle_progress``; a snapshot, never a live handle."""

    stage: str
    status: str
    artifact_id: str | None
    reason: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class SessionSkip:
    """One row of ``cycle_skips``: a session date deliberately not run."""

    session: date
    reason: str
    recorded_at: datetime


def _aware_now(name: str, value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _stage(value: Stage | str) -> str:
    text = value.value if isinstance(value, Stage) else value
    if not isinstance(text, str) or text not in _STAGES:
        raise ValueError(f"stage must be one of {sorted(_STAGES)}")
    return text


class ProgressStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        setup = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        try:
            version = setup.execute("PRAGMA user_version").fetchone()[0]
            if version < _SCHEMA_VERSION and setup.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cycle_runs'"
            ).fetchone():
                # A v1 store is rebuilt under the v2 keying in one transaction.
                setup.executescript(_MIGRATE_CYCLE_RUNS_V1)
            setup.executescript(_SCHEMA)
            if version < _SCHEMA_VERSION:
                setup.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        finally:
            setup.close()

    # ------------------------------------------------------------ plumbing

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            # WAL lets a reader (status monitors, a resumed run inspecting a sealed
            # parent) coexist with the active writer; it persists in the db file.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _require_run(conn: sqlite3.Connection, run_id: str) -> None:
        row = conn.execute("SELECT 1 FROM cycle_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise ProgressError(f"unknown run_id {run_id!r}")

    @staticmethod
    def _row_to_progress(row: tuple[Any, ...]) -> StageProgress:
        stage, status, artifact_id, reason, updated_at = row
        if status not in _STATUSES:
            raise ProgressError(f"corrupt status {status!r} in progress store")
        return StageProgress(
            stage=stage,
            status=status,
            artifact_id=artifact_id,
            reason=reason,
            updated_at=datetime.fromisoformat(updated_at),
        )

    # ---------------------------------------------------------- run identity

    def get_or_create_run(
        self,
        *,
        session: date,
        attempt: int = 1,
        strategy_id: str,
        strategy_hash: str,
        data_cutoff: date,
    ) -> RunStamp:
        """One run per (session, attempt); resuming with changed pins is forbidden."""
        if not isinstance(session, date) or isinstance(session, datetime):
            raise ValueError("session must be a date")
        if not isinstance(data_cutoff, date) or isinstance(data_cutoff, datetime):
            raise ValueError("data_cutoff must be a date")
        if type(attempt) is not int or attempt < 1:
            raise ValueError("attempt must be an int >= 1")
        if not isinstance(strategy_id, str) or not strategy_id.strip():
            raise ValueError("strategy_id must be a nonblank string")
        if (
            not isinstance(strategy_hash, str)
            or len(strategy_hash) != 64
            or any(c not in "0123456789abcdef" for c in strategy_hash)
        ):
            raise ValueError("strategy_hash must be the 64-hex frozen strategy hash")
        session_text, cutoff_text = session.isoformat(), data_cutoff.isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_id, strategy_id, strategy_hash, data_cutoff "
                "FROM cycle_runs WHERE session = ? AND attempt = ?",
                (session_text, attempt),
            ).fetchone()
            if row is not None:
                run_id, pinned_strategy, pinned_hash, pinned_cutoff = row
                if (pinned_strategy, pinned_hash, pinned_cutoff) != (
                    strategy_id,
                    strategy_hash,
                    cutoff_text,
                ):
                    raise ProgressError(
                        f"session {session_text} attempt {attempt} is pinned to strategy "
                        f"{pinned_strategy!r} hash {pinned_hash[:12]}... cutoff "
                        f"{pinned_cutoff}; refusing to resume with "
                        f"{strategy_id!r} hash {strategy_hash[:12]}... cutoff {cutoff_text}"
                    )
                return RunStamp(
                    run_id=run_id,
                    cycle_date=session,
                    strategy_id=pinned_strategy,
                    strategy_hash=pinned_hash,
                    data_cutoff=date.fromisoformat(pinned_cutoff),
                )
            stamp = RunStamp.new(
                cycle_date=session,
                strategy_id=strategy_id,
                strategy_hash=strategy_hash,
                data_cutoff=data_cutoff,
            )
            conn.execute(
                "INSERT INTO cycle_runs (run_id, session, attempt, strategy_id, "
                "strategy_hash, data_cutoff, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    stamp.run_id,
                    session_text,
                    attempt,
                    strategy_id,
                    strategy_hash,
                    cutoff_text,
                    datetime.now(UTC).isoformat(),
                ),
            )
            return stamp

    def latest_attempt(self, session: date) -> int:
        """The highest attempt number recorded for a session (0 = none)."""
        if not isinstance(session, date) or isinstance(session, datetime):
            raise ValueError("session must be a date")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) FROM cycle_runs WHERE session = ?",
                (session.isoformat(),),
            ).fetchone()
        return int(row[0])

    def attempt_runs(self, session: date) -> tuple[tuple[str, int], ...]:
        """Every (run_id, attempt) for a session, ordered by attempt."""
        if not isinstance(session, date) or isinstance(session, datetime):
            raise ValueError("session must be a date")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id, attempt FROM cycle_runs WHERE session = ? "
                "ORDER BY attempt",
                (session.isoformat(),),
            ).fetchall()
        return tuple((run_id, int(attempt)) for run_id, attempt in rows)

    def authorize_retry(
        self,
        *,
        session: date,
        attempt: int,
        parent_run_id: str,
        account_id: str,
        token_hash: str,
        expires_at: datetime,
        nonce: str,
        payload: str,
        signature: str,
        now: datetime,
        strategy_id: str,
        strategy_hash: str,
        data_cutoff: date,
    ) -> RunStamp:
        """Consume a verified single-use grant and create the session's next run.

        The authorization row and the new ``cycle_runs`` row commit in one
        transaction: a token mints exactly one run, the sealed parent is never
        touched, and a second spend of the same token refuses. Recovery after a
        committed retry goes through ``get_or_create_run(session, attempt=n)``,
        which returns the same run.
        """
        if not isinstance(session, date) or isinstance(session, datetime):
            raise ValueError("session must be a date")
        if not isinstance(data_cutoff, date) or isinstance(data_cutoff, datetime):
            raise ValueError("data_cutoff must be a date")
        if type(attempt) is not int or attempt < 2:
            raise ValueError("a retry attempt must be an int >= 2")
        for name, value in (
            ("parent_run_id", parent_run_id),
            ("account_id", account_id),
            ("token_hash", token_hash),
            ("nonce", nonce),
            ("payload", payload),
            ("signature", signature),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a nonblank string")
        if not isinstance(strategy_id, str) or not strategy_id.strip():
            raise ValueError("strategy_id must be a nonblank string")
        if (
            not isinstance(strategy_hash, str)
            or len(strategy_hash) != 64
            or any(c not in "0123456789abcdef" for c in strategy_hash)
        ):
            raise ValueError("strategy_hash must be the 64-hex frozen strategy hash")
        _aware_now("expires_at", expires_at)
        stamp_now = _aware_now("now", now)
        session_text, cutoff_text = session.isoformat(), data_cutoff.isoformat()
        with self._connect() as conn:
            parent = conn.execute(
                "SELECT attempt, session FROM cycle_runs WHERE run_id = ?",
                (parent_run_id,),
            ).fetchone()
            if parent is None:
                raise ProgressError("retry parent run is unknown")
            parent_attempt, parent_session = parent
            if parent_session != session_text:
                raise ProgressError(
                    "retry parent run belongs to session "
                    f"{parent_session}, not {session_text}"
                )
            if attempt != int(parent_attempt) + 1:
                raise ProgressError(
                    f"retry attempt {attempt} does not follow parent attempt "
                    f"{parent_attempt}"
                )
            stamp = RunStamp.new(
                cycle_date=session,
                strategy_id=strategy_id,
                strategy_hash=strategy_hash,
                data_cutoff=data_cutoff,
            )
            try:
                conn.execute(
                    "INSERT INTO retry_authorizations (token_hash, session, attempt, "
                    "parent_run_id, account_id, expires_at, nonce, payload, signature, "
                    "consumed_at, consumed_run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, "
                    "?, ?)",
                    (
                        token_hash,
                        session_text,
                        attempt,
                        parent_run_id,
                        account_id,
                        expires_at.isoformat(),
                        nonce,
                        payload,
                        signature,
                        stamp_now.isoformat(),
                        stamp.run_id,
                    ),
                )
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT consumed_run_id FROM retry_authorizations "
                    "WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                if row is not None and row[0] == stamp.run_id:
                    # The same authorization committed this run already; a crash
                    # between commit and the caller seeing the stamp replays here.
                    run = conn.execute(
                        "SELECT session, strategy_id, strategy_hash, data_cutoff "
                        "FROM cycle_runs WHERE run_id = ?",
                        (stamp.run_id,),
                    ).fetchone()
                    if run is not None:
                        return RunStamp(
                            run_id=stamp.run_id,
                            cycle_date=date.fromisoformat(run[0]),
                            strategy_id=run[1],
                            strategy_hash=run[2],
                            data_cutoff=date.fromisoformat(run[3]),
                        )
                raise ProgressError("retry authorization already consumed") from None
            try:
                conn.execute(
                    "INSERT INTO cycle_runs (run_id, session, attempt, strategy_id, "
                    "strategy_hash, data_cutoff, created_at) VALUES (?, ?, ?, ?, ?, "
                    "?, ?)",
                    (
                        stamp.run_id,
                        session_text,
                        attempt,
                        strategy_id,
                        strategy_hash,
                        cutoff_text,
                        stamp_now.isoformat(),
                    ),
                )
            except sqlite3.IntegrityError:
                raise ProgressError(
                    f"attempt {attempt} for session {session_text} already exists"
                ) from None
            return stamp

    # ------------------------------------------------------------- progress

    def started(self, run_id: str, stage: Stage | str, *, now: datetime) -> bool:
        """Return true only for the first durable claim; a restart cannot reclaim S7."""
        stage_text = _stage(stage)
        stamp = _aware_now("now", now)
        with self._connect() as conn:
            self._require_run(conn, run_id)
            existing = conn.execute(
                "SELECT status FROM cycle_progress WHERE run_id = ? AND stage = ?",
                (run_id, stage_text),
            ).fetchone()
            if existing is not None:
                return False
            conn.execute(
                "INSERT INTO cycle_progress (run_id, stage, status, artifact_id, reason, "
                "updated_at) VALUES (?, ?, 'started', NULL, NULL, ?)",
                (run_id, stage_text, stamp.isoformat()),
            )
            return True

    def done(
        self,
        run_id: str,
        stage: Stage | str,
        artifact_id: str | None,
        *,
        now: datetime,
        reason: str | None = None,
    ) -> None:
        """Completion is idempotent only for the same artifact and reason."""
        stage_text = _stage(stage)
        stamp = _aware_now("now", now)
        if artifact_id is not None and (not isinstance(artifact_id, str) or not artifact_id):
            raise ValueError("artifact_id must be a nonblank string or None")
        with self._connect() as conn:
            self._require_run(conn, run_id)
            row = conn.execute(
                "SELECT status, artifact_id, reason FROM cycle_progress "
                "WHERE run_id = ? AND stage = ?",
                (run_id, stage_text),
            ).fetchone()
            if row is None:
                raise ProgressError(f"{stage_text} was never started for run {run_id!r}")
            status, done_artifact, done_reason = row
            if status == "done":
                if (done_artifact, done_reason) == (artifact_id, reason):
                    return
                raise ProgressError(
                    f"{stage_text} is already done for run {run_id!r}; never overwrite done"
                )
            conn.execute(
                "UPDATE cycle_progress SET status = 'done', artifact_id = ?, reason = ?, "
                "updated_at = ? WHERE run_id = ? AND stage = ?",
                (artifact_id, reason, stamp.isoformat(), run_id, stage_text),
            )

    def failed(self, run_id: str, stage: Stage | str, reason: str, *, now: datetime) -> None:
        """Record a stage failure with its reason code. Done is final."""
        stage_text = _stage(stage)
        stamp = _aware_now("now", now)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a nonblank string")
        with self._connect() as conn:
            self._require_run(conn, run_id)
            row = conn.execute(
                "SELECT status FROM cycle_progress WHERE run_id = ? AND stage = ?",
                (run_id, stage_text),
            ).fetchone()
            if row is None:
                raise ProgressError(f"{stage_text} was never started for run {run_id!r}")
            if row[0] == "done":
                raise ProgressError(
                    f"{stage_text} is already done for run {run_id!r}; never overwrite done"
                )
            conn.execute(
                "UPDATE cycle_progress SET status = 'failed', artifact_id = NULL, "
                "reason = ?, updated_at = ? WHERE run_id = ? AND stage = ?",
                (reason, stamp.isoformat(), run_id, stage_text),
            )

    def state(self, run_id: str) -> dict[str, StageProgress]:
        """Every stage row for the run, keyed by stage value (``"S1"``...)."""
        with self._connect() as conn:
            self._require_run(conn, run_id)
            rows = conn.execute(
                "SELECT stage, status, artifact_id, reason, updated_at FROM cycle_progress "
                "WHERE run_id = ? ORDER BY stage",
                (run_id,),
            ).fetchall()
        return {row[0]: self._row_to_progress(row) for row in rows}

    # --------------------------------------------------------------- skips

    def record_skip(self, *, session: date, reason: str, now: datetime) -> SessionSkip:
        """Record that a session date was intentionally not run (e.g. a holiday).

        A skip is deliberate history, not a run: it writes no ``cycle_runs``
        row, so it cannot pin a session. Repeating the same skip is a no-op; a
        different reason for the same date, or a real run already on it, refuses.
        """

        if not isinstance(session, date) or isinstance(session, datetime):
            raise ValueError("session must be a date")
        stamp = _aware_now("now", now)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a nonblank string")
        session_text = session.isoformat()
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM cycle_runs WHERE session = ?", (session_text,)
            ).fetchone():
                raise ProgressError(f"session {session_text} already has a run")
            row = conn.execute(
                "SELECT reason, recorded_at FROM cycle_skips WHERE session = ?",
                (session_text,),
            ).fetchone()
            if row is not None:
                if row[0] != reason:
                    raise ProgressError(
                        f"session {session_text} is already skipped with {row[0]!r}"
                    )
                return SessionSkip(session, row[0], datetime.fromisoformat(row[1]))
            conn.execute(
                "INSERT INTO cycle_skips (session, reason, recorded_at) VALUES (?, ?, ?)",
                (session_text, reason, stamp.isoformat()),
            )
            return SessionSkip(session, reason, stamp)

    def skip(self, session: date) -> SessionSkip | None:
        """The recorded skip for a session date, if any."""

        with self._connect() as conn:
            row = conn.execute(
                "SELECT reason, recorded_at FROM cycle_skips WHERE session = ?",
                (session.isoformat(),),
            ).fetchone()
        if row is None:
            return None
        return SessionSkip(session, row[0], datetime.fromisoformat(row[1]))

    def skips(self) -> tuple[SessionSkip, ...]:
        """Every recorded intentional skip, oldest session first."""

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session, reason, recorded_at FROM cycle_skips ORDER BY session"
            ).fetchall()
        return tuple(
            SessionSkip(date.fromisoformat(s), reason, datetime.fromisoformat(at))
            for s, reason, at in rows
        )

    # ------------------------------------------------------------- summary

    def save_summary(self, run_id: str, summary: dict[str, Any]) -> None:
        if not isinstance(summary, dict):
            raise TypeError("summary must be a dict")
        with self._connect() as conn:
            self._require_run(conn, run_id)
            conn.execute(
                "INSERT INTO cycle_summaries (run_id, summary) VALUES (?, ?) "
                "ON CONFLICT (run_id) DO UPDATE SET summary = excluded.summary",
                (run_id, json.dumps(summary, sort_keys=True)),
            )

    def summary(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT summary FROM cycle_summaries WHERE run_id = ?", (run_id,)
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    # ------------------------------------------------------------ cycle lock

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Nonblocking process lock, released by the OS even when its holder dies."""
        lock_path = self.path.with_name(self.path.name + ".lock")
        handle = lock_path.open("a+")
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError(f"another cycle holds the lock at {lock_path}") from None
            yield
        finally:
            handle.close()


__all__ = ["ProgressError", "ProgressStore", "SessionSkip", "StageProgress"]
