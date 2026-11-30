"""Run-window guard for scheduled jobs (CLOUD_AGENTS.md section 7, infra/azure).

Timers fire on weekdays. This module decides whether a job may actually run *now*:

- only on an NYSE session date inside the competition window (17-27 Nov 2026,
  Thanksgiving excluded, 27 Nov is a 1:00pm ET early close);
- only inside the job's slot. A job that starts late (host was down, timer
  delayed) refuses to run instead of catching up, because a late pre-market
  cycle would trade on stale research and a late end-of-day run would mark the
  NAV from stale post-close state.

Market days are data, not code: ``MARKET_CALENDAR`` maps each competition date
to a ``SessionDay`` (a regular session, an early close with an EOD anchor, or an
explicit market holiday). A date with no entry is not a competition session at
all. The market phase of any instant — pre-market, open, execution window,
regular session, EOD due, after close — is a pure function of the timestamp and
this table (``market_phase``), never of wall-clock sleeps.

The competition calendar is hard-coded on purpose: it is eight sessions,
published in BUILD.md section 1, and must not depend on a network lookup at
07:30 ET.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

#: The NYSE regular-session boundaries on a normal competition day.
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)

#: The cycle job's slot on any session day (07:15-08:00 ET).
_CYCLE_SLOT = (time(7, 15), time(8, 0))

#: On a full session the EOD slot opens 15 minutes after the close and stays
#: open for three hours.
_EOD_START_OFFSET = timedelta(minutes=15)
_EOD_END_OFFSET = timedelta(minutes=180)

#: On an early close the EOD slot is the 15 minutes *before* the EOD anchor: the
#: NAV and the final scoring snapshot must come from pre-close marks, so the job
#: may only run while the anchor is still ahead. Anything after it would act on
#: stale, post-close state.
_EOD_ANCHOR_LEAD = timedelta(minutes=15)

#: The S7 execution window opens this many minutes after the bell and ends at
#: the earlier of the session close and the Executor seat deadline. These mirror
#: ``CycleConfig.open_delay_minutes`` (ops/interfaces.py) and the deployed
#: Executor ``deadline_s`` (agents/executor/agent.json); ``market_phase`` and
#: ``execution_window`` take them as parameters so a changed configuration still
#: computes its real boundary.
OPEN_DELAY_MINUTES = 5
EXECUTION_DEADLINE_S = 1800.0


class SessionKind(StrEnum):
    OPEN = "open"  # full 09:30-16:00 ET session
    EARLY_CLOSE = "early_close"  # shortened session with an explicit EOD anchor
    CLOSED = "closed"  # market holiday inside the competition window


@dataclass(frozen=True, slots=True)
class SessionDay:
    """One declarative calendar entry: how the market trades on a date, if at all.

    ``open``/``close`` are the regular-session boundaries (ET). ``eod_anchor``
    is the time the session's EOD NAV/scoring snapshot anchors to; ``None`` on a
    full session means the regular close anchors it. ``CLOSED`` days carry no
    session times at all.
    """

    kind: SessionKind
    open: time | None = None
    close: time | None = None
    eod_anchor: time | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SessionKind):
            raise TypeError("kind must be a SessionKind")
        if self.kind is SessionKind.CLOSED:
            if self.open is not None or self.close is not None or self.eod_anchor is not None:
                raise ValueError("a market holiday carries no session times")
            return
        if not isinstance(self.open, time) or not isinstance(self.close, time):
            raise ValueError("a session day needs open and close times")
        if self.open >= self.close:
            raise ValueError("the session open must precede the close")
        if self.kind is SessionKind.EARLY_CLOSE and (
            self.eod_anchor is None or not self.open <= self.eod_anchor < self.close
        ):
            raise ValueError("an early close needs an EOD anchor inside the session")
        if self.kind is SessionKind.OPEN and self.eod_anchor is not None:
            raise ValueError("a full session anchors its EOD snapshot at the close")

    @classmethod
    def regular(cls) -> SessionDay:
        return cls(SessionKind.OPEN, REGULAR_OPEN, REGULAR_CLOSE)

    @classmethod
    def early_close(cls, *, close: time, eod_anchor: time) -> SessionDay:
        return cls(SessionKind.EARLY_CLOSE, REGULAR_OPEN, close, eod_anchor)

    @classmethod
    def holiday(cls) -> SessionDay:
        return cls(SessionKind.CLOSED)


#: BUILD.md section 1 — the competition window as a declarative table. Days off
#: the table are not competition sessions (weekends, dates outside 17-27 Nov);
#: Thanksgiving is an explicit CLOSED record so a holiday is a deliberate state,
#: never an absent one.
MARKET_CALENDAR: dict[date, SessionDay] = {
    day: SessionDay.regular()
    for day in (
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
        date(2026, 11, 20),
        date(2026, 11, 23),
        date(2026, 11, 24),
        date(2026, 11, 25),
    )
} | {
    date(2026, 11, 26): SessionDay.holiday(),
    date(2026, 11, 27): SessionDay.early_close(close=time(13, 0), eod_anchor=time(12, 45)),
}

#: Competition session dates mapped to their regular close (ET), derived from
#: ``MARKET_CALENDAR`` so consumers that only need the close keep working.
COMPETITION_SESSIONS: dict[date, time] = {
    day: session.close
    for day, session in MARKET_CALENDAR.items()
    if session.kind is not SessionKind.CLOSED
}


class Job(StrEnum):
    CYCLE = "cycle"  # pre-market research, plan, audit; execution after the open
    EOD = "eod"  # reconciliation after the close


class Skip(StrEnum):
    """Typed no-run outcomes; every refused ``Decision`` carries one."""

    MARKET_HOLIDAY_SKIP = "market_holiday_skip"
    NOT_A_SESSION = "not_a_session"
    TOO_EARLY = "too_early"
    TOO_LATE = "too_late"


class MarketPhase(StrEnum):
    """Where an instant sits relative to the day's schedule, purely computed."""

    OFF_SESSION = "off_session"  # date absent from the calendar
    MARKET_HOLIDAY = "market_holiday"  # explicit CLOSED entry, all day
    PRE_MARKET = "pre_market"  # session day, before the 09:30 open
    OPENING = "opening"  # bell rung, execution window not yet open
    EXECUTION_WINDOW = "execution_window"  # S7 may place orders
    REGULAR_SESSION = "regular_session"  # after the window until the close
    EOD_DUE = "eod_due"  # the end-of-day job's slot
    AFTER_CLOSE = "after_close"  # session over and no job window open


