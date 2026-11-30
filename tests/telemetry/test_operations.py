from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from foundry.core.ids import canonical_json, content_hash
from foundry.telemetry import publisher
from foundry.telemetry.models import TelemetrySnapshot

NOW = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
CANARY = "PRIVATE-CANARY-acc1234567"


def project(root: Path) -> dict:
    snapshot = publisher.build_snapshot(root, now=NOW)
    data = publisher.snapshot_bytes(snapshot)
    TelemetrySnapshot.model_validate_json(data)
    return json.loads(data)


def write_jobs(root: Path, lines: list[object]) -> None:
    (root / "ops").mkdir(parents=True, exist_ok=True)
    (root / "ops" / "jobs.jsonl").write_text(
        "\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n"
    )


def at(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).isoformat()


def test_job_log_pairs_start_and_finish_and_maps_outcomes(tmp_path: Path) -> None:
    write_jobs(
        tmp_path,
        [
            {"job": "prepare", "event": "start", "run": "r1", "at": at(-3)},
            {"job": "prepare", "event": "finish", "run": "r1", "at": at(-2.9), "exit_code": 1},
            {"job": "cycle", "event": "start", "run": "r1", "at": at(-2.8)},
            {"job": "cycle", "event": "finish", "run": "r1", "at": at(-2), "exit_code": 3},
            {"job": "eod", "event": "start", "run": "r2", "at": at(-1)},
            {"job": "eod", "event": "finish", "run": "r2", "at": at(-1), "exit_code": 3},
            {"job": "backup", "event": "start", "run": "r3", "at": at(-0.5)},
            {"job": "cycle", "event": "start", "run": "r4", "at": at(-0.1)},
            "not json",
            {"job": "rm -rf", "event": "start", "run": "x", "at": at(-0.1)},
            {"job": "cycle", "event": "start", "run": "bad run id!", "at": at(-0.1)},
        ],
    )
    ops = project(tmp_path)["operations"]
    outcomes = [(j["job"], j["outcome"], j["exit_code"]) for j in ops["jobs"]]
    assert outcomes == [
        ("cycle", "running", None),
        ("backup", "running", None),
        ("eod", "skipped", 3),
        ("cycle", "stopped", 3),
        ("prepare", "failed", 1),
    ]


def test_preflight_and_rehearsal_jobs_are_projected(tmp_path: Path) -> None:
    write_jobs(
        tmp_path,
        [
            {"job": "preflight", "event": "start", "run": "p1", "at": at(-2)},
            {"job": "preflight", "event": "finish", "run": "p1", "at": at(-1.9), "exit_code": 0},
            {"job": "rehearsal", "event": "start", "run": "h1", "at": at(-1)},
            {"job": "rehearsal", "event": "finish", "run": "h1", "at": at(-0.9), "exit_code": 1},
        ],
    )
    jobs = project(tmp_path)["operations"]["jobs"]
    assert [(j["job"], j["outcome"], j["exit_code"]) for j in jobs] == [
        ("rehearsal", "failed", 1),
        ("preflight", "ok", 0),
    ]


def test_cycle_exit_four_is_stopped_when_a_seat_is_degraded(tmp_path: Path) -> None:
    write_jobs(
        tmp_path,
        [
            {"job": "cycle", "event": "start", "run": "c4", "at": at(-1)},
            {"job": "cycle", "event": "finish", "run": "c4", "at": at(-0.9), "exit_code": 4},
        ],
    )
    jobs = project(tmp_path)["operations"]["jobs"]
    assert [(j["job"], j["outcome"], j["exit_code"]) for j in jobs] == [("cycle", "stopped", 4)]


def test_old_unfinished_job_is_unknown_not_running(tmp_path: Path) -> None:
    write_jobs(tmp_path, [{"job": "cycle", "event": "start", "run": "r", "at": at(-30)}])
    assert project(tmp_path)["operations"]["jobs"][0]["outcome"] == "unknown"


def _prepared(root: Path, rows: list[tuple[str, dict | None]]) -> None:
    db = sqlite3.connect(root / "market-data.sqlite")
    db.execute(
        "CREATE TABLE prepared (session TEXT PRIMARY KEY, attempt TEXT, payload TEXT, sha256 TEXT)"
    )
    for session, payload in rows:
        db.execute(
            "INSERT INTO prepared VALUES (?,?,?,?)",
            (
                session,
                "a",
                canonical_json(payload) if payload is not None else None,
                content_hash(payload) if payload is not None else None,
            ),
        )
    db.commit()
    db.close()


