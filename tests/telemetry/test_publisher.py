"""Publisher tests over schema-realistic runtime databases.

The databases are created from the production ``_SCHEMA`` strings and hashed with the
production digest helpers, but never through store constructors, so a test cannot
depend on (or accidentally trigger) a writable open of a runtime store.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts import reasoning
from foundry.artifacts import store as artifact_store
from foundry.core.ids import canonical_json, content_hash
from foundry.domain.order import BrokerPosition
from foundry.ledger import store as ledger_store
from foundry.ledger.store import FillRecord
from foundry.ops import progress
from foundry.risk import kill_switch_store
from foundry.telemetry import publisher, reader
from foundry.telemetry.models import Manifest, TelemetrySnapshot

CANARY = "CANARY_SECRET_9f3a"
BASE = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)


def at(hours: float = 0.0, *, base: datetime = BASE) -> datetime:
    return base + timedelta(hours=hours)


def session_text(offset: int) -> str:
    return (date(2026, 10, 1) + timedelta(days=offset)).isoformat()


# ----------------------------------------------------------------- builders


def _open(path: Path, schema: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None)
    connection.executescript(schema)
    return connection


def make_ledger(
    path: Path,
    *,
    snapshots: Iterable[tuple[list[BrokerPosition], float, datetime, str]] = (),
    navs: Iterable[tuple[str, float, datetime]] = (),
) -> sqlite3.Connection:
    db = _open(path, ledger_store._SCHEMA)
    db.executemany(
        "INSERT INTO ledger_meta (key, value) VALUES (?, ?)",
        [("schema_version", "1"), ("acc_id", "acc_fixture"), ("market", "US")],
    )
    for index, (positions, cash, observed, run_id) in enumerate(snapshots):
        ordered = sorted(positions, key=lambda p: p.symbol)
        rows = [
            {"symbol": p.symbol, "quantity": p.quantity, "market_price": p.market_price}
            for p in ordered
        ]
        db.execute(
            "INSERT INTO positions_snapshot (is_baseline, positions, cash, sha256, observed_at, "
            "run_id) VALUES (?, ?, ?, ?, ?, ?)",
            (
                1 if index == 0 else 0,
                canonical_json(rows),
                cash,
                ledger_store.snapshot_digest(positions, cash),
                observed.isoformat(),
                run_id,
            ),
        )
    for session, nav, observed in navs:
        db.execute(
            "INSERT INTO nav_daily (session, nav, observed_at) VALUES (?, ?, ?)",
            (session, nav, observed.isoformat()),
        )
    return db


def add_intent(
    db: sqlite3.Connection,
    *,
    run_id: str,
    intent_id: str,
    symbol: str,
    side: str,
    current: float,
    delta: float,
    price: float,
    at_time: datetime = BASE,
) -> None:
    payload = {
        "intent_id": intent_id,
        "strategy_id": "strategy_fixture",
        "symbol": symbol,
        "side": side,
        "target_qty": current + delta,
        "current_qty": current,
        "delta_qty": delta,
        "reference_price": price,
        "decision_timestamp": at_time.isoformat(),
        "planned_execution_date": "2026-11-18",
        "reason": f"reason {CANARY}",
    }
    db.execute(
        "INSERT INTO intents (intent_id, payload, sha256, run_id, recorded_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (intent_id, canonical_json(payload), content_hash(payload), run_id, at_time.isoformat()),
    )


def add_approval(
    db: sqlite3.Connection,
    *,
    run_id: str,
    intent_id: str,
    symbol: str,
    side: str,
    quantity: float,
    planned: float,
    price: float,
    allowed: bool = True,
    at_time: datetime = BASE,
) -> None:
    order = {
        "intent_id": intent_id,
        "strategy_id": "strategy_fixture",
        "symbol": symbol,
        "side": side,
        "quantity": quantity,
        "reference_price": price,
        "order_type": "NORMAL",
        "remark": intent_id,
    }
    payload = {
        "order": order,
        "planned_qty": planned,
        "auditor_verdict": "approve",
        "engine_allowed": allowed,
        "engine_blocked_reason": None if allowed else f"blocked {CANARY}",
    }
    db.execute(
        "INSERT INTO approvals (intent_id, payload, sha256, run_id, recorded_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (intent_id, canonical_json(payload), content_hash(payload), run_id, at_time.isoformat()),
    )


def add_submission(db: sqlite3.Connection, *, run_id: str, intent_id: str) -> None:
    db.execute(
        "INSERT INTO submissions (intent_id, run_id, claimed_at) VALUES (?, ?, ?)",
        (intent_id, run_id, BASE.isoformat()),
    )


def add_broker(
    db: sqlite3.Connection,
    *,
    intent_id: str,
    broker_order_id: str | None,
    status: str,
    observed: datetime = BASE,
) -> None:
    payload = {
        "intent_id": intent_id,
        "status": status,
        "broker_order_id": broker_order_id,
        "filled_quantity": None,
        "average_fill_price": None,
        "message": f"broker says {CANARY}",
        "raw_metadata": {"account": CANARY, "url": f"https://x.invalid/{CANARY}"},
        "received_at": observed.isoformat(),
    }
    db.execute(
        "INSERT INTO broker_orders (intent_id, broker_order_id, payload, sha256, observed_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            intent_id,
            broker_order_id,
            canonical_json(payload),
            content_hash({"payload": payload, "observed_at": observed.isoformat()}),
            observed.isoformat(),
        ),
    )


def add_fill(
    db: sqlite3.Connection,
    *,
    intent_id: str,
    broker_order_id: str,
    quantity: float,
    notional: float,
    observed: datetime,
) -> None:
    record = FillRecord(
        broker_order_id=broker_order_id,
        intent_id=intent_id,
        cumulative_quantity=quantity,
        cumulative_notional=notional,
        observed_at=observed,
    )
    db.execute(
        "INSERT INTO fills (broker_order_id, intent_id, cumulative_quantity, "
        "cumulative_notional, observed_at, sha256) VALUES (?, ?, ?, ?, ?, ?)",
        (
            broker_order_id,
            intent_id,
            quantity,
            notional,
            observed.isoformat(),
            ledger_store._fill_digest(record),
        ),
    )


def add_event(
    db: sqlite3.Connection, *, kind: str, intent_id: str | None, payload: dict[str, Any]
) -> None:
    event_id = f"{kind}:{intent_id}:{content_hash(payload)[:12]}"
    occurred = BASE.isoformat()
    digest = content_hash(
        {
            "event_id": event_id,
            "kind": kind,
            "intent_id": intent_id,
            "payload": payload,
            "occurred_at": occurred,
        }
    )
    db.execute(
        "INSERT INTO ledger_events (event_id, kind, intent_id, payload, sha256, occurred_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (event_id, kind, intent_id, canonical_json(payload), digest, occurred),
    )


def make_artifacts(
    path: Path,
    rows: Iterable[tuple[str, str, str, str | None, int | None, float | None, datetime]] = (),
    vetoes: Iterable[tuple[str, str, list[str], str, datetime]] = (),
) -> None:
    """Rows: (run_id, cycle_date, producer, outcome, attempts, credits, created_at)."""

    db = _open(path, artifact_store._SCHEMA + reasoning.SCHEMA)
    types = {
        "researcher": "researcher_review",
        "pm": "pm_decision",
        "risk_auditor": "risk_review",
        "executor": "execution_report",
    }
    for index, (run_id, cycle_date, producer, outcome, attempts, credits, created) in enumerate(
        rows
    ):
        db.execute(
            "INSERT INTO artifacts (artifact_id, artifact_type, run_id, cycle_date, stage, "
            "producer, strategy_hash, payload_sha256, envelope_sha256, outcome, model, attempts, "
            "tokens_in, tokens_out, cost_credits, created_at, path) "
            "VALUES (?, ?, ?, ?, 'S2', ?, ?, ?, ?, ?, 'model-x', ?, 1, 1, ?, ?, ?)",
            (
                f"art_{index}",
                types[producer],
                run_id,
                cycle_date,
                producer,
                "0" * 64,
                "1" * 64,
                "2" * 64,
                outcome,
                attempts,
                credits,
                created.isoformat(),
                f"artifacts/{index}.json",
            ),
        )
    for seq, (run_id, cycle_date, symbol, codes, note, created) in enumerate(vetoes):
        db.execute(
            "INSERT INTO reasoning (artifact_id, seq, run_id, cycle_date, stage, seat, model, "
            "outcome, subject, symbol, action, codes, confidence, evidence_refs, note, rationale, "
            "raw_refs, session_id, created_at) VALUES (?, ?, ?, ?, 'S2', 'researcher', 'model-x', "
            "'valid', ?, ?, 'veto', ?, 'high', ?, ?, ?, ?, ?, ?)",
            (
                f"art_v{seq}",
                seq,
                run_id,
                cycle_date,
                symbol,
                symbol,
                json.dumps(codes),
                json.dumps([f"https://evidence.invalid/{CANARY}"]),
                note,
                f"rationale {CANARY}",
                json.dumps([f"raw/{CANARY}.txt"]),
                f"session_{CANARY}",
                created.isoformat(),
            ),
        )
    db.close()


def make_cycle(
    path: Path,
    runs: Iterable[tuple[str, str]],
    stages: Iterable[tuple[str, str, str, datetime]] = (),
    summaries: dict[str, dict[str, Any]] | None = None,
) -> None:
    db = _open(path, progress._SCHEMA)
    for run_id, session in runs:
        db.execute(
            "INSERT INTO cycle_runs (run_id, session, strategy_id, strategy_hash, data_cutoff, "
            "created_at) VALUES (?, ?, 'strategy_fixture', ?, '2026-11-17', ?)",
            (run_id, session, "a" * 64, BASE.isoformat()),
        )
    for run_id, stage, status, updated in stages:
        db.execute(
            "INSERT INTO cycle_progress (run_id, stage, status, artifact_id, reason, updated_at) "
            "VALUES (?, ?, ?, NULL, NULL, ?)",
            (run_id, stage, status, updated.isoformat()),
        )
    for run_id, summary in (summaries or {}).items():
        db.execute(
            "INSERT INTO cycle_summaries (run_id, summary) VALUES (?, ?)",
            (run_id, json.dumps(summary, sort_keys=True)),
        )
    db.close()


def make_kill(path: Path, *, active: bool, events: Iterable[datetime] = ()) -> None:
    db = _open(path, kill_switch_store._SCHEMA)
    db.execute(
        "INSERT INTO kill_switch_state (id, active, reason, activated_by, activated_at, "
        "cleared_by, cleared_at) VALUES (1, ?, NULL, NULL, NULL, NULL, NULL)",
        (1 if active else 0,),
    )
    for when in events:
        db.execute(
            "INSERT INTO kill_switch_events (recorded_at, active, reason, activated_by, "
            "activated_at, cleared_by, cleared_at) VALUES (?, ?, NULL, NULL, NULL, NULL, NULL)",
            (when.isoformat(), 1 if active else 0),
        )
    db.close()


def file_digests(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def project(root: Path, **kwargs: Any) -> dict[str, Any]:
    snapshot = publisher.build_snapshot(root, now=at(1), **kwargs)
    text = publisher.snapshot_bytes(snapshot).decode("utf-8")
    TelemetrySnapshot.model_validate_json(text)
    return json.loads(text)


@pytest.fixture
def runtime(tmp_path: Path) -> Path:
    root = tmp_path / "runtime"
    (root / "artifacts").mkdir(parents=True)
    return root


def write_live_runtime(root: Path) -> None:
    """A two-session runtime: newest snapshot, cumulative fills, approvals and vetoes."""

    run_old, run_new = "run_old_1", "run_new_2"
    navs = [(session_text(i), 100000.0 + i * 100.0, at(i)) for i in range(0, 22)]
    ledger = make_ledger(
        root / "ledger.sqlite",
        snapshots=[
            (
                [BrokerPosition(symbol="AAPL", quantity=10, market_price=100.0)],
                5000.0,
                at(-48),
                run_old,
            ),  # baseline
            (
                [
                    BrokerPosition(symbol="MSFT", quantity=50, market_price=200.0),
                    BrokerPosition(symbol="AAPL", quantity=40, market_price=110.0),
                ],
                2000.0,
                at(1),
                run_new,
            ),
        ],
        navs=navs,
    )
    add_intent(
        ledger,
        run_id=run_new,
        intent_id="intent_buy",
        symbol="MSFT",
        side="BUY",
        current=50,
        delta=20,
        price=200.0,
    )
    add_approval(
        ledger,
        run_id=run_new,
        intent_id="intent_buy",
        symbol="MSFT",
        side="BUY",
        quantity=20,
        planned=20,
        price=200.0,
    )
    add_submission(ledger, run_id=run_new, intent_id="intent_buy")
    add_broker(ledger, intent_id="intent_buy", broker_order_id="bo_1", status="ACCEPTED")
    # Cumulative fills: 10 @ 201, then 15 more (total 25 @ avg 201.8), then total 20.
    add_fill(
        ledger,
        intent_id="intent_buy",
        broker_order_id="bo_1",
        quantity=10,
        notional=2010.0,
        observed=at(1.1),
    )
    add_fill(
        ledger,
        intent_id="intent_buy",
        broker_order_id="bo_1",
        quantity=20,
        notional=4040.0,
        observed=at(1.2),
    )
    add_fill(
        ledger,
        intent_id="intent_buy",
        broker_order_id="bo_1",
        quantity=20,
        notional=4040.0,
        observed=at(1.2),
    )  # exact duplicate of the latest total
    add_intent(
        ledger,
        run_id=run_new,
        intent_id="intent_sell",
        symbol="AAPL",
        side="SELL",
        current=40,
        delta=-10,
        price=110.0,
    )
    add_approval(
        ledger,
        run_id=run_new,
        intent_id="intent_sell",
        symbol="AAPL",
        side="SELL",
        quantity=10,
        planned=10,
        price=110.0,
    )
    add_submission(ledger, run_id=run_new, intent_id="intent_sell")
    add_broker(ledger, intent_id="intent_sell", broker_order_id="bo_2", status="FILLED")
    add_fill(
        ledger,
        intent_id="intent_sell",
        broker_order_id="bo_2",
        quantity=10,
        notional=1095.0,
        observed=at(1.3),
    )  # sold below reference: adverse
    add_intent(
        ledger,
        run_id=run_new,
        intent_id="intent_blocked",
        symbol="TSLA",
        side="BUY",
        current=0,
        delta=5,
        price=300.0,
    )
    add_event(
        ledger,
        kind="blocks",
        intent_id="intent_blocked",
        payload={
            "intent_id": "intent_blocked",
            "symbol": "TSLA",
            "planned_qty": 5.0,
            "reason": "engine_block",
            "detail": f"detail {CANARY}",
        },
    )
    ledger.commit()
    ledger.close()
    make_artifacts(
        root / "artifacts" / "index.sqlite",
        rows=[
            (run_new, "2026-11-18", "researcher", "valid", 1, 2.5, at(0.2)),
            (run_new, "2026-11-18", "pm", "valid_after_retry", 2, 1.0, at(0.4)),
            (run_new, "2026-11-18", "risk_auditor", "defaulted", 1, None, at(0.6)),
            (run_new, "2026-11-18", "executor", "valid", 1, 0.5, at(1.4)),
        ],
        vetoes=[
            (run_new, "2026-11-18", "TSLA", ["earnings_event", "invented_code"], None, at(0.2)),
            (run_new, "2026-11-18", "AAPL", ["liquidity"], f"note {CANARY}", at(0.2)),
        ],
    )
    make_cycle(
        root / "artifacts" / "cycle.sqlite",
        runs=[(run_old, "2026-11-17"), (run_new, "2026-11-18")],
        stages=[
            (run_new, "guard", "done", at(0.0)),
            (run_new, "S2", "done", at(0.2)),
            (run_new, "S4", "done", at(0.5)),
            (run_new, "S7", "done", at(1.1)),
            (run_new, "S8", "done", at(1.4)),
            (run_old, "S8", "done", at(-24)),
        ],
        summaries={
            run_new: {
                "status": "completed",
                "reason": None,
                "account": {"acc_id": CANARY},
                "detail": f"free text {CANARY}",
                "seat_health": {
                    "researcher": "timed-out",
                    "pm": "retried",
                    "risk_auditor": "valid",
                    "executor": "valid",
                },
                "seat_details": {
                    "researcher": {"credits": 3.5, "outcome": "defaulted"},
                    "pm": {"credits": 1.25},
                },
                "policy": {
                    "research": {
                        "raw_vetoes": ["AAPL", "TSLA"],
                        "vetoes": [],
                        "degraded": True,
                        "over_cap": False,
                        "gross_scale_ceiling": 0.5,
                        "entries_frozen": True,
                        "pack_sha256": CANARY,
                    }
                },
                "effective_pm": {
                    "gross_scale": 0.5,
                    "pause": False,
                    "veto_rulings": [],
                    "rationale": CANARY,
                },
            },
            run_old: {"status": "completed", "seat_health": {"researcher": "valid"}},
        },
    )
    make_kill(root / "kill.sqlite", active=False, events=[at(-1)])


# ------------------------------------------------------------- null data


def test_empty_root_renders_stub_with_null_controls_and_creates_nothing(runtime: Path) -> None:
    before = file_digests(runtime)
    payload = project(runtime)
    assert file_digests(runtime) == before
    assert payload["mode"] == "stub"
    assert payload["sources"]["ledger"] == {"state": "missing", "observed_at": None}
    assert payload["summary"]["equity"] is None
    assert payload["summary"]["sharpe"] is None
    assert payload["performance"]["history"] == []
    assert payload["governance"]["kill_switch_active"] is None
    assert payload["governance"]["fail_closed"] == "unknown"
    assert payload["governance"]["reconciliation"] == "unknown"
    assert payload["governance"]["degradation"] == "unknown"
    assert all(seat["health"] == "unknown" for seat in payload["governance"]["seats"])
    assert payload["cycles"] == []
    assert "partial_sources" in payload["limitations"]
    assert "benchmark_unavailable" in payload["limitations"]


def test_artifact_only_stub_gives_seat_outcomes_without_fake_cycle_or_kill(runtime: Path) -> None:
    make_artifacts(
        runtime / "artifacts" / "index.sqlite",
        rows=[
            ("run_stub", "2026-11-18", "researcher", "defaulted", 2, None, at(0.1)),
            ("run_stub", "2026-11-18", "pm", "valid", 1, 0.25, at(0.2)),
        ],
    )
    payload = project(runtime)
    seats = {seat["seat"]: seat for seat in payload["governance"]["seats"]}
    assert seats["researcher"]["health"] == "defaulted"
    assert seats["pm"]["health"] == "valid"
    assert seats["pm"]["credits"] == 0.25
    assert seats["pm"]["latency_ms"] is None
    assert seats["executor"]["health"] == "unknown"
    assert payload["mode"] == "stub"
    assert payload["cycles"] == []
    assert payload["governance"]["kill_switch_active"] is None
    assert payload["governance"]["fail_closed"] == "unknown"
    assert payload["governance"]["reconciliation"] == "unknown"


def test_empty_ledger_is_stub_and_marked_empty(runtime: Path) -> None:
    make_ledger(runtime / "ledger.sqlite").close()
    payload = project(runtime)
    assert payload["sources"]["ledger"]["state"] == "empty"
    assert payload["mode"] == "stub"


# ----------------------------------------------------------- live metrics


def test_newest_positions_snapshot_is_used_not_the_baseline(runtime: Path) -> None:
    write_live_runtime(runtime)
    payload = project(runtime)
    positions = {p["symbol"]: p for p in payload["portfolio"]["positions"]}
    assert set(positions) == {"AAPL", "MSFT"}
    assert positions["AAPL"]["qty"] == 40
    assert positions["AAPL"]["avg_price"] is None
    assert positions["AAPL"]["pnl"] is None
    assert positions["AAPL"]["sector"] == "Information Technology"
    assert positions["MSFT"]["sector"] == "Information Technology"
    assert payload["mode"] == "live"
    assert payload["sources"]["ledger"]["state"] == "available"
    assert payload["summary"]["cash"] == 2000.0


def test_nav_history_is_ordered_and_summary_uses_nav_change(runtime: Path) -> None:
    write_live_runtime(runtime)
    payload = project(runtime)
    history = payload["performance"]["history"]
    sessions = [point["session"] for point in history]
    assert sessions == sorted(sessions)
    assert history[0]["return_pct"] == 0.0
    assert history[0]["benchmark_return_pct"] is None
    assert payload["summary"]["return_pct"] == pytest.approx(
        (100000 + 21 * 100) / 100000 * 100 - 100
    )
    assert payload["summary"]["benchmark_return_pct"] is None
    assert payload["summary"]["max_drawdown"] == 0.0
    assert "nav_change_not_flow_adjusted" in payload["limitations"]
    assert "benchmark_unavailable" in payload["limitations"]


def test_sharpe_requires_twenty_returns_and_is_daily_252(runtime: Path) -> None:
    navs = [(session_text(i), 100.0 + (i % 3) * 0.7 + i * 0.1, at(i)) for i in range(21)]
    make_ledger(runtime / "ledger.sqlite", navs=navs).close()
    enough = project(runtime)
    assert isinstance(enough["summary"]["sharpe"], float)
    assert "insufficient_nav_history" not in enough["limitations"]

    (runtime / "ledger.sqlite").unlink()
    make_ledger(runtime / "ledger.sqlite", navs=navs[:20]).close()  # 19 returns
    short = project(runtime)
    assert short["summary"]["sharpe"] is None
    assert "insufficient_nav_history" in short["limitations"]


def test_sharpe_is_null_on_zero_variance(runtime: Path) -> None:
    navs = [(session_text(i), 100.0 * (1.01**i), at(i)) for i in range(25)]
    make_ledger(runtime / "ledger.sqlite", navs=navs).close()
    assert project(runtime)["summary"]["sharpe"] is None


def test_drawdown_is_percentage_points_from_running_peak(runtime: Path) -> None:
    values = [100.0, 120.0, 90.0, 110.0]
    navs = [(session_text(i), v, at(i)) for i, v in enumerate(values)]
    make_ledger(runtime / "ledger.sqlite", navs=navs).close()
    payload = project(runtime)
    assert payload["summary"]["max_drawdown"] == pytest.approx(25.0)
    assert payload["performance"]["history"][2]["drawdown_pct"] == pytest.approx(25.0)


def test_cumulative_fills_are_deduplicated_and_slippage_is_side_adjusted(runtime: Path) -> None:
    write_live_runtime(runtime)
    payload = project(runtime)
    cycle = next(c for c in payload["cycles"] if c["status"] == "completed")
    by_status = {intent["status"]: intent for intent in cycle["intents"]}
    buy = by_status["filled"]
    # Latest cumulative total is 20 shares for 4040, not a sum of 10+20+20.
    assert buy["filled_qty"] == 20
    assert buy["requested_qty"] == 20
    assert buy["slippage_bps"] == pytest.approx((4040 / 20 - 200.0) / 200.0 * 1e4)
    assert buy["slippage_bps"] > 0  # bought above reference: adverse
    sell = next(i for i in cycle["intents"] if i["side"] == "sell")
    assert sell["filled_qty"] == 10
    assert sell["slippage_bps"] == pytest.approx((110.0 - 109.5) / 110.0 * 1e4)
    assert sell["slippage_bps"] > 0  # sold below reference: adverse
    assert cycle["fill_rate_pct"] == pytest.approx(100.0)
    assert cycle["slippage_bps"] is not None


def test_partial_fill_rate_uses_approved_shares_as_denominator(runtime: Path) -> None:
    ledger = make_ledger(runtime / "ledger.sqlite", snapshots=[([], 1000.0, at(0), "run_p")])
    add_intent(
        ledger,
        run_id="run_p",
        intent_id="i1",
        symbol="MSFT",
        side="BUY",
        current=0,
        delta=40,
        price=100.0,
    )
    add_approval(
        ledger,
        run_id="run_p",
        intent_id="i1",
        symbol="MSFT",
        side="BUY",
        quantity=40,
        planned=40,
        price=100.0,
    )
    add_submission(ledger, run_id="run_p", intent_id="i1")
    add_broker(ledger, intent_id="i1", broker_order_id="bo_p", status="ACCEPTED")
    add_fill(
        ledger,
        intent_id="i1",
        broker_order_id="bo_p",
        quantity=10,
        notional=1000.0,
        observed=at(0.5),
    )
    ledger.commit()
    ledger.close()
    make_cycle(
        runtime / "artifacts" / "cycle.sqlite",
        runs=[("run_p", "2026-11-18")],
        summaries={"run_p": {"status": "completed"}},
    )
    payload = project(runtime)
    intent = payload["cycles"][0]["intents"][0]
    assert intent["status"] == "partial"
    assert intent["filled_qty"] == 10
    assert payload["cycles"][0]["fill_rate_pct"] == pytest.approx(25.0)
    assert payload["governance"]["fail_closed"] == "unknown"


@pytest.mark.parametrize("broker_status", [None, "ACCEPTED", "UNCERTAIN", "FILLED"])
def test_missing_fill_observations_are_not_zero_execution(
    runtime: Path, broker_status: str | None
) -> None:
    write_live_runtime(runtime)
    with sqlite3.connect(runtime / "ledger.sqlite") as db:
        db.execute("DELETE FROM fills WHERE intent_id = 'intent_buy'")
        db.execute("DELETE FROM broker_orders WHERE intent_id = 'intent_buy'")
        if broker_status is not None:
            add_broker(db, intent_id="intent_buy", broker_order_id="bo_1", status=broker_status)
    payload = project(runtime)
    cycle = next(c for c in payload["cycles"] if c["session"] == "2026-11-18")
    intent = next(i for i in cycle["intents"] if i["symbol"] == "MSFT")
    assert intent["filled_qty"] is None
    assert intent["slippage_bps"] is None
    assert cycle["fill_rate_pct"] is None


def test_complete_coherent_cycle_can_report_clear(runtime: Path) -> None:
    write_live_runtime(runtime)
    assert project(runtime)["governance"]["fail_closed"] == "clear"


def test_post_gate_targets_apply_approved_quantity_to_current_holding(runtime: Path) -> None:
    write_live_runtime(runtime)
    payload = project(runtime)
    targets = {t["symbol"]: t for t in payload["portfolio"]["target_allocations"]}
    assert targets["MSFT"]["target_qty"] == 70  # 50 held + 20 approved
    assert targets["AAPL"]["target_qty"] == 30  # 40 held - 10 approved
    assert targets["MSFT"]["basis"] == "post_gate"
    assert "targets_unavailable" not in payload["limitations"]
    assert "TSLA" not in targets  # blocked by the gate, never a target


def test_no_approvals_means_targets_unavailable(runtime: Path) -> None:
    write_live_runtime(runtime)
    ledger = runtime / "ledger.sqlite"
    db = sqlite3.connect(ledger)
    db.execute("DELETE FROM approvals")
    db.commit()
    db.close()
    payload = project(runtime)
    assert payload["portfolio"]["target_allocations"] == []
    assert "targets_unavailable" in payload["limitations"]


# -------------------------------------------------------- governance


def test_raw_and_effective_vetoes_and_degradation_come_from_durable_policy(runtime: Path) -> None:
    write_live_runtime(runtime)
    payload = project(runtime)
    governance = payload["governance"]
    assert governance["raw_veto_count"] == 2
    assert governance["effective_veto_count"] == 0
    assert governance["degradation"] == "entries_frozen"
    assert governance["gross_scale"] == 0.5
    assert governance["entries_frozen"] is True
    codes = {(v["symbol"], tuple(v["codes"])) for v in governance["vetoes"]}
    assert ("TSLA", ("earnings_event", "unknown")) in codes
    assert ("AAPL", ("liquidity",)) in codes
    seats = {seat["seat"]: seat for seat in governance["seats"]}
    assert seats["researcher"]["health"] == "timed-out"
    assert seats["researcher"]["credits"] == 3.5
    assert seats["pm"]["health"] == "valid_after_retry"
    assert seats["pm"]["attempts"] == 2
    assert seats["executor"]["observed_at"] is not None


def test_kill_switch_unknown_is_not_reported_as_clear(runtime: Path) -> None:
    write_live_runtime(runtime)
    (runtime / "kill.sqlite").unlink()
    payload = project(runtime)
    assert payload["governance"]["kill_switch_active"] is None
    assert payload["governance"]["fail_closed"] == "unknown"
    assert payload["sources"]["controls"]["state"] == "missing"
    assert "partial_sources" in payload["limitations"]


def test_inactive_kill_without_reconciliation_remains_unknown(runtime: Path) -> None:
    make_kill(runtime / "kill.sqlite", active=True, events=[at(0)])
    active = project(runtime)["governance"]
    assert active["kill_switch_active"] is True
    assert active["fail_closed"] == "blocked"
    (runtime / "kill.sqlite").unlink()
    make_kill(runtime / "kill.sqlite", active=False, events=[at(0)])
    clear = project(runtime)["governance"]
    assert clear["kill_switch_active"] is False
    assert clear["fail_closed"] == "unknown"


def test_reconciliation_break_is_visible(runtime: Path) -> None:
    make_cycle(
        runtime / "artifacts" / "cycle.sqlite",
        runs=[("run_b", "2026-11-18")],
        stages=[("run_b", "S8", "failed", at(0))],
        summaries={"run_b": {"status": "stopped", "reason": "recon_break"}},
    )
    governance = project(runtime)["governance"]
    assert governance["reconciliation"] == "break"
    assert governance["fail_closed"] == "blocked"


def test_run_mismatch_is_flagged_not_hidden(runtime: Path) -> None:
    write_live_runtime(runtime)
    make_cycle(runtime / "artifacts" / "cycle.sqlite", runs=[("run_other", "2026-11-19")])
    assert "run_mismatch" in project(runtime)["limitations"]


# ------------------------------------------------------------ hostile data


def test_free_text_and_secret_canaries_never_reach_output(runtime: Path, capsys) -> None:
    write_live_runtime(runtime)
    snapshot = publisher.build_snapshot(runtime, now=at(1))
    text = publisher.snapshot_bytes(snapshot).decode("utf-8")
    assert CANARY not in text
    for forbidden in ("run_new_2", "run_old_1", "acc_fixture", "http", "raw/", "session_", "bo_1"):
        assert forbidden not in text, forbidden
    for forbidden in ("rationale", "evidence", "agent_message", "message", "note", "reason"):
        assert f'"{forbidden}"' not in text
    assert publisher.main(["--root", str(runtime), "--dry-run"]) == 0
    assert CANARY not in capsys.readouterr().out


def test_invalid_integrity_exposes_invalid_source_not_healthy_metrics(runtime: Path) -> None:
    write_live_runtime(runtime)
    db = sqlite3.connect(runtime / "ledger.sqlite")
    db.execute("UPDATE broker_orders SET payload = replace(payload, 'ACCEPTED', 'FILLED')")
    db.commit()
    db.close()
    payload = project(runtime)
    assert payload["sources"]["ledger"]["state"] == "invalid"
    assert payload["portfolio"]["positions"] == []
    assert payload["summary"]["equity"] is None
    # The cycle still exists, but nothing from the refused ledger is presented as fact.
    assert payload["cycles"][0]["intents"] == []
    assert payload["cycles"][0]["fill_rate_pct"] is None
    assert "partial_sources" in payload["limitations"]


def test_corrupt_database_file_is_invalid_and_error_text_is_not_printed(
    runtime: Path, capsys
) -> None:
    (runtime / "ledger.sqlite").write_bytes(b"not a sqlite database " + CANARY.encode())
    assert publisher.main(["--root", str(runtime), "--dry-run"]) == 0
    out = capsys.readouterr()
    payload = json.loads(out.out)
    assert payload["sources"]["ledger"]["state"] == "invalid"
    assert CANARY not in out.out and CANARY not in out.err


def test_busy_source_maps_to_busy_state(runtime: Path, monkeypatch) -> None:
    write_live_runtime(runtime)
    monkeypatch.setattr(reader, "READ_TIMEOUT_SECONDS", 0.05)
    holder = sqlite3.connect(runtime / "ledger.sqlite", isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        payload = project(runtime)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert payload["sources"]["ledger"]["state"] == "busy"
    assert payload["portfolio"]["positions"] == []


def test_position_capacity_overflow_refuses_ledger(runtime: Path) -> None:
    positions = [
        BrokerPosition(symbol=f"S{i:04d}", quantity=1.0, market_price=1.0) for i in range(1001)
    ]
    make_ledger(runtime / "ledger.sqlite", snapshots=[(positions, 0.0, at(0), "run_big")]).close()
    payload = project(runtime)
    assert payload["sources"]["ledger"]["state"] == "invalid"
    assert payload["portfolio"]["positions"] == []


def test_positions_snapshot_positions_are_bounded_by_model_capacity(runtime: Path) -> None:
    positions = [
        BrokerPosition(symbol=f"S{i:03d}", quantity=2.0, market_price=3.0) for i in range(1000)
    ]
    make_ledger(runtime / "ledger.sqlite", snapshots=[(positions, 1.0, at(0), "run_ok")]).close()
    payload = project(runtime)
    assert payload["sources"]["ledger"]["state"] == "available"
    assert len(payload["portfolio"]["positions"]) == 1000


# ------------------------------------------------------- read isolation


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO nav_daily (session, nav, observed_at) VALUES ('x', 1, 'y')",
        "UPDATE nav_daily SET nav = 0",
        "DELETE FROM nav_daily",
        "CREATE TABLE evil (x INTEGER)",
        "DROP TABLE nav_daily",
        "ATTACH DATABASE ':memory:' AS other",
        "CREATE TEMP TABLE scratch (x INTEGER)",
        "PRAGMA query_only = OFF",
        "PRAGMA writable_schema = ON",
        "ANALYZE",
        "VACUUM",
    ],
)
def test_read_connection_refuses_writes_ddl_attach_temp_and_pragma(
    runtime: Path, statement: str
) -> None:
    write_live_runtime(runtime)
    path = runtime / "ledger.sqlite"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    connection = reader._open_readonly(path)
    try:
        with pytest.raises(sqlite3.Error):
            connection.execute(statement)
    finally:
        connection.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_reader_never_creates_missing_sources_or_sidecars(runtime: Path) -> None:
    before = file_digests(runtime)
    publisher.build_snapshot(runtime, now=at(1))
    assert file_digests(runtime) == before
    assert not (runtime / "ledger.sqlite").exists()
    assert not (runtime / "kill.sqlite").exists()


def test_source_databases_are_byte_identical_after_projection(runtime: Path) -> None:
    write_live_runtime(runtime)
    before = file_digests(runtime)
    project(runtime)
    assert file_digests(runtime) == before


def test_explicit_db_must_exist_and_is_never_created(tmp_path: Path, capsys) -> None:
    root = tmp_path / "runtime"
    root.mkdir()
    missing = tmp_path / "foundry.db"
    assert publisher.main(["--root", str(root), "--db", str(missing), "--dry-run"]) == 2
    assert not missing.exists()
    assert str(missing) not in capsys.readouterr().err


def test_explicit_db_overrides_only_the_ledger(runtime: Path, tmp_path: Path) -> None:
    write_live_runtime(runtime)
    alternate = tmp_path / "alternate.sqlite"
    make_ledger(alternate, navs=[(session_text(0), 50.0, at(0))]).close()
    payload = project(runtime, ledger_path=alternate)
    assert payload["summary"]["equity"] == 50.0
    assert payload["governance"]["kill_switch_active"] is False


# ----------------------------------------------------------- publication


def test_dry_run_prints_sanitized_json_and_creates_no_directories(
    runtime: Path, tmp_path: Path, capsys
) -> None:
    write_live_runtime(runtime)
    before = file_digests(runtime)
    target = runtime / "exports" / "nested" / "snapshot.json"
    assert publisher.main(["--root", str(runtime), "--export-path", str(target), "--dry-run"]) == 0
    assert not (runtime / "exports").exists()
    assert file_digests(runtime) == before
    TelemetrySnapshot.model_validate_json(capsys.readouterr().out)


def test_export_writes_immutable_mutable_and_manifest_consistently(
    runtime: Path, tmp_path: Path
) -> None:
    write_live_runtime(runtime)
    out = tmp_path / "published"
    assert (
        publisher.main(["--root", str(runtime), "--export-path", str(out / "snapshot.json")]) == 0
    )
    manifest = Manifest.model_validate_json((out / "manifest.json").read_text())
    immutable = out / manifest.snapshot
    data = immutable.read_bytes()
    assert hashlib.sha256(data).hexdigest() == manifest.sha256
    assert manifest.snapshot == f"snapshot.{manifest.sha256}.json"
    assert (out / "snapshot.json").read_bytes() == data
    TelemetrySnapshot.model_validate_json(data)
    assert not [p for p in out.iterdir() if p.name.endswith(".tmp")]


def test_interrupted_publish_keeps_previous_manifest_usable(
    runtime: Path, tmp_path: Path, monkeypatch
) -> None:
    write_live_runtime(runtime)
    out = tmp_path / "published"
    snapshot_file = out / "snapshot.json"
    assert publisher.main(["--root", str(runtime), "--export-path", str(snapshot_file)]) == 0
    old_manifest = (out / "manifest.json").read_bytes()
    old = Manifest.model_validate_json(old_manifest)

    ledger = sqlite3.connect(runtime / "ledger.sqlite")
    ledger.execute(
        "INSERT INTO nav_daily (session, nav, observed_at) VALUES (?, ?, ?)",
        (session_text(99), 1.0, at(200).isoformat()),
    )
    ledger.commit()
    ledger.close()

    real_write = publisher._atomic_write

    def fail_on_manifest(target: Path, data: bytes) -> None:
        if target.name == "manifest.json":
            raise OSError("simulated crash before manifest")
        real_write(target, data)

    monkeypatch.setattr(publisher, "_atomic_write", fail_on_manifest)
    with pytest.raises(OSError):
        publisher.publish(
            publisher.build_snapshot(runtime, now=at(201)),
            snapshot_file,
            root=runtime,
            paths=publisher.SourcePaths.for_root(runtime),
        )
    assert (out / "manifest.json").read_bytes() == old_manifest
    assert hashlib.sha256((out / old.snapshot).read_bytes()).hexdigest() == old.sha256
    assert not [p for p in out.iterdir() if p.name.endswith(".tmp")]


def test_export_refuses_symlink_to_source_database(runtime: Path, tmp_path: Path, capsys) -> None:
    write_live_runtime(runtime)
    out = tmp_path / "published"
    out.mkdir()
    (out / "snapshot.json").symlink_to(runtime / "ledger.sqlite")
    before = file_digests(runtime)
    assert (
        publisher.main(["--root", str(runtime), "--export-path", str(out / "snapshot.json")]) == 1
    )
    assert file_digests(runtime) == before
    assert "symbolic link" in capsys.readouterr().err


def test_export_refuses_hard_link_to_source_database(runtime: Path, tmp_path: Path) -> None:
    write_live_runtime(runtime)
    out = tmp_path / "published"
    out.mkdir()
    (out / "manifest.json").hardlink_to(runtime / "kill.sqlite")
    before = file_digests(runtime)
    assert (
        publisher.main(["--root", str(runtime), "--export-path", str(out / "snapshot.json")]) == 1
    )
    assert file_digests(runtime) == before


def test_export_refuses_destination_inside_artifact_store(runtime: Path) -> None:
    write_live_runtime(runtime)
    target = runtime / "artifacts" / "snapshot.json"
    assert publisher.main(["--root", str(runtime), "--export-path", str(target)]) == 1
    assert not (runtime / "artifacts" / "manifest.json").exists()


def test_explicit_db_colliding_with_export_output_is_refused(runtime: Path, tmp_path: Path) -> None:
    write_live_runtime(runtime)
    out = tmp_path / "published"
    out.mkdir()
    ledger_copy = out / "snapshot.json"
    make_ledger(ledger_copy, navs=[(session_text(0), 1.0, at(0))]).close()
    digest_before = hashlib.sha256(ledger_copy.read_bytes()).hexdigest()
    code = publisher.main(
        ["--root", str(runtime), "--db", str(ledger_copy), "--export-path", str(ledger_copy)]
    )
    assert code == 1
    assert hashlib.sha256(ledger_copy.read_bytes()).hexdigest() == digest_before


def test_export_name_must_be_snapshot_json(runtime: Path, tmp_path: Path) -> None:
    assert publisher.main(["--root", str(runtime), "--export-path", str(tmp_path / "x.json")]) == 1
    assert not (tmp_path / "x.json").exists()


def test_publication_time_does_not_refresh_source_timestamps(runtime: Path) -> None:
    write_live_runtime(runtime)
    early = publisher.build_snapshot(runtime, now=at(1))
    late = publisher.build_snapshot(runtime, now=at(9_000))
    assert late.published_at > early.published_at
    assert early.sources.ledger.observed_at == late.sources.ledger.observed_at
    assert early.cycles[0].observed_at == late.cycles[0].observed_at


def test_contract_validation_accepts_published_bytes_only_through_json_path(runtime: Path) -> None:
    write_live_runtime(runtime)
    data = publisher.snapshot_bytes(publisher.build_snapshot(runtime, now=at(1)))
    assert TelemetrySnapshot.model_validate_json(data).mode == "live"
    json.loads(data)  # strict JSON with no NaN/Infinity tokens
    assert b"NaN" not in data and b"Infinity" not in data


def change_latest_summary(runtime: Path, change) -> None:
    with sqlite3.connect(runtime / "artifacts" / "cycle.sqlite") as db:
        run_id, text = db.execute(
            "SELECT s.run_id, s.summary FROM cycle_summaries s JOIN cycle_runs r "
            "ON r.run_id = s.run_id ORDER BY r.session DESC LIMIT 1"
        ).fetchone()
        summary = json.loads(text)
        change(summary)
        db.execute(
            "UPDATE cycle_summaries SET summary = ? WHERE run_id = ?",
            (json.dumps(summary), run_id),
        )


@pytest.mark.parametrize("ruling,expected", [("accept", 1), ("override", 0)])
def test_effective_veto_count_uses_pm_rulings(runtime: Path, ruling: str, expected: int) -> None:
    write_live_runtime(runtime)

    def change(summary) -> None:
        summary["policy"]["research"]["vetoes"] = ["AAPL"]
        summary["effective_pm"]["veto_rulings"] = [{"symbol": "AAPL", "ruling": ruling}]

    change_latest_summary(runtime, change)
    assert project(runtime)["governance"]["effective_veto_count"] == expected


def test_pm_failure_does_not_preserve_research_vetoes(runtime: Path) -> None:
    write_live_runtime(runtime)

    def change(summary) -> None:
        summary["policy"]["research"]["vetoes"] = ["AAPL"]
        summary["effective_pm"]["veto_rulings"] = []
        summary["seat_health"]["pm"] = "defaulted"

    change_latest_summary(runtime, change)
    governance = project(runtime)["governance"]
    assert governance["raw_veto_count"] == 2
    assert governance["effective_veto_count"] == 0
    assert governance["degradation"] == "unknown"


def test_veto_log_truncation_is_explicit(runtime: Path) -> None:
    make_artifacts(
        runtime / "artifacts" / "index.sqlite",
        vetoes=[
            ("run_vetoes", "2026-11-18", "AAPL", ["other"], "private", at(index / 1000))
            for index in range(501)
        ],
    )
    payload = project(runtime)
    assert len(payload["governance"]["vetoes"]) == 500
    assert "vetoes_truncated" in payload["limitations"]


def test_oversized_summary_integer_is_not_an_uncaught_error(runtime: Path) -> None:
    write_live_runtime(runtime)
    change_latest_summary(
        runtime,
        lambda summary: summary["seat_details"]["pm"].update(credits=10**400),
    )
    assert publisher.main(["--root", str(runtime), "--dry-run"]) == 0


def test_late_auditor_policy_tightens_displayed_scale(runtime: Path) -> None:
    write_live_runtime(runtime)

    def change(summary) -> None:
        summary["effective_pm"]["gross_scale"] = 1.0
        summary["policy"]["s4"] = {"applied_scale": 1.0}
        summary["policy"]["late"] = {"effective_scale": 0.5}

    change_latest_summary(runtime, change)
    governance = project(runtime)["governance"]
    assert governance["gross_scale"] == 0.5
    assert governance["degradation"] == "reduce_only"


def test_stopped_cycle_never_reports_fail_closed_clear(runtime: Path) -> None:
    write_live_runtime(runtime)
    change_latest_summary(runtime, lambda summary: summary.update(status="stopped"))
    assert project(runtime)["governance"]["fail_closed"] == "blocked"


def test_summary_equity_uses_the_same_snapshot_as_cash_and_exposures(runtime: Path) -> None:
    write_live_runtime(runtime)
    data = project(runtime)
    positions = data["portfolio"]["positions"]
    equity = data["summary"]["cash"] + sum(p["qty"] * p["current_price"] for p in positions)
    assert data["summary"]["equity"] == equity
    assert data["portfolio"]["gross_exposure_pct"] == pytest.approx(
        sum(abs(p["qty"] * p["current_price"]) for p in positions) / equity * 100
    )


@pytest.mark.parametrize("active_writer", [False, True])
def test_wal_source_is_read_from_a_private_copy_without_sidecar_writes(
    runtime: Path, active_writer: bool
) -> None:
    # The ledger and progress stores run in WAL mode (11-24: the dashboard went blank
    # because WAL sources were refused). They are read from a verified private copy,
    # including rows that still live only in the -wal file, and the runtime directory
    # is never touched.
    path = runtime / "ledger.sqlite"
    connection = make_ledger(path, navs=[("2026-11-18", 100.0, BASE)])
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute("SELECT * FROM nav_daily").fetchall()
    if not active_writer:
        connection.close()
    before = {p.name: p.read_bytes() for p in runtime.iterdir() if p.is_file()}
    try:
        result = project(runtime)
        assert result["sources"]["ledger"]["state"] == "available"
        assert {p.name: p.read_bytes() for p in runtime.iterdir() if p.is_file()} == before
    finally:
        if active_writer:
            connection.close()


# ------------------------------------------------------------- trades


def test_trade_ledger_lists_each_order_once_newest_first(runtime: Path) -> None:
    write_live_runtime(runtime)
    trades = project(runtime)["trades"]
    assert [(t["symbol"], t["side"], t["qty"]) for t in trades] == [
        ("AAPL", "sell", 10),
        ("MSFT", "buy", 20),
    ]
    sell, buy = trades
    assert buy["avg_price"] == pytest.approx(202.0) and buy["notional"] == pytest.approx(4040.0)
    assert buy["slippage_bps"] == pytest.approx(100.0)
    assert sell["slippage_bps"] > 0
    assert {t["kind"] for t in trades} == {"strategy"}
    assert all(t["cycle_id"] == publisher.public_id("run_new_2") for t in trades)
    assert buy["session"] == at(1.2).astimezone(ZoneInfo("America/New_York")).date().isoformat()
    assert all(t["fee"] is None for t in trades)


def test_trade_ids_hide_broker_order_numbers(runtime: Path) -> None:
    write_live_runtime(runtime)
    text = json.dumps(project(runtime))
    for raw in ("bo_1", "bo_2", "intent_buy", "intent_sell", publisher.public_id("bo_1")):
        assert raw not in text


def test_fees_are_split_by_notional_across_covered_orders(runtime: Path) -> None:
    write_live_runtime(runtime)
    db = sqlite3.connect(runtime / "ledger.sqlite")
    add_event(
        db,
        kind="fees",
        intent_id=None,
        payload={
            "broker_order_ids": ["bo_1", "bo_2"],
            "intent_ids": ["intent_buy", "intent_sell"],
            "amount": 5.135,
            "source": "cash_delta",
        },
    )
    db.commit()
    db.close()
    trades = {t["symbol"]: t for t in project(runtime)["trades"]}
    assert trades["MSFT"]["fee"] == pytest.approx(5.135 * 4040 / 5135)
    assert trades["AAPL"]["fee"] == pytest.approx(5.135 * 1095 / 5135)


def test_verification_fills_are_labelled_not_hidden(runtime: Path) -> None:
    ledger = make_ledger(runtime / "ledger.sqlite", snapshots=[([], 1000.0, at(0), "run_v")])
    add_intent(
        ledger,
        run_id="spike1-20261119T150000",
        intent_id="intent_spike",
        symbol="AAPL",
        side="BUY",
        current=0,
        delta=2,
        price=348.0,
    )
    add_fill(
        ledger,
        intent_id="intent_spike",
        broker_order_id="3146970",
        quantity=2,
        notional=697.14,
        observed=at(0.5),
    )
    add_fill(
        ledger,
        intent_id="intent_ghost",
        broker_order_id="999",
        quantity=1,
        notional=10.0,
        observed=at(0.6),
    )  # no intent: cannot be attributed
    ledger.commit()
    ledger.close()
    payload = project(runtime)
    assert [(t["kind"], t["symbol"]) for t in payload["trades"]] == [("verification", "AAPL")]
    assert "trades_incomplete" in payload["limitations"]
    assert "3146970" not in json.dumps(payload)


def test_cycle_stop_reason_is_a_closed_code(runtime: Path) -> None:
    make_cycle(
        runtime / "artifacts" / "cycle.sqlite",
        runs=[("run_a", "2026-11-18"), ("run_b", "2026-11-19")],
        stages=[("run_a", "guard", "failed", at(0)), ("run_b", "guard", "failed", at(1))],
        summaries={
            "run_a": {"status": "stopped", "reason": "data_quality"},
            "run_b": {"status": "stopped", "reason": f"weird {CANARY}"},
        },
    )
    payload = project(runtime)
    reasons = {c["session"]: c["stop_reason"] for c in payload["cycles"]}
    assert reasons == {"2026-11-18": "data_quality", "2026-11-19": "other"}
    assert CANARY not in json.dumps(payload)


def test_cycle_stop_reason_maps_stage_failure_codes(runtime: Path) -> None:
    """``STAGE::CLASS`` codes publish as the failure class; unknown classes -> other."""

    make_cycle(
        runtime / "artifacts" / "cycle.sqlite",
        runs=[
            ("run_a", "2026-11-18"),
            ("run_b", "2026-11-19"),
            ("run_c", "2026-11-20"),
            ("run_d", "2026-11-21"),
            ("run_e", "2026-11-22"),
        ],
        stages=[
            ("run_a", "S7", "failed", at(0)),
            ("run_b", "S8", "failed", at(1)),
            ("run_c", "S8", "failed", at(2)),
            ("run_d", "S7", "failed", at(3)),
            ("run_e", "S8", "failed", at(4)),
        ],
        summaries={
            "run_a": {"status": "stopped", "reason": "S7::CONTRACT_VALIDATION"},
            "run_b": {"status": "stopped", "reason": "S8::GATE_BUILD"},
            "run_c": {"status": "stopped", "reason": "S8::BROKER_IO"},
            "run_d": {"status": "stopped", "reason": "S7::SEAT_OUTPUT"},
            "run_e": {"status": "stopped", "reason": f"S8::{CANARY}"},
        },
    )
    payload = project(runtime)
    reasons = {c["session"]: c["stop_reason"] for c in payload["cycles"]}
    assert reasons == {
        "2026-11-18": "contract_invalid",
        "2026-11-19": "gate_build",
        "2026-11-20": "broker_io",
        "2026-11-21": "seat_output",
        "2026-11-22": "other",
    }
    assert CANARY not in json.dumps(payload)


def test_wal_only_rows_are_visible_and_a_changing_source_is_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from foundry.telemetry import reader

    path = tmp_path / "store.sqlite"
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE t (x INTEGER)")
    writer.execute("INSERT INTO t VALUES (1), (2)")
    assert (tmp_path / "store.sqlite-wal").stat().st_size > 0
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with reader._read_transaction(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    # A source that keeps changing under the copy is reported busy, never half-read.
    ticks = iter(range(1000))
    monkeypatch.setattr(reader, "_fingerprint", lambda paths: (next(ticks), None))
    with pytest.raises(reader.SourceUnavailable) as caught, reader._read_transaction(path):
        pass
    assert str(caught.value) == "busy"
    writer.close()


def test_known_sector_is_looked_up_and_unknown_symbol_stays_none(
    runtime: Path, monkeypatch
) -> None:
    write_live_runtime(runtime)
    monkeypatch.setattr(publisher, "_gics_sectors", lambda: {"AAPL": "Information Technology"})
    payload = project(runtime)
    positions = {p["symbol"]: p for p in payload["portfolio"]["positions"]}
    assert positions["AAPL"]["sector"] == "Information Technology"
    assert positions["MSFT"]["sector"] is None
    assert "sector_unavailable" in payload["limitations"]


def test_sector_unavailable_is_absent_when_every_position_is_classified(
    runtime: Path, monkeypatch
) -> None:
    write_live_runtime(runtime)
    monkeypatch.setattr(
        publisher,
        "_gics_sectors",
        lambda: {"AAPL": "Information Technology", "MSFT": "Information Technology"},
    )
    payload = project(runtime)
    assert all(p["sector"] for p in payload["portfolio"]["positions"])
    assert "sector_unavailable" not in payload["limitations"]
