from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import httpx
import pandas as pd

from foundry.domain.symbol import CanonicalSymbol, canonical_broker_form

ET = ZoneInfo("America/New_York")


@lru_cache(maxsize=8)
def _calendar(start_year: int, end_year: int):
    return xcals.get_calendar("XNYS", start=f"{start_year - 1}-01-01", end=f"{end_year + 1}-12-31")


def market_calendar(start: date, end: date):
    return _calendar(start.year, end.year)


def sessions_before(session: date, count: int = 35) -> tuple[date, ...]:
    start = session - timedelta(days=count * 3)
    calendar = market_calendar(start, session)
    if not calendar.is_session(session):
        raise ValueError(f"{session} is not an XNYS session")
    sessions = calendar.sessions_in_range(start, session - timedelta(days=1))
    if len(sessions) < count:
        raise ValueError("insufficient calendar history")
    return tuple(value.date() for value in sessions[-count:])


class BarFetchError(ValueError):
    pass


@dataclass(frozen=True, kw_only=True, slots=True)
class Bar:
    symbol: str
    et_date: date
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    source: str
    fetched_at: datetime


def bar_is_valid(bar: Bar) -> bool:
    if not bar.symbol or not bar.source or type(bar.et_date) is not date:
        return False
    for stamp in (bar.timestamp, bar.fetched_at):
        if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
            return False
    if bar.timestamp.astimezone(ET).date() != bar.et_date:
        return False
    calendar = market_calendar(bar.et_date, bar.et_date)
    if not calendar.is_session(bar.et_date):
        return False
    if (
        not calendar.session_open(bar.et_date)
        <= bar.timestamp
        <= calendar.session_close(bar.et_date)
    ):
        return False
    values = (bar.open, bar.high, bar.low, bar.close, bar.volume)
    if any(
        isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
        for x in values
    ):
        return False
    return min(values[:4]) > 0 and bar.volume >= 0


class BarSource(Protocol):
    def fetch(self, symbol: str, sessions: tuple[date, ...]) -> tuple[Bar, ...]: ...


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True, kw_only=True)
class YahooBarSource:
    base_url: str = "https://query1.finance.yahoo.com/v8/finance/chart"
    max_retries: int = 3
    timeout_seconds: float = 10.0
    pacing_seconds: float = 1.5
    client: httpx.Client | None = None
    clock: Callable[[], datetime] = _now
    sleep: Callable[[float], None] = time.sleep

    def fetch(self, symbol: str, sessions: tuple[date, ...]) -> tuple[Bar, ...]:
        if canonical_broker_form(symbol) is None:
            raise BarFetchError("expected canonical US.* symbol")
        if not sessions:
            return ()
        if self.max_retries < 1 or self.timeout_seconds <= 0 or self.pacing_seconds < 0:
            raise ValueError("invalid Yahoo request settings")
        ordered = sorted(set(sessions))
        calendar = market_calendar(ordered[0], ordered[-1])
        available = tuple(
            value.date() for value in calendar.sessions_in_range(ordered[0], ordered[-1])
        )
        indices = {day: index for index, day in enumerate(available)}
        if any(day not in indices for day in ordered):
            raise BarFetchError("requested date is not an exchange session")
        groups: list[list[date]] = []
        for day in ordered:
            if not groups or indices[day] != indices[groups[-1][-1]] + 1:
                groups.append([])
            groups[-1].append(day)
        owned = self.client is None
        client = self.client or httpx.Client(
            timeout=self.timeout_seconds, headers={"User-Agent": "Mozilla/5.0"}
        )
        bars: list[Bar] = []
        try:
            for group in groups:
                params = {
                    "interval": "1d",
                    "period1": int(calendar.session_open(group[0]).timestamp()),
                    "period2": int(calendar.session_close(group[-1]).timestamp()) + 1,
                }
                for attempt in range(self.max_retries):
                    self.sleep(self.pacing_seconds)
                    try:
                        response = client.get(
                            f"{self.base_url}/{CanonicalSymbol.parse(symbol).yahoo}",
                            params=params,
                            timeout=self.timeout_seconds,
                        )
                        response.raise_for_status()
                        fetched_at = self.clock()
                        bars.extend(
                            self._parse_response(response.json(), symbol, fetched_at, set(group))
                        )
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        if attempt + 1 == self.max_retries:
                            raise BarFetchError(f"failed to fetch {symbol}: {exc}") from exc
            return tuple(bars)
        finally:
            if owned:
                client.close()

    def _parse_response(
        self,
        data: dict,
        symbol: str,
        fetched_at: datetime,
        requested_dates: set[date],
    ) -> tuple[Bar, ...]:
        try:
            if fetched_at.tzinfo is None or fetched_at.utcoffset() is None:
                raise ValueError("naive retrieval timestamp")
            chart = data["chart"]
            if chart.get("error") is not None:
                raise ValueError(f"Yahoo chart error: {chart['error']}")
            if len(chart["result"]) != 1:
                raise ValueError("expected one chart result")
            result = chart["result"][0]
            if result["meta"]["symbol"] != CanonicalSymbol.parse(symbol).yahoo:
                raise ValueError("Yahoo chart symbol mismatch")
            quotes = result["indicators"]["quote"]
            if len(quotes) != 1:
                raise ValueError("expected one OHLCV series")
            fields = ("open", "high", "low", "close", "volume")
            arrays = [result["timestamp"], *(quotes[0][field] for field in fields)]
            if any(not isinstance(array, list) for array in arrays):
                raise ValueError("OHLCV arrays must be lists")
            if len({len(array) for array in arrays}) != 1:
                raise ValueError("OHLCV array length mismatch")
            bars = []
            for stamp, *values in zip(*arrays, strict=True):
                if (
                    isinstance(stamp, bool)
                    or not isinstance(stamp, (int, float))
                    or not math.isfinite(stamp)
                ):
                    raise ValueError("invalid bar timestamp")
                timestamp = datetime.fromtimestamp(stamp, UTC)
                day = timestamp.astimezone(ET).date()
                if day not in requested_dates:
                    continue
                if any(
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    for value in values
                ):
                    raise ValueError("invalid OHLCV value")
                bars.append(
                    Bar(
                        symbol=symbol,
                        et_date=day,
                        timestamp=timestamp,
                        **dict(zip(fields, map(float, values), strict=True)),
                        source="yahoo_chart",
                        fetched_at=fetched_at,
                    )
                )
            return tuple(bars)
        except (KeyError, TypeError, IndexError, ValueError, OverflowError, AttributeError) as exc:
            raise BarFetchError(f"malformed chart for {symbol}: {exc}") from exc


