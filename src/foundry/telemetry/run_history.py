"""Seat run history derived from local artifact rows.

Pure functions over the reader dataclasses: no broker, cloud, or network access.
Unknown values stay ``None``; they are never reported as zero.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from foundry.telemetry.models import (
    CycleRunHistory,
    DailyCredits,
    Limitation,
    RunHistory,
    SeatName,
    SeatRun,
    SeatTotals,
)
from foundry.telemetry.reader import ArtifactData, ArtifactRow, RunRow

PIPELINE: tuple[SeatName, ...] = ("researcher", "pm", "risk_auditor", "executor")
Outcome = Literal["valid", "valid_after_retry", "defaulted", "unknown"]
_MAX_CYCLES = 30
_MAX_SESSIONS = 90


def _public_id(raw: str) -> str:
    """Opaque public identifier: ``pub_`` plus 24 hex characters of SHA-256(raw)."""

    return "pub_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True, slots=True)
class _SeatState:
    outcome: Outcome
    attempts: int | None
    credits: float | None
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class _Run:
    run_id: str
    session: str
    earliest: datetime
    seats: dict[str, _SeatState]


def _latest(rows: Sequence[ArtifactRow]) -> ArtifactRow:
    return max(rows, key=lambda row: row.created_at)


def _total(values: Sequence[float | None]) -> float | None:
    """Sum of values; None when there are none or any one is unknown."""

    if not values or None in values:
        return None
    return float(sum(value for value in values if value is not None))


_OUTCOMES: dict[str, Outcome] = {
    "valid": "valid",
    "valid_after_retry": "valid_after_retry",
    "defaulted": "defaulted",
}


def _outcome(value: str | None) -> Outcome:
    return _OUTCOMES.get(value, "unknown") if value is not None else "unknown"


def _summarize(run_id: str, rows: Sequence[ArtifactRow], session: str | None) -> _Run:
    by_seat: dict[str, list[ArtifactRow]] = {}
    for row in rows:
        by_seat.setdefault(row.producer, []).append(row)
    seats: dict[str, _SeatState] = {}
    for seat, mine in by_seat.items():
        latest = _latest(mine)
        seats[seat] = _SeatState(
            outcome=_outcome(latest.outcome),
            attempts=latest.attempts,
            credits=_total([row.cost_credits for row in mine]),
            observed_at=latest.created_at,
        )
    return _Run(
        run_id=run_id,
        session=session if session is not None else _latest(rows).cycle_date,
        earliest=min(row.created_at for row in rows),
        seats=seats,
    )


def _cycle(run: _Run) -> CycleRunHistory:
    seat_runs: list[SeatRun] = []
    for index, seat in enumerate(PIPELINE):
        state = run.seats.get(seat)
        if state is None:
            seat_runs.append(
                SeatRun(
                    seat=seat,
                    outcome=None,
                    attempts=None,
                    credits=None,
                    elapsed_s=None,
                    observed_at=None,
                )
            )
            continue
        elapsed: float | None = None
        previous = run.seats.get(PIPELINE[index - 1]) if index > 0 else None
        if previous is not None:
            gap = (state.observed_at - previous.observed_at).total_seconds()
            if gap >= 0:
                elapsed = gap
        seat_runs.append(
            SeatRun(
                seat=seat,
                outcome=state.outcome,
                attempts=state.attempts,
                credits=state.credits,
                elapsed_s=elapsed,
                observed_at=state.observed_at,
            )
        )
    return CycleRunHistory(
        cycle_id=_public_id(run.run_id),
        session=run.session,
        seats=seat_runs,
        credits=_total([state.credits for state in run.seats.values()]),
    )


def _daily(session: str, runs: Sequence[_Run]) -> DailyCredits:
    per_seat: dict[str, float | None] = {}
    for seat in PIPELINE:
        values = [run.seats[seat].credits for run in runs if seat in run.seats]
        per_seat[seat] = _total(values) if values else None
    present = [seat for seat in PIPELINE if any(seat in run.seats for run in runs)]
    return DailyCredits(
        session=session,
        cycles=len(runs),
        credits=_total([per_seat[seat] for seat in present]),
        researcher=per_seat["researcher"],
        pm=per_seat["pm"],
        risk_auditor=per_seat["risk_auditor"],
        executor=per_seat["executor"],
    )


def _seat_totals(seat: SeatName, rows: Sequence[ArtifactRow], runs: Sequence[_Run]) -> SeatTotals:
    states = [run.seats[seat] for run in runs if seat in run.seats]
    if not states:
        return SeatTotals(seat=seat, runs=0, credits=None, attempts=None, defaulted=0)
    attempts = [state.attempts for state in states]
    return SeatTotals(
        seat=seat,
        runs=len(states),
        credits=_total([row.cost_credits for row in rows if row.producer == seat]),
        attempts=None
        if None in attempts
        else sum(value for value in attempts if value is not None),
        defaulted=sum(1 for state in states if state.outcome == "defaulted"),
    )


def build_run_history(
    artifacts: ArtifactData | None, runs: Sequence[RunRow]
) -> tuple[RunHistory, list[Limitation]]:
    """Returns (model, limitation codes) built from local artifact and run rows."""

    if artifacts is None:
        empty = RunHistory(
            as_of=None,
            cycles=[],
            daily=[],
            seats=[
                SeatTotals(seat=seat, runs=0, credits=None, attempts=None, defaulted=0)
                for seat in PIPELINE
            ],
        )
        return empty, ["run_history_incomplete"]

    rows = [row for row in artifacts.artifacts if row.producer in PIPELINE]
    limitations: list[Limitation] = []
    if any(row.cost_credits is None for row in rows):
        limitations.append("run_history_incomplete")

    sessions = {run.run_id: run.session for run in runs}
    grouped: dict[str, list[ArtifactRow]] = {}
    for row in rows:
        grouped.setdefault(row.run_id, []).append(row)
    summaries = [_summarize(run_id, mine, sessions.get(run_id)) for run_id, mine in grouped.items()]

    newest_first = sorted(summaries, key=lambda run: (run.session, run.earliest), reverse=True)
    by_session: dict[str, list[_Run]] = {}
    for summary in summaries:
        by_session.setdefault(summary.session, []).append(summary)

    model = RunHistory(
        as_of=max((row.created_at for row in rows), default=None),
        cycles=[_cycle(run) for run in newest_first[:_MAX_CYCLES]],
        daily=[
            _daily(session, by_session[session]) for session in sorted(by_session)[-_MAX_SESSIONS:]
        ],
        seats=[_seat_totals(seat, rows, summaries) for seat in PIPELINE],
    )
    return model, limitations
