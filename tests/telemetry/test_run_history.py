from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta

from foundry.telemetry.models import RunHistory
from foundry.telemetry.reader import ArtifactData, ArtifactRow, RunRow
from foundry.telemetry.run_history import _public_id, build_run_history

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
SEATS = ["researcher", "pm", "risk_auditor", "executor"]
PUBLIC_ID = re.compile(r"^pub_[a-f0-9]{24}$")


def art(
    run_id: str,
    producer: str,
    at: float,
    *,
    outcome: str | None = "valid",
    attempts: int | None = 1,
    credits: float | None = 1.0,
    cycle_date: str = "2026-11-20",
) -> ArtifactRow:
    return ArtifactRow(
        run_id=run_id,
        cycle_date=cycle_date,
        producer=producer,
        outcome=outcome,
        attempts=attempts,
        cost_credits=credits,
        created_at=T0 + timedelta(seconds=at),
    )


def run(run_id: str, session: str = "2026-11-20", at: float = 0) -> RunRow:
    return RunRow(
        run_id=run_id,
        session=session,
        created_at=T0 + timedelta(seconds=at),
        summary=None,
        stages=(),
    )


def data(*rows: ArtifactRow) -> ArtifactData:
    return ArtifactData(observed_at=None, artifacts=tuple(rows), vetoes=(), veto_overflow=False)


def seat_of(history: RunHistory, cycle_index: int, seat: str):
    return next(s for s in history.cycles[cycle_index].seats if s.seat == seat)


def totals_of(history: RunHistory, seat: str):
    return next(s for s in history.seats if s.seat == seat)


def test_latest_artifact_sets_outcome_and_attempts_and_credits_sum() -> None:
    rows = [
        art("r1", "researcher", 0, outcome="defaulted", attempts=3, credits=2.0),
        art("r1", "researcher", 60, outcome="valid", attempts=1, credits=1.5),
        art("r1", "pm", 120, outcome="timed-out", attempts=2, credits=0.5),
    ]
    history, limits = build_run_history(data(*rows), [run("r1")])

    researcher = seat_of(history, 0, "researcher")
    assert researcher.outcome == "valid"
    assert researcher.attempts == 1
    assert researcher.credits == 3.5
    assert researcher.observed_at == T0 + timedelta(seconds=60)
    assert researcher.elapsed_s is None

    pm = seat_of(history, 0, "pm")
    assert pm.outcome == "unknown"  # "timed-out" is not a closed outcome for this view
    assert pm.attempts == 2
    assert pm.credits == 0.5
    assert limits == []


def test_absent_seat_has_only_seat_name_set() -> None:
    history, _ = build_run_history(data(art("r1", "pm", 10)), [run("r1")])
    researcher = seat_of(history, 0, "researcher")
    assert (researcher.outcome, researcher.attempts, researcher.credits) == (None, None, None)
    assert researcher.elapsed_s is None
    assert researcher.observed_at is None


def test_elapsed_is_gap_from_previous_pipeline_seat() -> None:
    rows = [
        art("r1", "researcher", 0),
        art("r1", "pm", 100),
        art("r1", "risk_auditor", 100),
        art("r1", "executor", 400),
    ]
    history, _ = build_run_history(data(*rows), [run("r1")])
    assert seat_of(history, 0, "researcher").elapsed_s is None
    assert seat_of(history, 0, "pm").elapsed_s == 100.0
    assert seat_of(history, 0, "risk_auditor").elapsed_s == 0.0
    assert seat_of(history, 0, "executor").elapsed_s == 300.0


def test_elapsed_none_when_previous_seat_missing_or_gap_negative() -> None:
    # Previous seat (researcher) missing: pm has no elapsed; risk_auditor still measures from pm.
    rows = [art("r1", "pm", 50), art("r1", "risk_auditor", 80)]
    history, _ = build_run_history(data(*rows), [run("r1")])
    assert seat_of(history, 0, "pm").elapsed_s is None
    assert seat_of(history, 0, "risk_auditor").elapsed_s == 30.0

    # Previous seat later than this one: negative gap yields None.
    rows = [art("r2", "researcher", 100), art("r2", "pm", 50)]
    history, _ = build_run_history(data(*rows), [run("r2")])
    assert seat_of(history, 0, "pm").elapsed_s is None


def test_none_credits_propagate_and_set_limitation() -> None:
    rows = [
        art("r1", "researcher", 0, credits=1.0),
        art("r1", "pm", 10, credits=None),
        art("r2", "researcher", 100, credits=2.0),
        art("r2", "pm", 110, credits=3.0),
        art("r2", "executor", 120, credits=4.0),
    ]
    history, limits = build_run_history(data(*rows), [run("r1"), run("r2")])
    assert limits == ["run_history_incomplete"]

    newest, older = history.cycles[0], history.cycles[1]
    assert newest.credits == 9.0  # r2: all three present seats known
    assert older.credits is None  # r1: pm credits unknown
    assert seat_of(history, 1, "pm").credits is None
    assert seat_of(history, 1, "researcher").credits == 1.0

    assert totals_of(history, "pm").credits is None
    assert totals_of(history, "researcher").credits == 3.0
    assert totals_of(history, "risk_auditor").runs == 0
    assert totals_of(history, "risk_auditor").credits is None
    day = history.daily[0]
    assert day.pm is None and day.credits is None


