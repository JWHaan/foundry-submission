"""Preflight readiness check, degraded-cycle exit code, rehearsal classification, alert."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from foundry.ops import alert
from foundry.ops.schedule import ET

REPO = Path(__file__).resolve().parents[2]


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


preflight = _load("tools/preflight.py", "preflight_under_test")
run_cycle = _load("tools/run_cycle.py", "run_cycle_under_test")
rehearse = _load("scripts/rehearse_cycle.py", "rehearse_under_test")

MONDAY = datetime(2026, 11, 23, 6, 30, tzinfo=ET)
THANKSGIVING = datetime(2026, 11, 26, 6, 30, tzinfo=ET)


def _root(tmp_path: Path, *, status: str = "ACTIVE") -> Path:
    root = tmp_path / "data"
    root.mkdir()
    (root / "strategy_state.json").write_text(
        json.dumps({"strategy_id": "s1", "status": status}), encoding="utf-8"
    )
    return root


def _eod(root: Path, day: str, **report) -> None:
    (root / "reports").mkdir(exist_ok=True)
    base = {
        "session": day,
        "reconciliation": {
            "positions_match": True,
            "orders_match": True,
            "breaks": [],
            "unmatched_broker_orders": [],
        },
    }
    base.update(report)
    (root / "reports" / f"{day}.json").write_text(json.dumps(base), encoding="utf-8")


def _by_name(checks):
    return {c.name: c for c in checks}


# -- preflight ------------------------------------------------------------------------


def test_holiday_is_skipped_without_touching_root(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    assert preflight.main(["--root", str(root), "--offline", "--no-alert"], now=THANKSGIVING) == 0
    assert not root.exists()


def test_clean_offline_preflight_passes_and_records(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _eod(root, "2026-11-20")
    rc = preflight.main(["--root", str(root), "--offline", "--no-alert"], now=MONDAY)
    out = json.loads((root / "ops" / "preflight" / "2026-11-23.json").read_text())
    names = _by_name(preflight.Check(**c) for c in out["checks"])
    assert names["previous_eod"].status == "ok"
    assert names["strategy"].status == "ok"
    assert names["qoder"].status == "skip" and names["broker"].status == "skip"
    # Missing rehearsal / kill store / progress store are warnings, not failures.
    assert names["rehearsal"].status == "warn"
    assert rc == (1 if out["status"] == "fail" else 0)
    assert all(c.status != "fail" for c in names.values() if c.name != "seat_definitions")


def test_suspended_strategy_fails(tmp_path: Path) -> None:
    root = _root(tmp_path, status="SUSPENDED")
    assert preflight.check_strategy(root).status == "fail"


def test_refused_or_broken_previous_eod_fails(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _eod(root, "2026-11-20", skipped="kill_switch_active")
    assert preflight.check_previous_eod(root, MONDAY.date()).status == "fail"
    _eod(root, "2026-11-20", reconciliation={"positions_match": True, "orders_match": True,
                                             "breaks": [{"kind": "CASH_MISMATCH"}]})
    assert preflight.check_previous_eod(root, MONDAY.date()).status == "fail"


def test_active_kill_switch_fails(tmp_path: Path) -> None:
    from foundry.risk.kill_switch import KillSwitchState
    from foundry.risk.kill_switch_store import SqliteKillSwitchStore

    root = _root(tmp_path)
    store = SqliteKillSwitchStore.create(root / "kill.sqlite")
    assert preflight.check_kill_switch(root).status == "ok"
    store.save(
        KillSwitchState(active=True, reason="test", activated_by="tester",
                        activated_at=datetime(2026, 11, 23, 6, 0, tzinfo=ET))
    )
    assert preflight.check_kill_switch(root).status == "fail"


def test_claimed_session_fails_and_store_is_not_modified(tmp_path: Path) -> None:
    from foundry.ops.progress import ProgressStore

    root = _root(tmp_path)
    path = root / "artifacts" / "cycle.sqlite"
    ProgressStore(path)  # schema only
    assert preflight.check_session_unclaimed(root, MONDAY.date()).status == "ok"
    import sqlite3

    with sqlite3.connect(path) as db:
        cols = [r[1] for r in db.execute("PRAGMA table_info(cycle_runs)")]
        values = {c: "x" for c in cols}
        values.update(session="2026-11-23", attempt=1)
        db.execute(
            f"INSERT INTO cycle_runs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [values[c] for c in cols],
        )
    before = path.stat().st_mtime_ns, path.read_bytes()
    check = preflight.check_session_unclaimed(root, MONDAY.date())
    assert check.status == "fail" and "1 run(s)" in check.detail
    assert (path.stat().st_mtime_ns, path.read_bytes()) == before


@pytest.mark.parametrize(
    ("status", "expected"), [("pass", "ok"), ("degraded", "fail"), ("fail", "fail")]
)
def test_rehearsal_result_is_read(tmp_path: Path, status: str, expected: str) -> None:
    root = _root(tmp_path)
    path = root / "ops" / "rehearsal" / "2026-11-23.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"status": status, "seat_health": {"researcher": "valid"}}))
    assert preflight.check_rehearsal(root, MONDAY.date()).status == expected


def test_network_probe_crash_is_a_failed_check(tmp_path: Path, monkeypatch) -> None:
    root = _root(tmp_path)

    def check_boom():
        raise RuntimeError("no route")

    def check_fine():
        return preflight.Check("fine", "ok")

    monkeypatch.setattr(preflight, "NETWORK_CHECKS", (check_boom, check_fine))
    monkeypatch.setattr(preflight, "check_code", lambda: preflight.Check("code", "ok"))
    checks = _by_name(preflight.run_checks(root, MONDAY.date()))
    assert checks["boom"].status == "fail"
    assert checks["fine"].status == "ok"


def _reconciliation_root(tmp_path: Path, monkeypatch, *, broker_cash: float):
    """A seeded ledger (10,000 cash, 4 AAPL) and a fake broker read with ``broker_cash``."""

    from foundry.broker import mcp, reader
    from foundry.cloud.execution_contract import PaperAccountContext
    from foundry.domain.order import BrokerPosition
    from foundry.ledger.store import LedgerStore

    account = PaperAccountContext(acc_id="paper-001", market=100, verified_paper=True)
    root = _root(tmp_path)
    token = tmp_path / "token.json"
    token.write_text("{}", encoding="utf-8")
    aapl = BrokerPosition(symbol="AAPL", quantity=4, market_price=250.0)
    LedgerStore(root / "ledger.sqlite", account=account).record_snapshot(
        positions=(aapl,), cash=10_000.0, observed_at=MONDAY, run_id="eod-2026-11-20"
    )

    class FakeReader:
        def __init__(self, session, expected):
            assert expected == account

        def account(self):
            return account

        def positions(self):
            return (aapl,)

        def orders(self, session):
            return ()

        def cash(self):
            return broker_cash

    monkeypatch.setattr(reader, "MoomooBrokerReader", FakeReader)
    monkeypatch.setattr(mcp, "McpSession", lambda path: object())
    monkeypatch.setattr(
        preflight,
        "_live",
        lambda: {
            "account": {"acc_id": "paper-001", "market": 100, "verified_paper": True},
            "moomoo_token": str(token),
        },
    )
    return root


def test_live_reconciliation_matches_without_touching_the_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    root = _reconciliation_root(tmp_path, monkeypatch, broker_cash=10_000.0)
    files = sorted(root.iterdir())
    stamps = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in files}
    check = preflight.check_reconciliation(root, MONDAY.date())
    assert check.status == "ok", check.detail
    assert sorted(root.iterdir()) == files
    assert {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in files} == stamps


def test_live_reconciliation_fails_on_what_would_stop_the_guard(
    tmp_path: Path, monkeypatch
) -> None:
    # 11-27: previous_eod was clean, but broker cash had moved $5.82 over the holiday
    # and the 07:33 guard suspended the strategy. The preflight now sees it at 06:30.
    root = _reconciliation_root(tmp_path, monkeypatch, broker_cash=9_994.18)
    check = preflight.check_reconciliation(root, MONDAY.date())
    assert check.status == "fail"
    assert "cash_mismatch" in check.detail and "9994.18" in check.detail


def test_failed_preflight_alerts_and_exits_1(tmp_path: Path, monkeypatch) -> None:
    root = _root(tmp_path, status="SUSPENDED")
    sent = []
    monkeypatch.setattr(alert, "send_alert", lambda title, lines: sent.append((title, lines)))
    assert preflight.main(["--root", str(root), "--offline"], now=MONDAY) == 1
    assert sent and "FAILED" in sent[0][0]
    assert any(line.startswith("strategy:") for line in sent[0][1])


# -- run_cycle exit codes -------------------------------------------------------------


def test_cycle_exit_codes(capsys) -> None:
    ok = {"status": "completed", "reason": None, "seat_health": {"researcher": "valid"}}
    assert run_cycle.cycle_exit_code(ok) == 0
    stopped = {"status": "stopped", "reason": "data_quality", "seat_health": {}}
    assert run_cycle.cycle_exit_code(stopped) == 3
    # The 11-23 shape: completed, no orders, researcher defaulted -> never silent.
    degraded = {
        "status": "completed",
        "reason": "no_orders",
        "seat_health": {"researcher": "defaulted", "pm": "valid"},
    }
    assert run_cycle.cycle_exit_code(degraded) == 4
    assert "researcher" in capsys.readouterr().err
    assert run_cycle.cycle_exit_code({"status": "x", "reason": "no_executor"}) == 0
    # A review accepted on its retry is healthy, not degraded (11-24 07:20 false alarm).
    retried = {"status": "completed", "reason": None, "seat_health": {"researcher": "retried"}}
    assert run_cycle.cycle_exit_code(retried) == 0


# -- rehearsal classification ---------------------------------------------------------


def test_rehearsal_classification() -> None:
    valid = {"researcher": "valid", "pm": "valid", "risk_auditor": "valid"}
    assert rehearse.classify({"reason": "no_executor", "seat_health": valid}) == ("pass", 0)
    assert rehearse.classify(
        {"reason": "no_executor", "seat_health": {**valid, "researcher": "defaulted"}}
    ) == ("degraded", 4)
    assert rehearse.classify({"reason": "no_executor", "seat_health": {}}) == ("degraded", 4)
    assert rehearse.classify({"reason": "data_quality"}) == ("fail", 3)
    # 11-24: every seat valid, then S6 stopped on quote age because the rehearsal clock
    # runs hours ahead of the live quotes. Expected for a shifted clock, so a pass...
    s6 = {"reason": "stale_data", "stop": {"stage": "S6", "failure": "DATA_QUALITY"}}
    assert rehearse.classify({**s6, "seat_health": valid}) == ("pass", 0)
    record = rehearse.result_record({**s6, "seat_health": valid}, "pass",
                                    datetime(2026, 11, 24, 7, 25, tzinfo=ET))
    assert record["note"] and "shifted clock" in record["note"]
    # ...but never when a seat was degraded, and never for stale data before S6.
    assert rehearse.classify(
        {**s6, "seat_health": {**valid, "researcher": "defaulted"}}
    ) == ("degraded", 4)
    early = {"reason": "stale_data", "stop": {"stage": "S1"}, "seat_health": valid}
    assert rehearse.classify(early) == ("fail", 3)
    # A missing seat is not a pass.
    assert rehearse.classify({"reason": "no_executor", "seat_health": {"pm": "valid"}}) == (
        "degraded",
        4,
    )


def test_rehearsal_refuses_a_used_root_and_skips_holidays(tmp_path: Path) -> None:
    used = tmp_path / "used"
    used.mkdir()
    (used / "x").write_text("")
    assert rehearse.main(["--root", str(used), "--start", "2026-11-24T07:25"]) == 2
    fresh = tmp_path / "fresh"
    assert rehearse.main(["--root", str(fresh), "--start", "2026-11-26T07:25"]) == 0
    assert not fresh.exists()


# -- alert ----------------------------------------------------------------------------


def test_alert_is_disabled_without_url(monkeypatch) -> None:
    monkeypatch.delenv(alert.ALERT_ENV, raising=False)
    assert alert.send_alert("t", ["x"]) is False


def test_alert_posts_and_never_raises(monkeypatch) -> None:
    import httpx

    calls = []

    def fake_post(url, **kw):
        calls.append((url, kw))
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    assert alert.send_alert("title", ["a", "b"], url="https://example.invalid/t") is True
    assert calls[0][1]["content"] == b"a\nb"

    def broken(url, **kw):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", broken)
    assert alert.send_alert("title", ["a"], url="https://example.invalid/t") is False
    assert alert.main(["cycle", "4"]) == 0