@dataclass(frozen=True, slots=True)
class Decision:
    run: bool
    reason: str
    session: date | None = None
    skip: Skip | None = None


def _aware(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(ET)


def session_day(session: date) -> SessionDay | None:
    """The calendar entry for a date, or None when it is not a competition day."""

    return MARKET_CALENDAR.get(session)


def _open_dt(day: SessionDay, session: date) -> datetime:
    return datetime.combine(session, day.open, ET)


def _close_dt(day: SessionDay, session: date) -> datetime:
    return datetime.combine(session, day.close, ET)


def eod_anchor(session: date) -> datetime:
    """The ET instant the session's EOD NAV/scoring snapshot anchors to.

    The regular close on a full session; the explicit pre-close anchor on an
    early close. Nothing scheduled after it may act on that day's market state.
    """

    day = MARKET_CALENDAR[session]
    if day.kind is SessionKind.CLOSED:
        raise ValueError(f"{session} is a market holiday")
    return datetime.combine(session, day.eod_anchor or day.close, ET)


def execution_window(
    session: date,
    *,
    open_delay_minutes: int = OPEN_DELAY_MINUTES,
    execution_seconds: float = EXECUTION_DEADLINE_S,
) -> tuple[datetime, datetime]:
    """The S7 placement window: open + delay -> min(close, open + delay + deadline)."""

    day = MARKET_CALENDAR[session]
    if day.kind is SessionKind.CLOSED:
        raise ValueError(f"{session} is a market holiday")
    start = _open_dt(day, session) + timedelta(minutes=open_delay_minutes)
    end = min(_close_dt(day, session), start + timedelta(seconds=execution_seconds))
    return start, end


def slot(job: Job, session: date) -> tuple[datetime, datetime]:
    """The ET window in which ``job`` may start on ``session``."""

    day = MARKET_CALENDAR[session]
    if day.kind is SessionKind.CLOSED:
        raise ValueError(f"{session} is a market holiday: no {job} slot")
    if job is Job.CYCLE:
        start, end = _CYCLE_SLOT
    elif day.kind is SessionKind.EARLY_CLOSE:
        anchor = eod_anchor(session)
        return anchor - _EOD_ANCHOR_LEAD, anchor
    else:
        close = _close_dt(day, session)
        start = (close + _EOD_START_OFFSET).time()
        end = (close + _EOD_END_OFFSET).time()
    return datetime.combine(session, start, ET), datetime.combine(session, end, ET)


def market_phase(
    now: datetime,
    *,
    open_delay_minutes: int = OPEN_DELAY_MINUTES,
    execution_seconds: float = EXECUTION_DEADLINE_S,
) -> MarketPhase:
    """The day's phase at ``now``: a pure function of the timestamp and the calendar."""

    local = _aware(now)
    session = local.date()
    day = session_day(session)
    if day is None:
        return MarketPhase.OFF_SESSION
    if day.kind is SessionKind.CLOSED:
        return MarketPhase.MARKET_HOLIDAY
    if local < _open_dt(day, session):
        return MarketPhase.PRE_MARKET
    eod_start, eod_end = slot(Job.EOD, session)
    if eod_start <= local <= eod_end:
        return MarketPhase.EOD_DUE
    if local >= _close_dt(day, session):
        return MarketPhase.AFTER_CLOSE
    exec_start, exec_end = execution_window(
        session,
        open_delay_minutes=open_delay_minutes,
        execution_seconds=execution_seconds,
    )
    if local < exec_start:
        return MarketPhase.OPENING
    if local < exec_end:
        return MarketPhase.EXECUTION_WINDOW
    return MarketPhase.REGULAR_SESSION


def should_run(job: Job, now: datetime) -> Decision:
    local = _aware(now)
    session = local.date()
    day = session_day(session)
    if day is None:
        return Decision(
            False, f"{session} is not a competition session", skip=Skip.NOT_A_SESSION
        )
    if day.kind is SessionKind.CLOSED:
        return Decision(
            False,
            f"{session} is a market holiday",
            session=session,
            skip=Skip.MARKET_HOLIDAY_SKIP,
        )
    start, end = slot(job, session)
    if local < start:
        return Decision(
            False, f"too early: {job} slot opens {start:%H:%M} ET", session, Skip.TOO_EARLY
        )
    if local > end:
        return Decision(
            False, f"too late: {job} slot closed {end:%H:%M} ET", session, Skip.TOO_LATE
        )
    return Decision(True, f"{job} slot {start:%H:%M}-{end:%H:%M} ET", session)


def main(argv: list[str] | None = None) -> int:
    """``python -m foundry.ops.schedule cycle`` exits 0 to run, 3 to skip."""

    import sys

    args = sys.argv[1:] if argv is None else argv
    job = Job(args[0])
    decision = should_run(job, datetime.now(ET))
    print(f"[guard] {decision.reason}")
    return 0 if decision.run else 3


if __name__ == "__main__":
    raise SystemExit(main())
