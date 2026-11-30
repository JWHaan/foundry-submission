"""Persisted submission limiter: per-minute and per-session caps survive restarts."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from foundry.cloud.gate_confirm import SubmissionLimiter
from foundry.ops.limiter import RATE_LIMIT_MINUTE, RATE_LIMIT_SESSION, SqliteSubmissionLimiter

# 2026-11-20 is in EST (UTC-5), so ET midnight is 05:00 UTC.
SESSION_DAY = date(2026, 11, 20)
T0 = datetime(2026, 11, 20, 14, 0, tzinfo=UTC)  # 09:00 ET, mid-session


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "state" / "limits.sqlite"


def test_ten_per_minute_allowed_eleventh_refused(db: Path) -> None:
    with SqliteSubmissionLimiter(db) as lim:
        for _ in range(10):
            assert lim.acquire(T0) is None
        assert lim.acquire(T0 + timedelta(seconds=59)) == RATE_LIMIT_MINUTE


def test_refusal_does_not_insert_a_row(db: Path) -> None:
    with SqliteSubmissionLimiter(db) as lim:
        for _ in range(10):
            lim.acquire(T0)
        assert lim.acquire(T0) == RATE_LIMIT_MINUTE
        assert lim.acquire(T0) == RATE_LIMIT_MINUTE
        assert lim.count(SESSION_DAY) == 10


def test_minute_window_frees_after_61_seconds(db: Path) -> None:
    with SqliteSubmissionLimiter(db) as lim:
        for _ in range(10):
            lim.acquire(T0)
        assert lim.acquire(T0 + timedelta(seconds=61)) is None


def test_session_cap_refuses_151st_acquire(db: Path) -> None:
    # 61 s apart keeps every slot outside the minute window, isolating the session cap.
    with SqliteSubmissionLimiter(db) as lim:
        for i in range(150):
            assert lim.acquire(T0 + timedelta(seconds=61 * i)) is None
        assert lim.count(SESSION_DAY) == 150
        last = T0 + timedelta(seconds=61 * 150)
        assert lim.acquire(last) == RATE_LIMIT_SESSION
        assert lim.count(SESSION_DAY) == 150


def test_counts_survive_restart(db: Path) -> None:
    lim = SqliteSubmissionLimiter(db)
    for _ in range(10):
        assert lim.acquire(T0) is None
    lim.close()

    with SqliteSubmissionLimiter(db) as reopened:
        assert reopened.count(SESSION_DAY) == 10
        # The minute window is still full after restart.
        assert reopened.acquire(T0) == RATE_LIMIT_MINUTE


def test_session_count_survives_restart(db: Path) -> None:
    with SqliteSubmissionLimiter(db) as lim:
        for i in range(150):
            lim.acquire(T0 + timedelta(seconds=61 * i))

    with SqliteSubmissionLimiter(db) as reopened:
        assert reopened.acquire(T0 + timedelta(hours=10)) == RATE_LIMIT_SESSION


def test_new_et_session_resets_session_count(db: Path) -> None:
    with SqliteSubmissionLimiter(db) as lim:
        # 23:58 ET on 2026-11-19 (04:58 UTC on the 20th) through the old session.
        before = datetime(2026, 11, 20, 4, 58, tzinfo=UTC)
        for i in range(150):
            assert lim.acquire(before - timedelta(seconds=61 * (149 - i))) is None
        assert lim.count(date(2026, 11, 19)) == 150

        # 00:01 ET on 2026-11-20 (05:01 UTC) is a new session.
        after = datetime(2026, 11, 20, 5, 1, tzinfo=UTC)
        assert lim.acquire(after) is None
        assert lim.count(date(2026, 11, 19)) == 150
        assert lim.count(SESSION_DAY) == 1


def test_timestamps_are_stored_as_utc_text(db: Path) -> None:
    est = timezone(timedelta(hours=-5))
    with SqliteSubmissionLimiter(db) as lim:
        assert lim.acquire(T0.astimezone(est)) is None
        row = (
            lim._connection()
            .execute("SELECT acquired_at_utc, et_session FROM submission_slots")
            .fetchone()
        )
    assert row == ("2026-11-20T14:00:00.000000Z", "2026-11-20")


def test_naive_datetime_rejected(db: Path) -> None:
    with SqliteSubmissionLimiter(db) as lim, pytest.raises(ValueError, match="timezone-aware"):
        lim.acquire(datetime(2026, 11, 20, 14, 0))


def test_closed_limiter_refuses_to_acquire(db: Path) -> None:
    lim = SqliteSubmissionLimiter(db)
    lim.close()
    with pytest.raises(RuntimeError, match="closed"):
        lim.acquire(T0)


@pytest.mark.parametrize("bad", [0, -1, True, False, 1.5, "10", None])
def test_invalid_per_minute_rejected(db: Path, bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        SqliteSubmissionLimiter(db, per_minute=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [0, -150, True, 150.0, "150"])
def test_invalid_per_session_rejected(db: Path, bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        SqliteSubmissionLimiter(db, per_session=bad)  # type: ignore[arg-type]


def test_custom_caps_are_enforced(db: Path) -> None:
    with SqliteSubmissionLimiter(db, per_minute=2, per_session=3) as lim:
        assert lim.acquire(T0) is None
        assert lim.acquire(T0) is None
        assert lim.acquire(T0) == RATE_LIMIT_MINUTE
        assert lim.acquire(T0 + timedelta(seconds=61)) is None
        assert lim.acquire(T0 + timedelta(seconds=122)) == RATE_LIMIT_SESSION


def test_satisfies_submission_limiter_protocol(db: Path) -> None:
    def as_protocol(limiter: SubmissionLimiter) -> SubmissionLimiter:
        return limiter

    with SqliteSubmissionLimiter(db) as lim:
        assert as_protocol(lim).acquire(T0) is None


def test_backward_clock_step_still_counts_slots_stamped_after_now(tmp_path):
    # Regression: a slot stamped 1 ms after the supplied now (NTP step back) was not counted.
    limiter = SqliteSubmissionLimiter(tmp_path / "limiter.sqlite", per_minute=2)
    t0 = datetime(2026, 11, 18, 14, 40, tzinfo=UTC)
    assert limiter.acquire(t0) is None
    assert limiter.acquire(t0) is None
    assert limiter.acquire(t0 - timedelta(milliseconds=1)) == RATE_LIMIT_MINUTE
    assert limiter.acquire(t0 - timedelta(minutes=4)) == RATE_LIMIT_MINUTE
    # Real time moving past the stored slots frees the window as before.
    assert limiter.acquire(t0 + timedelta(seconds=60)) is None


def test_far_future_slots_do_not_block_the_minute_window(tmp_path):
    # Slots stamped more than the step tolerance ahead are not treated as recent submissions.
    limiter = SqliteSubmissionLimiter(tmp_path / "limiter.sqlite", per_minute=2)
    t0 = datetime(2026, 11, 18, 14, 40, tzinfo=UTC)
    assert limiter.acquire(t0 + timedelta(hours=2)) is None
    assert limiter.acquire(t0 + timedelta(hours=2)) is None
    assert limiter.acquire(t0) is None
