from datetime import UTC, date, datetime, timedelta

import pandas as pd
import pytest

from foundry.data.bars import market_calendar, sessions_before
from foundry.data.quality import (
    FreshnessError,
    check_quality,
    clean_panel,
    expected_signal_session,
    verify_freshness,
)

SESSION = date(2026, 11, 19)


def panel_for(members=("US.A",), session=SESSION, count=35):
    days = sessions_before(session, count)
    calendar = market_calendar(days[0], session)
    return pd.DataFrame(
        [
            {
                "symbol": symbol,
                "date": day,
                "bar_timestamp": calendar.session_open(day).to_pydatetime(),
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000.0,
            }
            for symbol in members
            for day in days
        ]
    )


def test_good_immutable_report():
    report = check_quality(panel_for(), ("US.A",), session=SESSION)
    assert report.whole_book_ok and report.data_quality_ok
    assert report.data_as_of == market_calendar(SESSION, SESSION).session_close(date(2026, 11, 18))
    with pytest.raises(TypeError):
        report.exclusions["US.A"] = "changed"


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("duplicate", "duplicate_sessions"),
        ("gap", "missing_session"),
        ("stale", "stale_last_bar"),
        ("zero", "invalid_ohlcv"),
        ("bool", "invalid_ohlcv"),
        ("infinity", "invalid_ohlcv"),
        ("none", "invalid_ohlcv"),
        ("naive", "invalid_timestamp"),
    ],
)
def test_only_bad_name_excluded(failure, reason):
    members = tuple(f"US.S{index}" for index in range(20))
    panel = panel_for(members)
    indices = panel.index[panel.symbol == members[0]]
    if failure == "duplicate":
        panel = pd.concat([panel, panel.loc[[indices[-1]]]], ignore_index=True)
    elif failure in {"gap", "stale"}:
        panel = panel.drop(indices[-3 if failure == "gap" else -1])
    elif failure == "naive":
        panel["bar_timestamp"] = panel["bar_timestamp"].astype(object)
        panel.at[indices[-1], "bar_timestamp"] = pd.Timestamp("2026-11-18 09:30")
    else:
        panel["close"] = panel["close"].astype(object)
        panel.at[indices[-1], "close"] = {
            "zero": 0.0,
            "bool": True,
            "infinity": float("inf"),
            "none": None,
        }[failure]
    report = check_quality(panel, members, session=SESSION)
    assert report.failed_count == 1
    assert report.whole_book_ok
    assert report.exclusions[members[0]].startswith(reason)
    assert all(report.exclusions[symbol] is None for symbol in members[1:])


@pytest.mark.parametrize("failures,healthy", [(5, True), (6, False)])
def test_exact_threshold(failures, healthy):
    members = tuple(f"US.S{index}" for index in range(100))
    panel = panel_for(members)
    panel = panel.loc[~panel.symbol.isin(members[:failures])]
    report = check_quality(panel, members, session=SESSION)
    assert report.whole_book_ok is healthy
    assert report.failed_count == failures


def test_off_session_splice_and_future_are_removed():
    session = date(2025, 11, 13)
    panel = panel_for(session=session)
    splice = panel.iloc[-1].copy()
    splice["bar_timestamp"] -= timedelta(hours=1)
    future = panel.iloc[-1].copy()
    future["date"] = session
    future["bar_timestamp"] = market_calendar(session, session).session_open(session)
    future["close"] = 1e20
    augmented = pd.concat([panel, pd.DataFrame([splice, future])], ignore_index=True)
    report = check_quality(augmented, ("US.A",), session=session)
    assert report.whole_book_ok
    assert report.dropped_rows_evidence == 2
    cleaned, dropped = clean_panel(augmented, session=session)
    assert dropped == 2 and len(cleaned) == len(panel)
    assert cleaned["close"].max() == 101.0


def test_early_close_used_for_freshness():
    session = date(2026, 11, 30)
    report = check_quality(panel_for(session=session), ("US.A",), session=session)
    assert report.data_as_of.hour == 18
    assert report.whole_book_ok
    verify_freshness(report, now=datetime(2026, 11, 30, 12, 15, tzinfo=UTC), cycle_session=session)


