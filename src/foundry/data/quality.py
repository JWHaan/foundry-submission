from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import MappingProxyType

import pandas as pd

from foundry.data.bars import ET, market_calendar, sessions_before

#: A name whose newest bar misses this many of the latest sessions has stopped trading
#: (delisted, acquired, long halt): it is excluded like any other bad name and counts
#: toward the 5% whole-book limit, instead of stopping the book as a stale feed would.
#: A shorter gap still looks like vendor lag and stops the cycle as stale data.
INACTIVE_AFTER_SESSIONS = 5


class FreshnessError(ValueError):
    """Freshness could not be verified; ``stale`` marks data that is simply too old."""

    def __init__(self, detail: str, *, stale: bool) -> None:
        super().__init__(detail)
        self.stale = stale


def _aware(stamp: datetime) -> bool:
    return (
        isinstance(stamp, datetime) and stamp.tzinfo is not None and stamp.utcoffset() is not None
    )


def expected_signal_session(now: datetime) -> date:
    """Use the session before the next-or-current ET trading date, never today's bar."""

    if not _aware(now):
        raise FreshnessError("verification clock must be timezone-aware", stale=False)
    today = now.astimezone(ET).date()
    calendar = market_calendar(today, today + timedelta(days=14))
    execution = calendar.date_to_session(today, direction="next").date()
    return sessions_before(execution, 1)[-1]


@dataclass(frozen=True, slots=True, kw_only=True)
class QualityReport:
    report_date: date
    exclusions: Mapping[str, str | None]
    last_valid_bar: datetime | None
    whole_book_ok: bool
    failed_count: int
    total_members: int
    stale_names: frozenset[str] = frozenset()
    dropped_rows_evidence: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "exclusions", MappingProxyType(dict(self.exclusions)))
        object.__setattr__(self, "stale_names", frozenset(self.stale_names))

    @property
    def data_as_of(self) -> datetime | None:
        return self.last_valid_bar

    @property
    def data_quality_ok(self) -> bool:
        return self.whole_book_ok


def clean_panel(panel: pd.DataFrame, *, session: date) -> tuple[pd.DataFrame, int]:
    previous = sessions_before(session, 1)[-1]
    rows, dropped = [], 0
    timestamp_column = "bar_timestamp" if "bar_timestamp" in panel else "timestamp"
    for raw in panel.to_dict("records"):
        row = dict(raw)
        row["_invalid_timestamp"] = False
        try:
            stamp = pd.Timestamp(row[timestamp_column])
            if pd.isna(stamp) or stamp.tzinfo is None:
                raise ValueError("missing or naive bar timestamp")
            day = stamp.tz_convert(ET).date()
            if day > previous:
                dropped += 1
                continue
            calendar = market_calendar(day, previous)
            if not calendar.is_session(day) or not (
                calendar.session_open(day) <= stamp <= calendar.session_close(day)
            ):
                dropped += 1
                continue
            if "date" in row and pd.Timestamp(row["date"]).date() != day:
                raise ValueError("bar date does not match timestamp")
            row["date"] = day
            row["bar_timestamp"] = stamp.to_pydatetime()
            # Daily cross-sectional operators must group by session, not vendor stamp time.
            row.pop("timestamp", None)
        except (ValueError, TypeError, KeyError, OverflowError):
            row["_invalid_timestamp"] = True
        rows.append(row)
    columns = list(dict.fromkeys([*panel.columns, "date", "bar_timestamp", "_invalid_timestamp"]))
    columns = [column for column in columns if column != "timestamp"]
    return pd.DataFrame(rows, columns=columns), dropped


def check_quality(panel: pd.DataFrame, members: tuple[str, ...], *, session: date) -> QualityReport:
    required = sessions_before(session, 21)
    previous = required[-1]
    clean, dropped = clean_panel(panel, session=session)
    exclusions: dict[str, str | None] = {}
    stale_names = set()
    fields = ("open", "high", "low", "close", "volume")
    for symbol in sorted(set(members)):
        group = clean.loc[clean["symbol"] == symbol] if "symbol" in clean else pd.DataFrame()
        reason = None
        if group.empty:
            reason = "no_bars"
        elif group["_invalid_timestamp"].any():
            reason = "invalid_timestamp"
        elif group["date"].duplicated().any():
            reason = "duplicate_sessions"
        elif any(field not in group for field in fields):
            reason = "missing_ohlcv"
        else:
            values = [
                tuple(row) for row in group.loc[:, list(fields)].itertuples(index=False, name=None)
            ]
            if any(
                any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    for value in row
                )
                or min(row[:4]) <= 0
                or row[4] < 0
                for row in values
            ):
                reason = "invalid_ohlcv"
            elif max(group["date"]) < required[-INACTIVE_AFTER_SESSIONS]:
                reason = f"inactive_last_bar_{max(group['date'])}"
            elif max(group["date"]) < previous:
                reason = f"stale_last_bar_{max(group['date'])}"
                stale_names.add(symbol)
            elif len(group) < 21:
                reason = f"insufficient_bars_{len(group)}"
            elif not set(required).issubset(set(group["date"])):
                reason = "missing_session"
        exclusions[symbol] = reason
    failed = sum(reason is not None for reason in exclusions.values())
    total = len(exclusions)
    close = None
    if failed < total:
        close = market_calendar(previous, session).session_close(previous).to_pydatetime()
    return QualityReport(
        report_date=session,
        exclusions=exclusions,
        last_valid_bar=close,
        whole_book_ok=total > 0 and failed * 100 <= total * 5,
        failed_count=failed,
        total_members=total,
        stale_names=frozenset(stale_names),
        dropped_rows_evidence=dropped,
    )


def verify_freshness(report: QualityReport, *, now: datetime, cycle_session: date) -> None:
    """Bind the report to its cycle but derive the cutoff from the actual execution clock."""

    if not _aware(now) or report.data_as_of is None or not _aware(report.data_as_of):
        raise FreshnessError("missing or invalid freshness timestamps", stale=False)
    if report.report_date != cycle_session:
        raise FreshnessError("quality report belongs to a different session", stale=False)
    if report.data_as_of > now:
        raise FreshnessError("bar timestamp is in the future", stale=True)
    expected = expected_signal_session(now)
    cutoff = market_calendar(expected, expected).session_close(expected).to_pydatetime()
    if report.data_as_of != cutoff:
        raise FreshnessError(
            f"latest bars {report.data_as_of.isoformat()} do not match expected session "
            f"{expected.isoformat()} close {cutoff.isoformat()}",
            stale=True,
        )
