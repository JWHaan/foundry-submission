"""Thanksgiving-week entry-point behavior: holiday skip, normal day, early close.

The tools are exercised through their real ``main``/``run`` functions with a
fixed ET timestamp. The gate must fire before any credential file is read or
any feed/broker call happens, so the runner-construction seams are patched with
sentinels that fail the test if they are touched.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import BrokerFacts, FakeBrokerReader

from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.enums import BrokerOrderStatus
from foundry.domain.order import BrokerOrderResult
from foundry.ledger import LedgerStore
from foundry.ops.progress import ProgressError, ProgressStore
from foundry.ops.schedule import ET
from foundry.risk.kill_switch import KillSwitch
from foundry.risk.kill_switch_store import SqliteKillSwitchStore

REPO = Path(__file__).resolve().parents[2]


def _tool(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _et(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=ET)


# ---------------------------------------------------------------- run_cycle


def test_run_cycle_skips_thanksgiving_before_any_credentials_or_feeds(
    tmp_path, monkeypatch, capsys
) -> None:
    cli = _tool("run_cycle")
    monkeypatch.setattr(
        cli, "build_runner", lambda *a, **k: pytest.fail("runner must not be built")
    )
    assert cli.main(["--root", str(tmp_path)], now=_et(26, 7, 30)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "session": "2026-11-26",
        "status": "skipped",
        "reason": "market_holiday_skip",
    }
    # The intentional skip is durably recorded in the same store a run would use.
    skip = ProgressStore(tmp_path / "artifacts" / "cycle.sqlite").skip(date(2026, 11, 26))
    assert skip is not None and skip.reason == "market_holiday_skip"
    # Nothing else was built: no artifacts, no ledger, no prepared rows.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["artifacts"]
    assert sorted(p.name for p in (tmp_path / "artifacts").iterdir()) == ["cycle.sqlite"]


def test_run_cycle_skips_a_non_session_day_the_same_way(tmp_path, monkeypatch, capsys) -> None:
    cli = _tool("run_cycle")
    monkeypatch.setattr(
        cli, "build_runner", lambda *a, **k: pytest.fail("runner must not be built")
    )
    # Saturday 28 Nov: timers never fire, but a manual invocation must still be
    # a clean, recorded skip rather than an error stop.
    assert cli.main(["--root", str(tmp_path)], now=_et(28, 7, 30)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["reason"] == "not_a_session" and out["status"] == "skipped"
    assert ProgressStore(tmp_path / "artifacts" / "cycle.sqlite").skip(
        date(2026, 11, 28)
    ) is not None


def test_run_cycle_a_session_day_still_builds_the_runner(tmp_path, monkeypatch) -> None:
    cli = _tool("run_cycle")
    seen = {}

    def fake_build(root, config, *, clock=None, **_):
        seen["root"], seen["config"] = root, config
        return SimpleNamespace(
            limiter=object(),
            run=lambda: {"status": "completed", "reason": None},
        )

    monkeypatch.setattr(cli, "build_runner", fake_build)
    assert cli.main(["--root", str(tmp_path)], now=_et(25, 7, 30)) == 0
    assert seen["config"].no_executor is False
    assert ProgressStore(tmp_path / "artifacts" / "cycle.sqlite").skips() == ()


def test_run_cycle_the_early_close_morning_is_a_normal_session(tmp_path, monkeypatch) -> None:
    cli = _tool("run_cycle")
    built = []
    monkeypatch.setattr(
        cli,
        "build_runner",
        lambda *a, **k: built.append(a)
        or SimpleNamespace(
            limiter=object(), run=lambda: {"status": "stopped", "reason": "no_executor"}
        ),
    )
    assert cli.main(["--root", str(tmp_path)], now=_et(27, 7, 30)) == 0
    assert built, "a session morning must reach the runner"
    assert ProgressStore(tmp_path / "artifacts" / "cycle.sqlite").skips() == ()


# ------------------------------------------------------------------ run_eod


def test_run_eod_on_thanksgiving_never_demands_a_baseline(tmp_path) -> None:
    cli = _tool("run_eod")
    code, report = cli.run(tmp_path, date(2026, 11, 26), now=_et(26, 16, 30))
    assert code == 0
    assert report == {"session": "2026-11-26", "skipped": "market_holiday_skip"}
    # No ledger, artifacts, reports or broker state was created for the closed day.
    assert list(tmp_path.iterdir()) == []


def test_run_eod_a_closed_session_cannot_be_backfilled_either(tmp_path) -> None:
    cli = _tool("run_eod")
    code, report = cli.run(tmp_path, date(2026, 11, 26), now=_et(27, 12, 35))
    assert code == 0 and report["skipped"] == "market_holiday_skip"


@pytest.mark.parametrize(
    ("when", "reason"),
    [
        (_et(27, 12, 45), "eod_anchor_passed"),  # at the anchor it is too late to act
        (_et(27, 12, 46), "eod_anchor_passed"),
        (_et(27, 13, 20), "eod_anchor_passed"),  # the weekday timer retry is refused
        (_et(27, 16, 20), "eod_anchor_passed"),
        (_et(28, 9, 0), "eod_anchor_passed"),  # backfill is refused as well
    ],
)
def test_run_eod_after_the_early_close_anchor_is_an_intentional_skip(
    tmp_path, when, reason
) -> None:
    cli = _tool("run_eod")
    code, report = cli.run(tmp_path, date(2026, 11, 27), now=when)
    assert code == 0
    assert report["skipped"] == reason
    assert list(tmp_path.iterdir()) == []


def test_run_eod_inside_the_early_close_window_reaches_the_real_work(tmp_path) -> None:
    cli = _tool("run_eod")
    # Inside 12:30-12:45 the gate passes; the run then fails on the empty root
    # (no strategy state), which proves it was not skipped.
    with pytest.raises(OSError):
        cli.run(tmp_path, date(2026, 11, 27), now=_et(27, 12, 35))


def test_run_eod_same_day_outside_the_slot_is_refused(tmp_path) -> None:
    cli = _tool("run_eod")
    for when, reason in ((_et(25, 10, 0), "too_early"), (_et(25, 19, 30), "too_late")):
        code, report = cli.run(tmp_path, date(2026, 11, 25), now=when)
        assert code == 0 and report["skipped"] == reason


def test_run_eod_normal_day_in_slot_reaches_the_real_work(tmp_path) -> None:
    cli = _tool("run_eod")
    with pytest.raises(OSError):
        cli.run(tmp_path, date(2026, 11, 25), now=_et(25, 16, 30))


def test_run_eod_a_prior_full_session_may_be_backfilled(tmp_path) -> None:
    cli = _tool("run_eod")
    # Running the next morning for yesterday's report is allowed on a full
    # session: the marks are settled close marks, not stale intraday ones.
    with pytest.raises(OSError):
        cli.run(tmp_path, date(2026, 11, 25), now=_et(26, 8, 0))


def test_run_eod_main_reports_the_skip_and_exits_clean(tmp_path, monkeypatch, capsys) -> None:
    cli = _tool("run_eod")
    skipped = (0, {"session": "2026-11-26", "skipped": "market_holiday_skip"})
    monkeypatch.setattr(cli, "run", lambda root, session: skipped)
    assert cli.main(["--root", str(tmp_path), "--session", "2026-11-26"]) == 0
    assert json.loads(capsys.readouterr().out)["skipped"] == "market_holiday_skip"


def _frozen_ids() -> dict[str, str]:
    """Identity of the synthetic demo strategy under strategies/."""

    paths = sorted((REPO / "strategies").glob("competition_*.json"))
    assert paths, "no frozen competition strategy in strategies/"
    path = paths[-1]
    export = json.loads(path.read_text(encoding="utf-8"))
    return {
        "frozen_file": path.relative_to(REPO).as_posix(),
        "strategy_id": export["strategy_id"],
        "strategy_hash": export["strategy_hash"],
    }


def _eod_root(tmp_path, monkeypatch, facts: BrokerFacts, *, baseline_cash: float = 10_000.0):
    """A data root the real run() accepts: baseline ledger, live state, fake broker.

    The credential and broker seams are patched so no token file is read and no
    MCP call happens; the account comes from the real configs/live.json because
    run() pins the ledger to it.
    """

    cli = _tool("run_eod")
    live = json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))
    account = PaperAccountContext(**live["account"])
    state = {**_frozen_ids(), "status": "ACTIVE", "transitions": []}
    (tmp_path / "strategy_state.json").write_text(
        json.dumps(state) + "\n", encoding="utf-8"
    )
    ledger = LedgerStore(tmp_path / "ledger.sqlite", account=account)
    # The baseline stamp must sit behind the real clock: reconcile() uses
    # datetime.now(ET), which precedes any timestamp inside the session week.
    ledger.record_snapshot(
        positions=(), cash=baseline_cash, observed_at=_et(18, 9, 30), run_id="baseline"
    )
    # A provisioned data root carries an inactive kill store; run() refuses to
    # recreate one that is missing, so tests must start from the real layout.
    SqliteKillSwitchStore.create(tmp_path / "kill.sqlite")
    broker = FakeBrokerReader(facts)
    monkeypatch.setattr(
        cli, "McpSession", lambda token: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(cli, "MoomooBrokerReader", lambda session, expected: broker)
    return cli, account, broker, ledger


def test_run_eod_an_active_kill_switch_refuses_before_any_broker_read(
    tmp_path, monkeypatch, capsys
) -> None:
    live = json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))
    account = PaperAccountContext(**live["account"])
    cli, _, broker, ledger = _eod_root(
        tmp_path, monkeypatch, BrokerFacts(account=account, cash=10_000.0)
    )
    KillSwitch(SqliteKillSwitchStore(tmp_path / "kill.sqlite")).activate(
        actor="operator", reason="manual halt", occurred_at=_et(25, 15, 0)
    )
    code, report = cli.run(tmp_path, date(2026, 11, 25), now=_et(26, 8, 0))
    assert code == 2 and report["skipped"] == "kill_switch_active"
    assert report["kill_switch"] == {
        "activated_by": "operator",
        "reason": "manual halt",
    }
    # The refusal is a durable report on disk plus a stderr warning, not silence.
    assert "kill_switch_active" in capsys.readouterr().err
    assert json.loads(
        (tmp_path / "reports" / "2026-11-25.json").read_text(encoding="utf-8")
    )["skipped"] == "kill_switch_active"
    assert broker.calls == [] and ledger.navs() == ()


def test_run_eod_an_unmatched_broker_order_activates_the_kill_switch(
    tmp_path, monkeypatch
) -> None:
    live = json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))
    account = PaperAccountContext(**live["account"])
    foreign = BrokerOrderResult(
        intent_id="unauthorised",
        status=BrokerOrderStatus.FILLED,
        broker_order_id="FOREIGN-1",
        filled_quantity=1,
        average_fill_price=50.0,
        received_at=_et(25, 10, 0),
        raw_metadata={},
    )
    cli, _, _, ledger = _eod_root(
        tmp_path,
        monkeypatch,
        BrokerFacts(account=account, orders=(foreign,), cash=10_000.0),
    )
    code, report = cli.run(tmp_path, date(2026, 11, 25), now=_et(26, 8, 0))
    assert code == 2 and report["skipped"] == "kill_switch_activated"
    # The activation is durable: a fresh handle on the same store stays active.
    assert KillSwitch(SqliteKillSwitchStore(tmp_path / "kill.sqlite")).blocks_orders
    # NAV is never written while the kill switch is firing.
    assert ledger.navs() == ()
    assert json.loads(
        (tmp_path / "reports" / "2026-11-25.json").read_text(encoding="utf-8")
    )["skipped"] == "kill_switch_activated"


def test_run_eod_a_zero_nav_and_zero_prior_never_divide(tmp_path, monkeypatch) -> None:
    live = json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))
    account = PaperAccountContext(**live["account"])
    cli, _, _, ledger = _eod_root(
        tmp_path, monkeypatch, BrokerFacts(account=account, cash=0.0), baseline_cash=0.0
    )
    ledger.record_nav(session=date(2026, 11, 24), nav=0.0, observed_at=_et(24, 16, 5))
    code, report = cli.run(tmp_path, date(2026, 11, 25), now=_et(26, 8, 0))
    assert code == 0, report
    assert report["nav"] == 0
    assert report["daily_return"] is None
    assert report["gross_exposure"] is None
    assert report["net_exposure"] is None
    assert ledger.navs() == ((date(2026, 11, 24), 0.0), (date(2026, 11, 25), 0.0))


# -------------------------------------------------------- prepare_market_data


def test_prepare_skips_thanksgiving_without_touching_the_token_or_feeds(
    tmp_path, monkeypatch, capsys
) -> None:
    cli = _tool("prepare_market_data")
    monkeypatch.setattr(
        cli, "McpSession", lambda *a, **k: pytest.fail("token must not be read")
    )
    monkeypatch.setattr(
        cli, "MarketDataJob", lambda *a, **k: pytest.fail("no feed job may be built")
    )
    monkeypatch.setattr(
        cli, "BarCache", lambda *a, **k: pytest.fail("no cache file may be created")
    )
    cli.main(["--root", str(tmp_path), "--session", "2026-11-26"])
    out = json.loads(capsys.readouterr().out)
    assert out == {"session": "2026-11-26", "skipped": "market_holiday_skip"}
    assert list(tmp_path.iterdir()) == []


def test_prepare_a_session_day_runs_normally(tmp_path, monkeypatch, capsys) -> None:
    cli = _tool("prepare_market_data")
    seen = {}

    class FakeResult:
        data_quality_ok = True

        def summary(self):
            return {"session": "2026-11-27", "data_quality_ok": True}

    class FakeJob:
        def __init__(self, **kwargs):
            seen["job"] = kwargs

        def prepare(self, session):
            seen["session"] = session
            return FakeResult()

    monkeypatch.setattr(cli, "McpSession", lambda token: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(cli, "MarketDataJob", FakeJob)
    cli.main(["--root", str(tmp_path), "--session", "2026-11-27"])
    assert seen["session"] == date(2026, 11, 27)
    assert json.loads(capsys.readouterr().out)["data_quality_ok"] is True


# --------------------------------------------------------- progress skips


def test_skip_recording_is_durable_idempotent_and_fail_closed(tmp_path) -> None:
    store = ProgressStore(tmp_path / "cycle.sqlite")
    when = _et(26, 7, 30)
    first = store.record_skip(
        session=date(2026, 11, 26), reason="market_holiday_skip", now=when
    )
    assert first.reason == "market_holiday_skip" and first.recorded_at == when
    # Same reason, again: a no-op that keeps the original stamp.
    again = store.record_skip(
        session=date(2026, 11, 26), reason="market_holiday_skip", now=_et(26, 8, 0)
    )
    assert again == first
    # A different reason for the same date refuses.
    with pytest.raises(ProgressError):
        store.record_skip(session=date(2026, 11, 26), reason="not_a_session", now=when)
    assert store.skip(date(2026, 11, 26)) == first
    assert store.skip(date(2026, 11, 27)) is None
    assert store.skips() == (first,)


def test_a_skip_and_a_real_run_on_the_same_date_refuse_each_other(tmp_path) -> None:
    store = ProgressStore(tmp_path / "cycle.sqlite")
    when = _et(25, 7, 30)
    stamp = store.get_or_create_run(
        session=date(2026, 11, 25),
        strategy_id="s",
        strategy_hash="a" * 64,
        data_cutoff=date(2026, 11, 24),
    )
    with pytest.raises(ProgressError, match="already has a run"):
        store.record_skip(
            session=date(2026, 11, 25), reason="not_a_session", now=when
        )
    resumed = store.get_or_create_run(
        session=date(2026, 11, 25),
        strategy_id="s",
        strategy_hash="a" * 64,
        data_cutoff=date(2026, 11, 24),
    )
    assert resumed.run_id == stamp.run_id


def test_skip_recording_validates_its_inputs(tmp_path) -> None:
    store = ProgressStore(tmp_path / "cycle.sqlite")
    when = _et(26, 7, 30)
    with pytest.raises(ValueError):
        store.record_skip(session=when, reason="x", now=when)  # datetime, not date
    with pytest.raises(ValueError):
        store.record_skip(session=date(2026, 11, 26), reason="  ", now=when)
    with pytest.raises(ValueError):
        store.record_skip(
            session=date(2026, 11, 26), reason="x", now=datetime(2026, 11, 26, 7, 30)
        )