@pytest.mark.parametrize(
    "now,expected",
    [
        # Premarket and regular-hours instants use the prior session, never today's bar.
        (datetime(2026, 11, 23, 12, 15, tzinfo=UTC), date(2026, 11, 20)),  # Mon 07:15 ET
        (datetime(2026, 11, 24, 20, 0, tzinfo=UTC), date(2026, 11, 23)),  # Tue 15:00 ET
        # Weekend rolls forward to Monday, so Friday's bars are the cutoff.
        (datetime(2026, 11, 21, 17, 0, tzinfo=UTC), date(2026, 11, 20)),  # Sat
        # Thanksgiving (Thu Nov 26) and the Nov 27 early close.
        (datetime(2026, 11, 26, 15, 0, tzinfo=UTC), date(2026, 11, 25)),  # Thu holiday
        (datetime(2026, 11, 27, 12, 15, tzinfo=UTC), date(2026, 11, 25)),  # Fri 07:15 ET
    ],
)
def test_expected_signal_session_follows_exchange_calendar(now, expected):
    assert expected_signal_session(now) == expected


def test_expected_signal_session_rejects_naive_clock():
    with pytest.raises(FreshnessError) as info:
        expected_signal_session(datetime(2026, 11, 23, 12, 15))
    assert not info.value.stale


def test_friday_close_is_fresh_on_monday_premarket_and_holiday_gap_too():
    friday = date(2026, 11, 20)
    monday = date(2026, 11, 23)
    report = check_quality(panel_for(session=monday), ("US.A",), session=monday)
    assert report.data_as_of.date() == friday
    verify_freshness(report, now=datetime(2026, 11, 23, 12, 15, tzinfo=UTC), cycle_session=monday)
    gap = date(2026, 11, 27)
    report = check_quality(panel_for(session=gap), ("US.A",), session=gap)
    verify_freshness(report, now=datetime(2026, 11, 27, 12, 15, tzinfo=UTC), cycle_session=gap)


def test_snapshot_fails_once_clock_is_two_sessions_past_its_data():
    monday = date(2026, 11, 23)
    report = check_quality(panel_for(session=monday), ("US.A",), session=monday)
    # Data through Fri Nov 20; Tue Nov 24 expects Mon Nov 23 bars.
    with pytest.raises(FreshnessError, match="do not match expected session 2026-11-23") as info:
        verify_freshness(
            report, now=datetime(2026, 11, 24, 12, 15, tzinfo=UTC), cycle_session=monday
        )
    assert info.value.stale


@pytest.mark.parametrize(
    "now,cycle,stale,pattern",
    [
        (datetime(2026, 11, 19, 12, 15), SESSION, False, "missing or invalid"),
        (
            datetime(2026, 11, 19, 12, 15, tzinfo=UTC),
            date(2026, 11, 18),
            False,
            "different session",
        ),
        (datetime(2026, 11, 18, 12, 0, tzinfo=UTC), SESSION, True, "future"),
        (datetime(2026, 11, 20, 12, 15, tzinfo=UTC), SESSION, True, "do not match"),
    ],
)
def test_verify_freshness_fails_closed(now, cycle, stale, pattern):
    report = check_quality(panel_for(), ("US.A",), session=SESSION)
    with pytest.raises(FreshnessError, match=pattern) as info:
        verify_freshness(report, now=now, cycle_session=cycle)
    assert info.value.stale is stale


def test_empty_universe_fails():
    assert not check_quality(pd.DataFrame(), (), session=SESSION).whole_book_ok


@pytest.mark.parametrize(
    "missing,reason,stale",
    [
        (4, "stale_last_bar", True),
        (5, "inactive_last_bar", False),
        (30, "inactive_last_bar", False),
    ],
)
def test_long_dead_name_is_excluded_not_stale(missing, reason, stale):
    members = tuple(f"US.S{index}" for index in range(30))
    panel = panel_for(members)
    dead = panel.index[panel.symbol == members[0]][-missing:]
    report = check_quality(panel.drop(dead), members, session=SESSION)
    assert report.exclusions[members[0]].startswith(reason)
    assert (members[0] in report.stale_names) is stale
    assert report.failed_count == 1 and report.whole_book_ok


def test_feed_wide_outage_still_fails_the_book():
    members = tuple(f"US.S{index}" for index in range(30))
    panel = panel_for(members)
    latest = sessions_before(SESSION, 5)
    report = check_quality(panel.loc[~panel.date.isin(latest)], members, session=SESSION)
    assert not report.whole_book_ok
