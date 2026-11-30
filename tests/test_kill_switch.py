"""Kill switch: activation metadata, human-only clear, durable fail-closed store."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from foundry.core.errors import PersistenceError, SafetyError
from foundry.risk.kill_switch import InMemoryKillSwitchStore, KillSwitch, KillSwitchState
from foundry.risk.kill_switch_store import SqliteKillSwitchStore

WHEN = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)


def test_activation_requires_actor_and_reason() -> None:
    switch = KillSwitch(InMemoryKillSwitchStore())
    with pytest.raises(SafetyError):
        switch.activate(actor=" ", reason="drawdown")
    with pytest.raises(SafetyError):
        switch.activate(actor="risk-auditor", reason="")
    assert not switch.active


def test_activation_records_metadata_and_is_idempotent() -> None:
    switch = KillSwitch(InMemoryKillSwitchStore())
    first = switch.activate(actor="risk-auditor", reason="drawdown 10%", occurred_at=WHEN)
    second = switch.activate(actor="someone-else", reason="again")
    assert first.active and first.activated_by == "risk-auditor"
    assert first.activated_at == WHEN
    assert second == first


def test_clear_requires_human_confirmation() -> None:
    switch = KillSwitch(InMemoryKillSwitchStore())
    switch.activate(actor="risk-auditor", reason="drawdown")
    with pytest.raises(SafetyError):
        switch.clear(actor="han", human_confirmed=False)
    assert switch.active


def test_only_an_authorised_human_can_clear() -> None:
    switch = KillSwitch(InMemoryKillSwitchStore(), authorized_clearers=frozenset({"Han"}))
    switch.activate(actor="risk-auditor", reason="drawdown")
    with pytest.raises(SafetyError):
        switch.clear(actor="pm-agent", human_confirmed=True)
    assert switch.active
    cleared = switch.clear(actor="han", human_confirmed=True, occurred_at=WHEN)
    assert not cleared.active and cleared.cleared_by == "han"
    assert cleared.reason == "drawdown"  # the activation record is kept


def test_naive_timestamps_are_rejected() -> None:
    switch = KillSwitch(InMemoryKillSwitchStore())
    with pytest.raises(SafetyError):
        switch.activate(actor="a", reason="r", occurred_at=datetime(2026, 11, 18))
    with pytest.raises(ValueError):
        KillSwitchState(active=True, reason="r", activated_by="a")


# --- SQLite store -----------------------------------------------------------


def test_state_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "state" / "kill_switch.sqlite"
    KillSwitch(SqliteKillSwitchStore.create(path)).activate(
        actor="risk-auditor", reason="drawdown 10%", occurred_at=WHEN
    )
    reopened = KillSwitch(SqliteKillSwitchStore(path))
    assert reopened.active
    assert reopened.blocks_orders
    assert reopened.state.reason == "drawdown 10%"
    assert reopened.state.activated_at == WHEN


def test_new_store_starts_inactive(tmp_path: Path) -> None:
    switch = KillSwitch(SqliteKillSwitchStore.create(tmp_path / "ks.sqlite"))
    assert not switch.active
    assert not switch.blocks_orders


def test_create_refuses_to_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "ks.sqlite"
    SqliteKillSwitchStore.create(path)
    with pytest.raises(PersistenceError):
        SqliteKillSwitchStore.create(path)


def test_missing_store_blocks_orders(tmp_path: Path) -> None:
    switch = KillSwitch(SqliteKillSwitchStore(tmp_path / "never_created.sqlite"))
    assert switch.blocks_orders
    with pytest.raises(PersistenceError):
        _ = switch.active
    assert not (tmp_path / "never_created.sqlite").exists()


def test_deleting_the_store_cannot_clear_an_active_switch(tmp_path: Path) -> None:
    path = tmp_path / "ks.sqlite"
    KillSwitch(SqliteKillSwitchStore.create(path)).activate(actor="a", reason="r")
    path.unlink()
    assert KillSwitch(SqliteKillSwitchStore(path)).blocks_orders


def test_corrupt_store_blocks_orders(tmp_path: Path) -> None:
    path = tmp_path / "ks.sqlite"
    path.write_bytes(b"this is not a sqlite database")
    assert KillSwitch(SqliteKillSwitchStore(path)).blocks_orders


def test_store_without_a_state_row_blocks_orders(tmp_path: Path) -> None:
    path = tmp_path / "ks.sqlite"
    SqliteKillSwitchStore.create(path)
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM kill_switch_state")
    connection.close()
    switch = KillSwitch(SqliteKillSwitchStore(path))
    assert switch.blocks_orders
    with pytest.raises(PersistenceError):
        switch.activate(actor="a", reason="r")


def test_every_change_is_appended_to_the_audit_trail(tmp_path: Path) -> None:
    store = SqliteKillSwitchStore.create(tmp_path / "ks.sqlite")
    switch = KillSwitch(store, authorized_clearers=frozenset({"han"}))
    switch.activate(actor="risk-auditor", reason="drawdown")
    switch.clear(actor="han", human_confirmed=True)
    switch.activate(actor="monitor", reason="reconciliation failure")
    events = store.events()
    assert [event[1] for event in events] == [1, 0, 1]
    assert events[2][2] == "reconciliation failure"
