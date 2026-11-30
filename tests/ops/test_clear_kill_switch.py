"""The owner-only kill-switch clear command."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

from foundry.risk.kill_switch import KillSwitch, KillSwitchState
from foundry.risk.kill_switch_store import SqliteKillSwitchStore

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("clear_ks", REPO / "tools/clear_kill_switch.py")
assert spec is not None and spec.loader is not None
tool = importlib.util.module_from_spec(spec)
sys.modules["clear_ks"] = tool
spec.loader.exec_module(tool)


def test_clear_requires_owner_flag_and_records_actor(tmp_path: Path) -> None:
    store = SqliteKillSwitchStore.create(tmp_path / "kill.sqlite")
    store.save(KillSwitchState(active=True, reason="test", activated_by="eod",
                               activated_at=datetime(2026, 11, 24, tzinfo=UTC)))
    base = ["--root", str(tmp_path), "--actor", "owner", "--reason", "false positive"]
    assert tool.main(base) == 2
    assert KillSwitch(SqliteKillSwitchStore(tmp_path / "kill.sqlite")).state.active
    assert tool.main([*base, "--i-am-the-owner"]) == 0
    state = KillSwitch(SqliteKillSwitchStore(tmp_path / "kill.sqlite")).state
    assert not state.active and state.cleared_by.startswith("owner")