@dataclass(frozen=True, slots=True, kw_only=True)
class BarCache:
    db_path: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "db_path", Path(self.db_path))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS bars (
                symbol TEXT NOT NULL, et_date TEXT NOT NULL, timestamp TEXT NOT NULL,
                open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
                close REAL NOT NULL, volume REAL NOT NULL, source TEXT NOT NULL,
                fetched_at TEXT NOT NULL, PRIMARY KEY (symbol, et_date))""")

    def put(self, bars: tuple[Bar, ...]) -> None:
        keys = [(bar.symbol, bar.et_date) for bar in bars]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate incoming session")
        if any(not bar_is_valid(bar) for bar in bars):
            raise ValueError("invalid or off-session bar cannot enter cache")
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            for bar in bars:
                values = (
                    bar.symbol,
                    bar.et_date.isoformat(),
                    bar.timestamp.astimezone(UTC).isoformat(),
                    bar.open,
                    bar.high,
                    bar.low,
                    bar.close,
                    bar.volume,
                    bar.source,
                    bar.fetched_at.astimezone(UTC).isoformat(),
                )
                existing = conn.execute(
                    "SELECT * FROM bars WHERE symbol=? AND et_date=?",
                    values[:2],
                ).fetchone()
                if existing is not None and existing[:-1] != values[:-1]:
                    raise ValueError("conflicting cached bar")
                if existing is None:
                    conn.execute("INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?)", values)

    def get_missing(
        self, symbols: tuple[str, ...], sessions: tuple[date, ...]
    ) -> dict[str, list[date]]:
        existing = {(bar.symbol, bar.et_date) for bar in self.get_all(symbols, sessions)}
        return {
            symbol: [day for day in sorted(set(sessions)) if (symbol, day) not in existing]
            for symbol in sorted(set(symbols))
        }

    def get_all(self, symbols: tuple[str, ...], sessions: tuple[date, ...]) -> tuple[Bar, ...]:
        if not sessions:
            return ()
        bars = []
        placeholders = ",".join("?" for _ in sessions)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            for symbol in sorted(set(symbols)):
                rows = conn.execute(
                    "SELECT * FROM bars WHERE symbol=? "
                    f"AND et_date IN ({placeholders}) ORDER BY et_date",
                    (symbol, *(day.isoformat() for day in sessions)),
                )
                for row in rows:
                    bar = Bar(
                        symbol=row[0],
                        et_date=date.fromisoformat(row[1]),
                        timestamp=datetime.fromisoformat(row[2]),
                        open=row[3],
                        high=row[4],
                        low=row[5],
                        close=row[6],
                        volume=row[7],
                        source=row[8],
                        fetched_at=datetime.fromisoformat(row[9]),
                    )
                    if not bar_is_valid(bar):
                        raise ValueError("invalid cached bar")
                    bars.append(bar)
        return tuple(bars)


def assemble_panel(bars: tuple[Bar, ...]) -> pd.DataFrame:
    columns = [
        "symbol",
        "date",
        "bar_timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "source",
        "fetched_at",
    ]
    rows = [
        (
            bar.symbol,
            bar.et_date,
            bar.timestamp,
            bar.open,
            bar.high,
            bar.low,
            bar.close,
            bar.volume,
            bar.source,
            bar.fetched_at,
        )
        for bar in bars
    ]
    return (
        pd.DataFrame(rows, columns=columns)
        .sort_values(["symbol", "date"], kind="stable")
        .reset_index(drop=True)
    )
