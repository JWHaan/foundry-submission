import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from foundry.data.bars import (
    Bar,
    BarCache,
    BarFetchError,
    YahooBarSource,
    assemble_panel,
    market_calendar,
    sessions_before,
)


def make_bar(day=date(2026, 11, 18), **changes):
    return replace(
        Bar(
            symbol="US.AAPL",
            et_date=day,
            timestamp=market_calendar(day, day).session_open(day).to_pydatetime(),
            open=100.0,
            high=102.0,
            low=99.0,
            close=101.0,
            volume=1000.0,
            source="yahoo_chart",
            fetched_at=datetime(2026, 11, 19, 12, tzinfo=UTC),
        ),
        **changes,
    )


def payload(days, ticker="AAPL"):
    return {
        "chart": {
            "error": None,
            "result": [
                {
                    "meta": {"symbol": ticker},
                    "timestamp": [int(make_bar(day).timestamp.timestamp()) for day in days],
                    "indicators": {
                        "quote": [
                            {
                                field: [value] * len(days)
                                for field, value in zip(
                                    ("open", "high", "low", "close", "volume"),
                                    (100.0, 102.0, 99.0, 101.0, 1000.0),
                                    strict=True,
                                )
                            }
                        ]
                    },
                }
            ],
        }
    }


def test_fetch_path_and_exact_missing_ranges():
    days = (date(2026, 11, 16), date(2026, 11, 18))
    requests, sleeps = [], []

    def handler(request):
        requests.append(request)
        start = int(request.url.params["period1"])
        selected = [day for day in days if int(make_bar(day).timestamp.timestamp()) == start]
        return httpx.Response(200, json=payload(selected, "BRK-B"))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bars = YahooBarSource(client=client, sleep=sleeps.append).fetch("US.BRK.B", days)
    assert len(requests) == 2
    assert all(request.url.path == "/v8/finance/chart/BRK-B" for request in requests)
    assert [bar.et_date for bar in bars] == list(days)
    assert sleeps == [1.5, 1.5]


def test_retries_paced():
    calls, sleeps = [], []
    day = date(2026, 11, 18)

    def handler(request):
        calls.append(request)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(200, json=payload([day]))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        bars = YahooBarSource(client=client, sleep=sleeps.append).fetch("US.AAPL", (day,))
    assert len(bars) == 1
    assert sleeps == [1.5] * 3


@pytest.mark.parametrize("failure", ["missing", "length", "symbol", "null", "bool", "string"])
def test_malformed_data_raises(failure):
    day = date(2026, 11, 18)
    data = payload([day])
    result = data["chart"]["result"][0]
    if failure == "missing":
        data = {}
    elif failure == "length":
        result["indicators"]["quote"][0]["close"] = []
    elif failure == "symbol":
        result["meta"]["symbol"] = "OTHER"
    else:
        result["indicators"]["quote"][0]["close"][0] = {
            "null": None,
            "bool": True,
            "string": "Infinity",
        }[failure]
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data))
        ) as client,
        pytest.raises(BarFetchError),
    ):
        YahooBarSource(client=client, sleep=lambda _: None).fetch("US.AAPL", (day,))


def test_off_session_stamp_observable():
    day = date(2025, 11, 12)
    data = payload([day])
    stamp = make_bar(day).timestamp - timedelta(hours=1)
    data["chart"]["result"][0]["timestamp"] = [int(stamp.timestamp())]
    bars = YahooBarSource()._parse_response(data, "US.AAPL", make_bar().fetched_at, {day})
    assert bars[0].timestamp == stamp
    assert assemble_panel(bars).iloc[0]["bar_timestamp"] == stamp


def test_cache_resume_exact_missing_and_metadata(tmp_path):
    days = sessions_before(date(2026, 11, 19), 3)
    cache = BarCache(db_path=tmp_path / "bars.sqlite")
    cache.put((make_bar(days[0]), make_bar(days[2])))
    requested = cache.get_missing(("US.AAPL",), days)
    assert requested == {"US.AAPL": [days[1]]}
    cache.put(tuple(make_bar(day) for day in requested["US.AAPL"]))
    assert cache.get_missing(("US.AAPL",), days) == {"US.AAPL": []}
    cached = cache.get_all(("US.AAPL",), days)
    cache.put(tuple(replace(bar, fetched_at=bar.fetched_at + timedelta(hours=1)) for bar in cached))
    assert cache.get_all(("US.AAPL",), days) == cached
    assert cache.get_all(("US.AAPL",), (days[1],)) == (make_bar(days[1]),)


def test_cache_duplicate_conflict_invalid(tmp_path):
    cache = BarCache(db_path=tmp_path / "bars.sqlite")
    bar = make_bar()
    with pytest.raises(ValueError, match="duplicate"):
        cache.put((bar, bar))
    assert not cache.get_all((bar.symbol,), (bar.et_date,))
    cache.put((bar,))
    with pytest.raises(ValueError, match="conflicting"):
        cache.put((replace(bar, close=102.0),))
    for invalid in (
        replace(bar, timestamp=bar.timestamp - timedelta(hours=1)),
        replace(bar, close=float("inf")),
    ):
        with pytest.raises(ValueError, match="invalid"):
            cache.put((invalid,))


def test_cache_connections_close_and_failed_put_rolls_back(tmp_path, monkeypatch):
    opened = []
    real_connect = sqlite3.connect

    def tracked(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracked)
    cache = BarCache(db_path=tmp_path / "bars.sqlite")
    earlier, later = make_bar(date(2026, 11, 17)), make_bar(date(2026, 11, 18))
    cache.put((later,))
    # The first row is valid and inserted before the conflicting second row raises.
    with pytest.raises(ValueError, match="conflicting"):
        cache.put((earlier, replace(later, close=102.0)))
    assert cache.get_all((earlier.symbol,), (earlier.et_date,)) == ()
    assert cache.get_all((later.symbol,), (later.et_date,)) == (later,)
    cache.put((earlier,))
    assert cache.get_all((earlier.symbol,), (earlier.et_date,)) == (earlier,)
    assert opened
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


@pytest.mark.parametrize(
    "day,hour",
    [
        (date(2026, 3, 6), 14),
        (date(2026, 3, 9), 13),
        (date(2026, 10, 30), 13),
        (date(2026, 11, 2), 14),
    ],
)
def test_dst(day, hour):
    assert make_bar(day).timestamp.hour == hour
    assert make_bar(day).timestamp.minute == 30


def test_holiday_early_close(tmp_path):
    assert sessions_before(date(2026, 11, 27), 1) == (date(2026, 11, 25),)
    bar = make_bar(date(2026, 11, 27))
    cache = BarCache(db_path=tmp_path / "bars.sqlite")
    with pytest.raises(ValueError, match="invalid"):
        cache.put((replace(bar, timestamp=datetime(2026, 11, 27, 19, tzinfo=UTC)),))


def test_empty_panel_schema():
    assert "bar_timestamp" in assemble_panel(())