def test_daily_and_seat_totals_exact_numbers() -> None:
    rows = [
        # session 2026-11-19, run a1
        art("a1", "researcher", 0, attempts=2, credits=1.0, cycle_date="2026-11-19"),
        art("a1", "pm", 10, attempts=1, credits=2.0, cycle_date="2026-11-19"),
        # session 2026-11-19, run a2
        art(
            "a2",
            "researcher",
            0,
            outcome="defaulted",
            attempts=1,
            credits=0.5,
            cycle_date="2026-11-19",
        ),
        art("a2", "pm", 10, attempts=1, credits=1.0, cycle_date="2026-11-19"),
        art("a2", "risk_auditor", 20, attempts=1, credits=4.0, cycle_date="2026-11-19"),
        art("a2", "executor", 30, attempts=1, credits=0.25, cycle_date="2026-11-19"),
        # session 2026-11-20, run b1
        art("b1", "executor", 0, attempts=1, credits=3.0),
    ]
    runs = [
        run("a1", session="2026-11-19"),
        run("a2", session="2026-11-19"),
        run("b1", session="2026-11-20"),
    ]
    history, limits = build_run_history(data(*rows), runs)
    assert limits == []

    assert [d.session for d in history.daily] == ["2026-11-19", "2026-11-20"]
    first, second = history.daily
    assert (first.cycles, first.researcher, first.pm, first.risk_auditor, first.executor) == (
        2,
        1.5,
        3.0,
        4.0,
        0.25,
    )
    assert first.credits == 8.75
    assert (second.cycles, second.researcher, second.pm, second.risk_auditor) == (
        1,
        None,
        None,
        None,
    )
    assert second.executor == 3.0
    assert second.credits == 3.0

    researcher = totals_of(history, "researcher")
    assert (researcher.runs, researcher.credits, researcher.attempts, researcher.defaulted) == (
        2,
        1.5,
        3,  # latest per run: a1 attempts 2 + a2 attempts 1
        1,
    )
    pm = totals_of(history, "pm")
    assert (pm.runs, pm.credits, pm.attempts, pm.defaulted) == (2, 3.0, 2, 0)
    risk = totals_of(history, "risk_auditor")
    assert (risk.runs, risk.credits, risk.attempts) == (1, 4.0, 1)
    executor = totals_of(history, "executor")
    assert (executor.runs, executor.credits, executor.attempts) == (2, 3.25, 2)
    assert [s.seat for s in history.seats] == SEATS


def test_cycle_cap_and_newest_first_ordering() -> None:
    # 35 runs over 7 sessions; run i has session day (i // 5) and a later time with larger i.
    rows: list[ArtifactRow] = []
    runs: list[RunRow] = []
    for i in range(35):
        session = f"2026-11-{1 + i // 5:02d}"
        rows.append(art(f"run-{i}", "researcher", i * 60, cycle_date=session))
        runs.append(run(f"run-{i}", session=session))
    history, _ = build_run_history(data(*rows), runs)

    assert len(history.cycles) == 30
    expected = [f"run-{i}" for i in range(34, 4, -1)]
    assert [c.cycle_id for c in history.cycles] == [_public_id(r) for r in expected]
    assert history.cycles[0].session == "2026-11-07"
    assert history.cycles[-1].session == "2026-11-02"


def test_daily_capped_at_newest_90_sessions_oldest_first() -> None:
    start = date(2026, 1, 1)
    rows = []
    runs = []
    for i in range(95):
        session = (start + timedelta(days=i)).isoformat()
        rows.append(art(f"d-{i}", "pm", i, cycle_date=session))
        runs.append(run(f"d-{i}", session=session))
    history, _ = build_run_history(data(*rows), runs)
    assert len(history.daily) == 90
    assert history.daily[0].session == (start + timedelta(days=5)).isoformat()
    assert history.daily[-1].session == (start + timedelta(days=94)).isoformat()


def test_artifacts_none_gives_empty_model_and_limitation() -> None:
    history, limits = build_run_history(None, [run("r1")])
    assert limits == ["run_history_incomplete"]
    assert history.as_of is None
    assert history.cycles == []
    assert history.daily == []
    assert [s.seat for s in history.seats] == SEATS
    for seat in history.seats:
        assert (seat.runs, seat.credits, seat.attempts, seat.defaulted) == (0, None, None, 0)


def test_public_cycle_id_format_and_raw_run_id_absent() -> None:
    raw = "RAW-RUN-SECRET-7319"
    history, _ = build_run_history(data(art(raw, "researcher", 0), art(raw, "pm", 30)), [run(raw)])
    cycle_id = history.cycles[0].cycle_id
    assert PUBLIC_ID.match(cycle_id)
    payload = history.model_dump_json()
    assert raw not in payload
    assert RunHistory.model_validate_json(payload) == history


def test_non_pipeline_producers_are_ignored() -> None:
    rows = [
        art("r1", "researcher", 0, credits=1.0),
        art("r1", "backtester", 5, credits=None, attempts=9),
    ]
    history, limits = build_run_history(data(*rows), [run("r1")])
    assert limits == []
    assert len(history.cycles[0].seats) == 4
    assert seat_of(history, 0, "researcher").credits == 1.0
    assert history.as_of == T0


def test_session_falls_back_to_latest_cycle_date_when_run_unknown() -> None:
    rows = [
        art("orphan", "researcher", 0, cycle_date="2026-11-18"),
        art("orphan", "pm", 10, cycle_date="2026-11-19"),
    ]
    history, _ = build_run_history(data(*rows), [])
    assert history.cycles[0].session == "2026-11-19"
    assert history.as_of == T0 + timedelta(seconds=10)