def test_data_preparation_results_use_codes_not_error_text(tmp_path: Path) -> None:
    good = {
        "report": {"exclusions": {"US.A": None, "US.B": "no_bars"}, "total_members": 2},
        "eligible": ["US.A"],
        "prepared_at": at(-2),
        "error": None,
    }
    bad = {**good, "error": f"stale bars: US.PSKY {CANARY}"}
    _prepared(tmp_path, [("2026-11-20", good), ("2026-11-19", bad), ("2026-11-18", None)])
    payload = project(tmp_path)
    preps = payload["operations"]["data_preparations"]
    assert [(p["session"], p["quality_ok"], p["issue"]) for p in preps] == [
        ("2026-11-20", True, None),
        ("2026-11-19", False, "stale_data"),
        ("2026-11-18", False, "incomplete"),
    ]
    assert preps[0]["eligible_count"] == 1 and preps[0]["excluded_count"] == 1
    assert CANARY not in json.dumps(payload) and "PSKY" not in json.dumps(payload)


def test_tampered_preparation_row_is_dropped(tmp_path: Path) -> None:
    _prepared(tmp_path, [("2026-11-20", {"error": None, "prepared_at": at(-1)})])
    db = sqlite3.connect(tmp_path / "market-data.sqlite")
    db.execute("UPDATE prepared SET sha256 = 'x'")
    db.commit()
    db.close()
    write_jobs(tmp_path, [{"job": "backup", "event": "start", "run": "r", "at": at(-1)}])
    assert project(tmp_path)["operations"]["data_preparations"] == []


def test_strategy_transitions_map_reasons_to_causes(tmp_path: Path) -> None:
    state = {
        "status": "WATCH",
        "transitions": [
            {
                "from_status": "PAPER_TRADING",
                "to_status": "ACTIVE",
                "reason": f"owner approved {CANARY}",
                "actor": CANARY,
                "occurred_at": at(-48),
            },
            {
                "from_status": "ACTIVE",
                "to_status": "WATCH",
                "reason": "drawdown 7.20%",
                "actor": "monitor",
                "occurred_at": at(-1),
            },
            {"from_status": "ACTIVE", "to_status": "HACKED", "occurred_at": at(-1)},
        ],
    }
    (tmp_path / "strategy_state.json").write_text(json.dumps(state))
    payload = project(tmp_path)
    ops = payload["operations"]
    assert ops["strategy_status"] == "WATCH"
    assert [(t["to_status"], t["cause"]) for t in ops["transitions"]] == [
        ("WATCH", "drawdown"),
        ("ACTIVE", "owner_approval"),
    ]
    assert CANARY not in json.dumps(payload)


def test_end_of_day_reports_are_summarised(tmp_path: Path) -> None:
    (tmp_path / "reports").mkdir()
    report = {
        "session": "2026-11-20",
        "generated_at": at(1),
        "nav": 100500.0,
        "daily_return": 0.005,
        "drawdown": 0.01,
        "strategy_status": "ACTIVE",
        "positions": [{"symbol": "AAPL", "qty": 2, "mark": 1.0}],
        "fills": [{"broker_order_id": "3146970"}, {"broker_order_id": "3146971"}],
        "fees": [{"broker_order_ids": ["3146970"], "amount": 0.99}],
        "reconciliation": {"clean": True, "detail": CANARY},
    }
    (tmp_path / "reports" / "2026-11-20.json").write_text(json.dumps(report))
    (tmp_path / "reports" / "notes.json").write_text("{}")
    payload = project(tmp_path)
    (eod,) = payload["operations"]["end_of_day"]
    assert eod["daily_return_pct"] == 0.5 and eod["drawdown_pct"] == 1.0
    assert eod["fills"] == 2 and eod["fees"] == 0.99 and eod["reconciliation"] == "clean"
    text = json.dumps(payload)
    assert "3146970" not in text and CANARY not in text


def test_missing_operations_feed_does_not_change_mode(tmp_path: Path) -> None:
    payload = project(tmp_path)
    assert payload["sources"]["operations"]["state"] == "empty"
    assert payload["operations"]["jobs"] == []
