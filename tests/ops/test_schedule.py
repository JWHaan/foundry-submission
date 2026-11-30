"""Run-window guard tests."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from foundry.ops.schedule import (
    COMPETITION_SESSIONS,
    ET,
    MARKET_CALENDAR,
    Job,
    MarketPhase,
    SessionDay,
    SessionKind,
    Skip,
    eod_anchor,
    execution_window,
    market_phase,
    session_day,
    should_run,
    slot,
)


def _et(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=ET)


def test_cycle_runs_inside_premarket_slot() -> None:
    assert should_run(Job.CYCLE, _et(18, 7, 30)).run


@pytest.mark.parametrize(
    ("when", "why"),
    [
        (_et(18, 7, 0), "too early"),
        (_et(18, 8, 5), "too late"),  # host woke late: never catch up
        (_et(26, 7, 30), "market holiday"),  # Thanksgiving
        (_et(21, 7, 30), "not a competition session"),  # Saturday
        (_et(30, 7, 30), "not a competition session"),  # after the window
    ],
)
def test_cycle_refuses_outside_slot(when: datetime, why: str) -> None:
    decision = should_run(Job.CYCLE, when)
    assert not decision.run and why in decision.reason


def test_eod_follows_the_early_close_on_27_nov() -> None:
    assert should_run(Job.EOD, _et(27, 12, 35)).run
    assert should_run(Job.EOD, _et(27, 12, 45)).run  # anchor instant is still inside
    assert not should_run(Job.EOD, _et(27, 13, 0)).run
    assert not should_run(Job.EOD, _et(27, 13, 30)).run
    assert not should_run(Job.EOD, _et(27, 16, 30)).run
    assert should_run(Job.EOD, _et(25, 16, 30)).run


def test_guard_converts_from_other_timezones() -> None:
    from zoneinfo import ZoneInfo

    sgt = datetime(2026, 11, 18, 20, 30, tzinfo=ZoneInfo("Asia/Singapore"))  # 07:30 ET
    assert should_run(Job.CYCLE, sgt).run


def test_naive_time_is_rejected() -> None:
    with pytest.raises(ValueError):
        should_run(Job.CYCLE, datetime(2026, 11, 18, 7, 30))


# ------------------------------------------------------------- calendar model


def test_the_calendar_is_declarative_and_thanksgiving_is_explicitly_closed() -> None:
    assert set(MARKET_CALENDAR) == {
        date(2026, 11, day) for day in (17, 18, 19, 20, 23, 24, 25, 26, 27)
    }
    thanksgiving = MARKET_CALENDAR[date(2026, 11, 26)]
    assert thanksgiving.kind is SessionKind.CLOSED
    early = MARKET_CALENDAR[date(2026, 11, 27)]
    assert early.kind is SessionKind.EARLY_CLOSE
    assert early.close == time(13, 0) and early.eod_anchor == time(12, 45)
    for day in (17, 18, 19, 20, 23, 24, 25):
        assert MARKET_CALENDAR[date(2026, 11, day)].kind is SessionKind.OPEN


def test_competition_sessions_derives_only_trading_days() -> None:
    # The holiday is a CLOSED record: it never carries a close time.
    assert date(2026, 11, 26) not in COMPETITION_SESSIONS
    assert COMPETITION_SESSIONS[date(2026, 11, 27)] == time(13, 0)
    assert COMPETITION_SESSIONS[date(2026, 11, 25)] == time(16, 0)


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"kind": SessionKind.OPEN}, "needs open and close"),
        ({"kind": SessionKind.CLOSED, "close": time(13, 0)}, "no session times"),
        (
            {"kind": SessionKind.EARLY_CLOSE, "open": time(9, 30), "close": time(13, 0)},
            "anchor",
        ),
        (
            {
                "kind": SessionKind.EARLY_CLOSE,
                "open": time(9, 30),
                "close": time(13, 0),
                "eod_anchor": time(13, 30),
            },
            "anchor",
        ),
        (
            {
                "kind": SessionKind.EARLY_CLOSE,
                "open": time(9, 30),
                "close": time(13, 0),
                "eod_anchor": time(13, 0),
            },
            "anchor",
        ),
        (
            {
                "kind": SessionKind.OPEN,
                "open": time(9, 30),
                "close": time(16, 0),
                "eod_anchor": time(15, 0),
            },
            "anchors its EOD snapshot at the close",
        ),
    ],
)
def test_session_day_rejects_malformed_entries(kwargs: dict, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        SessionDay(**kwargs)


def test_session_day_unknown_date_returns_none() -> None:
    assert session_day(date(2026, 11, 21)) is None
    assert session_day(date(2026, 11, 30)) is None
    assert session_day(date(2026, 11, 26)) is MARKET_CALENDAR[date(2026, 11, 26)]


def test_slot_refuses_a_holiday() -> None:
    with pytest.raises(ValueError, match="market holiday"):
        slot(Job.EOD, date(2026, 11, 26))
    with pytest.raises(ValueError, match="market holiday"):
        slot(Job.CYCLE, date(2026, 11, 26))


def test_eod_anchor_is_the_close_on_full_sessions() -> None:
    assert eod_anchor(date(2026, 11, 25)) == _et(25, 16, 0)
    assert eod_anchor(date(2026, 11, 27)) == _et(27, 12, 45)


def test_execution_window_matches_the_cycle_window_and_caps_at_the_close() -> None:
    start, end = execution_window(date(2026, 11, 27))
    assert (start, end) == (_et(27, 9, 35), _et(27, 10, 5))
    start, end = execution_window(
        date(2026, 11, 27), execution_seconds=4 * 3600  # a deadline past the close
    )
    assert end == _et(27, 13, 0)


# -------------------------------------------------------- thanksgiving slots


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (_et(25, 7, 14), (False, Skip.TOO_EARLY)),
        (_et(25, 7, 15), (True, None)),
        (_et(25, 8, 0), (True, None)),
        (_et(25, 8, 1), (False, Skip.TOO_LATE)),
        (_et(26, 7, 30), (False, Skip.MARKET_HOLIDAY_SKIP)),
        (_et(26, 12, 0), (False, Skip.MARKET_HOLIDAY_SKIP)),
        (_et(28, 7, 30), (False, Skip.NOT_A_SESSION)),  # Saturday after the holiday
    ],
)
def test_cycle_decisions_across_thanksgiving(when: datetime, expected: tuple) -> None:
    decision = should_run(Job.CYCLE, when)
    assert (decision.run, decision.skip) == expected


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (_et(25, 16, 14), (False, Skip.TOO_EARLY)),
        (_et(25, 16, 15), (True, None)),
        (_et(25, 19, 0), (True, None)),
        (_et(25, 19, 1), (False, Skip.TOO_LATE)),
        (_et(26, 13, 0), (False, Skip.MARKET_HOLIDAY_SKIP)),
        (_et(26, 16, 20), (False, Skip.MARKET_HOLIDAY_SKIP)),
        (_et(27, 12, 29), (False, Skip.TOO_EARLY)),
        (_et(27, 12, 30), (True, None)),
        (_et(27, 12, 45), (True, None)),
        (_et(27, 12, 46), (False, Skip.TOO_LATE)),
        (_et(27, 13, 0), (False, Skip.TOO_LATE)),
        (_et(27, 16, 20), (False, Skip.TOO_LATE)),
    ],
)
def test_eod_decisions_across_thanksgiving(when: datetime, expected: tuple) -> None:
    decision = should_run(Job.EOD, when)
    assert (decision.run, decision.skip) == expected


def test_holiday_decision_names_the_session() -> None:
    decision = should_run(Job.CYCLE, _et(26, 7, 30))
    assert decision.session == date(2026, 11, 26)
    assert decision.skip is Skip.MARKET_HOLIDAY_SKIP


# --------------------------------------------------------------- market phase


@pytest.mark.parametrize(
    ("when", "phase"),
    [
        (_et(25, 6, 59), MarketPhase.PRE_MARKET),
        (_et(25, 9, 29), MarketPhase.PRE_MARKET),
        (_et(25, 9, 30), MarketPhase.OPENING),  # exactly at the bell
        (_et(25, 9, 34), MarketPhase.OPENING),
        (_et(25, 9, 35), MarketPhase.EXECUTION_WINDOW),
        (_et(25, 10, 4), MarketPhase.EXECUTION_WINDOW),
        (_et(25, 10, 5), MarketPhase.REGULAR_SESSION),  # executor deadline passed
        (_et(25, 15, 59), MarketPhase.REGULAR_SESSION),
        (_et(25, 16, 0), MarketPhase.AFTER_CLOSE),  # exactly at the close
        (_et(25, 16, 14), MarketPhase.AFTER_CLOSE),
        (_et(25, 16, 15), MarketPhase.EOD_DUE),
        (_et(25, 19, 0), MarketPhase.EOD_DUE),
        (_et(25, 19, 1), MarketPhase.AFTER_CLOSE),
        (_et(27, 9, 30), MarketPhase.OPENING),
        (_et(27, 9, 35), MarketPhase.EXECUTION_WINDOW),
        (_et(27, 10, 5), MarketPhase.REGULAR_SESSION),
        (_et(27, 12, 29), MarketPhase.REGULAR_SESSION),
        (_et(27, 12, 30), MarketPhase.EOD_DUE),
        (_et(27, 12, 45), MarketPhase.EOD_DUE),  # exactly at the anchor
        (_et(27, 12, 46), MarketPhase.REGULAR_SESSION),
        (_et(27, 12, 59), MarketPhase.REGULAR_SESSION),
        (_et(27, 13, 0), MarketPhase.AFTER_CLOSE),  # exactly at the early close
        (_et(27, 13, 20), MarketPhase.AFTER_CLOSE),
        (_et(26, 7, 30), MarketPhase.MARKET_HOLIDAY),
        (_et(26, 13, 0), MarketPhase.MARKET_HOLIDAY),
        (_et(21, 10, 0), MarketPhase.OFF_SESSION),
        (_et(30, 10, 0), MarketPhase.OFF_SESSION),
    ],
)
def test_market_phase_is_a_pure_function_of_the_calendar(
    when: datetime, phase: MarketPhase
) -> None:
    assert market_phase(when) is phase


def test_market_phase_is_dst_correct_for_late_november() -> None:
    # All competition days are EST (UTC-5); a UTC timestamp must land on the right phase.
    assert market_phase(datetime(2026, 11, 27, 17, 45, tzinfo=UTC)) is MarketPhase.EOD_DUE
    assert market_phase(datetime(2026, 11, 27, 18, 0, tzinfo=UTC)) is MarketPhase.AFTER_CLOSE
    assert market_phase(datetime(2026, 11, 26, 14, 30, tzinfo=UTC)) is (
        MarketPhase.MARKET_HOLIDAY
    )


def test_market_phase_honours_execution_parameters() -> None:
    # A shorter Executor deadline closes the execution phase at its own boundary.
    assert (
        market_phase(_et(25, 9, 45), execution_seconds=600) is MarketPhase.REGULAR_SESSION
    )
    assert market_phase(_et(25, 9, 40), execution_seconds=600) is (
        MarketPhase.EXECUTION_WINDOW
    )
    # A deadline past the close makes the window end at the early close itself:
    # 12:59 is still inside it, and the 12:30-12:45 EOD slot takes precedence.
    assert (
        market_phase(_et(27, 12, 59), execution_seconds=4 * 3600)
        is MarketPhase.EXECUTION_WINDOW
    )
    assert (
        market_phase(_et(27, 12, 20), execution_seconds=4 * 3600)
        is MarketPhase.EXECUTION_WINDOW
    )


def test_market_phase_rejects_naive_time() -> None:
    with pytest.raises(ValueError):
        market_phase(datetime(2026, 11, 25, 10, 0))


def test_no_phase_or_slot_depends_on_wall_clock_sleep() -> None:
    # The phase map is total and deterministic: every instant of Thanksgiving day
    # yields exactly one phase, computed only from the timestamp and the calendar.
    seen = set()
    for hour in range(24):
        phase = market_phase(datetime(2026, 11, 26, hour, 0, tzinfo=ET))
        assert phase in set(MarketPhase)
        seen.add(phase)
    assert seen == {MarketPhase.MARKET_HOLIDAY}
    # Thanksgiving spans UTC days in ET terms too: every UTC instant still maps onto it.
    assert {
        market_phase(datetime(2026, 11, 26, hour, 0, tzinfo=UTC)) for hour in range(5, 24)
    } == {MarketPhase.MARKET_HOLIDAY}
    assert {
        market_phase(datetime(2026, 11, 27, hour, 0, tzinfo=UTC)) for hour in range(0, 5)
    } == {MarketPhase.MARKET_HOLIDAY}
