"""Durable SQLite store for the kill switch (Foundry-specific).

Design rules:

- A restart cannot clear the switch: state lives in a file, not in memory.
- A missing or damaged file cannot clear it either. The database is created
  once, explicitly, with ``SqliteKillSwitchStore.create``. Opening a path that
  does not hold an initialised store raises ``PersistenceError``, which
  ``KillSwitch.blocks_orders`` treats as active.
- Every change is also appended to an audit table that is never updated.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from foundry.core.errors import PersistenceError
from foundry.risk.kill_switch import KillSwitchState

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kill_switch_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    reason TEXT,
    activated_by TEXT,
    activated_at TEXT,
    cleared_by TEXT,
    cleared_at TEXT
);
CREATE TABLE IF NOT EXISTS kill_switch_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    active INTEGER NOT NULL CHECK (active IN (0, 1)),
    reason TEXT,
    activated_by TEXT,
    activated_at TEXT,
    cleared_by TEXT,
    cleared_at TEXT
);
"""

_COLUMNS = "active, reason, activated_by, activated_at, cleared_by, cleared_at"


def _to_text(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _from_text(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _row(state: KillSwitchState) -> tuple[object, ...]:
    return (
        1 if state.active else 0,
        state.reason,
        state.activated_by,
        _to_text(state.activated_at),
        state.cleared_by,
        _to_text(state.cleared_at),
    )


class SqliteKillSwitchStore:
    """File-backed ``KillSwitchStore``. Open an existing store; never auto-create."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    @classmethod
    def create(cls, path: str | Path) -> SqliteKillSwitchStore:
        """Initialise a new store with an inactive switch. Refuses to overwrite."""

        target = Path(path)
        if target.exists():
            raise PersistenceError(f"kill-switch store already exists: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(sqlite3.connect(target, timeout=5.0)) as connection, connection:
                connection.executescript(_SCHEMA)
                connection.execute(
                    f"INSERT INTO kill_switch_state (id, {_COLUMNS}) VALUES (1, ?, ?, ?, ?, ?, ?)",
                    _row(KillSwitchState()),
                )
        except sqlite3.Error as exc:
            raise PersistenceError(f"cannot create kill-switch store: {target}") from exc
        return cls(target)

    def _connect(self) -> sqlite3.Connection:
        if not self._path.is_file():
            raise PersistenceError(f"kill-switch store is missing: {self._path}")
        try:
            connection = sqlite3.connect(self._path, timeout=5.0)
        except sqlite3.Error as exc:
            raise PersistenceError(f"cannot open kill-switch store: {self._path}") from exc
        try:
            # Also the first real read: a file that is not a database fails here.
            connection.execute("PRAGMA synchronous = FULL")
        except sqlite3.Error as exc:
            connection.close()
            raise PersistenceError(f"cannot open kill-switch store: {self._path}") from exc
        return connection

    def load(self) -> KillSwitchState:
        try:
            with closing(self._connect()) as connection:
                row = connection.execute(
                    f"SELECT {_COLUMNS} FROM kill_switch_state WHERE id = 1"
                ).fetchone()
        except sqlite3.Error as exc:
            raise PersistenceError("kill-switch store cannot be read") from exc
        if row is None:
            raise PersistenceError("kill-switch store holds no state row")
        try:
            if row[0] not in (0, 1):
                raise ValueError("active flag is not 0 or 1")
            return KillSwitchState(
                active=bool(row[0]),
                reason=row[1],
                activated_by=row[2],
                activated_at=_from_text(row[3]),
                cleared_by=row[4],
                cleared_at=_from_text(row[5]),
            )
        except (TypeError, ValueError) as exc:
            raise PersistenceError("kill-switch store holds an invalid state row") from exc

    def save(self, state: KillSwitchState) -> None:
        values = _row(state)
        try:
            with closing(self._connect()) as connection, connection:
                updated = connection.execute(
                    "UPDATE kill_switch_state SET active = ?, reason = ?, activated_by = ?, "
                    "activated_at = ?, cleared_by = ?, cleared_at = ? WHERE id = 1",
                    values,
                )
                if updated.rowcount != 1:
                    raise PersistenceError("kill-switch store holds no state row")
                connection.execute(
                    f"INSERT INTO kill_switch_events (recorded_at, {_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (datetime.now(UTC).isoformat(), *values),
                )
        except sqlite3.Error as exc:
            raise PersistenceError("kill-switch state could not be saved") from exc

    def events(self) -> tuple[tuple[object, ...], ...]:
        """Append-only audit trail, oldest first."""

        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    f"SELECT recorded_at, {_COLUMNS} FROM kill_switch_events ORDER BY event_id"
                ).fetchall()
        except sqlite3.Error as exc:
            raise PersistenceError("kill-switch audit trail cannot be read") from exc
        return tuple(tuple(row) for row in rows)
