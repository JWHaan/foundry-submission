from __future__ import annotations

import csv
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, runtime_checkable
from zoneinfo import ZoneInfo

import httpx

from foundry.domain.risk import COMPETITION_MIN_MARKET_CAP, COMPETITION_MIN_PRICE
from foundry.domain.symbol import CanonicalSymbol, canonical_broker_form


@dataclass(frozen=True, slots=True, kw_only=True)
class MembershipOverride:
    symbol: str
    action: str
    effective_date: date
    source_note: str

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or canonical_broker_form(self.symbol) is None:
            raise ValueError("symbol must be US-listed (US.*)")
        if self.action not in ("add", "remove"):
            raise ValueError("action must be 'add' or 'remove'")
        if type(self.effective_date) is not date:
            raise ValueError("effective_date must be a date")
        if not isinstance(self.source_note, str) or not self.source_note.strip():
            raise ValueError("source_note is required")


class OverrideConflict(ValueError):
    pass


def load_overrides_csv(path: str | Path) -> tuple[MembershipOverride, ...]:
    expected = ("symbol", "action", "effective_date", "source_note")
    result = []
    with Path(path).open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) != expected:
            raise ValueError("membership overrides CSV header mismatch")
        for number, row in enumerate(reader, 2):
            if None in row:
                raise ValueError(f"row {number}: extra fields")
            for field in expected:
                if not isinstance(row[field], str) or not row[field].strip():
                    raise ValueError(f"row {number}: {field} is required")
            try:
                effective_date = date.fromisoformat(row["effective_date"].strip())
            except ValueError as exc:
                raise ValueError(f"row {number}: invalid effective_date") from exc
            result.append(
                MembershipOverride(
                    symbol=row["symbol"].strip(),
                    action=row["action"].strip(),
                    effective_date=effective_date,
                    source_note=row["source_note"].strip(),
                )
            )
    _check_override_conflicts(tuple(result))
    return tuple(sorted(result, key=lambda item: (item.symbol, item.effective_date)))


def _check_override_conflicts(overrides: tuple[MembershipOverride, ...]) -> None:
    keys = [(item.symbol, item.effective_date) for item in overrides]
    if len(keys) != len(set(keys)):
        raise OverrideConflict("duplicate override for symbol and effective date")


def apply_membership_overrides(
    base_members: tuple[str, ...],
    overrides: tuple[MembershipOverride, ...],
    as_of: date,
) -> tuple[str, ...]:
    _check_override_conflicts(overrides)
    members = set(base_members)
    for item in sorted(overrides, key=lambda item: (item.effective_date, item.symbol)):
        if item.effective_date <= as_of:
            if item.action == "add":
                members.add(item.symbol)
            else:
                members.discard(item.symbol)
    return tuple(sorted(members))


def _positive_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class YahooMarketCapResult:
    market_caps: Mapping[str, float]
    us_listed: frozenset[str]
    retrieved_at: datetime
    source: str = "yahoo_quote"

    def __post_init__(self) -> None:
        if self.retrieved_at.tzinfo is None or self.retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        object.__setattr__(self, "market_caps", MappingProxyType(dict(self.market_caps)))
        object.__setattr__(self, "us_listed", frozenset(self.us_listed))


@runtime_checkable
class MarketCapSource(Protocol):
    def market_caps_and_listings(
        self,
        symbols: tuple[str, ...],
        as_of: date,
    ) -> YahooMarketCapResult: ...


class MarketCapFetchError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


class MoomooMarketCapSource:
    """Market caps and US listing from Moomoo quote snapshots (``quote_market_snapshot``).

    Replaces Yahoo's quote endpoint, which now denies unauthenticated access. Moomoo is
    the competition's own data source. ``total_market_val`` is the market cap; a symbol
    counts as US-listed when Moomoo returns a ``NORMAL``, unsuspended snapshot for its
    ``US.`` code. Missing rows are simply absent, so the
    symbol is excluded as ``market_cap_unavailable`` rather than guessed.
    """

    batch = 400

    def __init__(self, session: object, clock: Callable[[], datetime] = _now) -> None:
        self.session = session
        self.clock = clock

    def market_caps_and_listings(
        self, symbols: tuple[str, ...], as_of: date, client: object | None = None
    ) -> YahooMarketCapResult:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise MarketCapFetchError("retrieval clock must be timezone-aware")
        if as_of != now.astimezone(ZoneInfo("America/New_York")).date():
            raise MarketCapFetchError("snapshots are current-only, not historical market caps")
        if len(set(symbols)) != len(symbols):
            raise ValueError("duplicate symbols")
        for symbol in symbols:
            if canonical_broker_form(symbol) is None:
                raise ValueError("expected canonical US.* symbol")
        caps: dict[str, float] = {}
        listings: set[str] = set()
        ordered = sorted(symbols)
        for offset in range(0, len(ordered), self.batch):
            batch = ordered[offset : offset + self.batch]
            try:
                body = self.session.call("quote_market_snapshot", {"code_list": batch})  # type: ignore[attr-defined]
            except Exception as exc:
                raise MarketCapFetchError(f"Moomoo snapshot failed: {exc}") from exc
            if not isinstance(body, dict) or body.get("ret_code") != 0:
                raise MarketCapFetchError(f"Moomoo snapshot error: {body!r:.200}")
            rows = (body.get("data") or {}).get("snapshot_list")
            if not isinstance(rows, list):
                raise MarketCapFetchError("malformed Moomoo snapshot response")
            for row in rows:
                code = row.get("code") if isinstance(row, dict) else None
                if code not in batch:
                    raise MarketCapFetchError(f"unexpected snapshot code {code!r}")
                cap = row.get("total_market_val")
                if _positive_number(cap):
                    caps[code] = float(cap)
                # ``equity_valid`` is false for REITs (AMT, ARE, ...), so it is not a listing
                # test: a normal, unsuspended ``US.`` snapshot is.
                if row.get("sec_status") == "NORMAL" and not row.get("suspension"):
                    listings.add(code)
        return YahooMarketCapResult(
            market_caps=caps,
            us_listed=frozenset(listings),
            retrieved_at=self.clock(),
            source="moomoo_snapshot",
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class YahooMarketCapSource:
    base_url: str = "https://query1.finance.yahoo.com/v7/finance/quote"
    timeout: float = 10.0
    max_retries: int = 3
    pacing_seconds: float = 1.5
    clock: Callable[[], datetime] = _now
    sleep: Callable[[float], None] = time.sleep

    @staticmethod
    def _convert_symbol_to_yahoo(symbol: str) -> str:
        if canonical_broker_form(symbol) is None:
            raise ValueError("expected canonical US.* symbol")
        return CanonicalSymbol.parse(symbol).yahoo

    @staticmethod
    def _convert_symbol_from_yahoo(symbol: str) -> str:
        return CanonicalSymbol.parse(f"US.{symbol}").broker

    def market_caps_and_listings(
        self,
        symbols: tuple[str, ...],
        as_of: date,
        client: httpx.Client | None = None,
    ) -> YahooMarketCapResult:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise MarketCapFetchError("retrieval clock must be timezone-aware")
        if as_of != now.astimezone(ZoneInfo("America/New_York")).date():
            raise MarketCapFetchError("Yahoo quotes are current-only, not historical market caps")
        if self.max_retries < 1 or self.pacing_seconds < 0 or self.timeout <= 0:
            raise ValueError("invalid Yahoo request settings")
        mapping = {self._convert_symbol_to_yahoo(symbol): symbol for symbol in symbols}
        if len(mapping) != len(symbols):
            raise ValueError("duplicate or ambiguous symbols")
        caps: dict[str, float] = {}
        listings: set[str] = set()
        own_client = client is None
        http = client or httpx.Client(timeout=self.timeout, headers={"User-Agent": "Mozilla/5.0"})
        try:
            tickers = sorted(mapping)
            for offset in range(0, len(tickers), 100):
                batch = tickers[offset : offset + 100]
                params = {"symbols": ",".join(batch)}
                for attempt in range(self.max_retries):
                    self.sleep(self.pacing_seconds)
                    try:
                        response = http.get(self.base_url, params=params, timeout=self.timeout)
                        response.raise_for_status()
                        data = response.json()
                        break
                    except (httpx.HTTPError, ValueError) as exc:
                        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {
                            401,
                            403,
                        }:
                            raise MarketCapFetchError("Yahoo quote access denied") from exc
                        if attempt + 1 == self.max_retries:
                            raise MarketCapFetchError("Yahoo quote fetch failed") from exc
                if not isinstance(data, dict) or not isinstance(data.get("quoteResponse"), dict):
                    raise MarketCapFetchError("malformed Yahoo quote response")
                payload = data["quoteResponse"]
                if payload.get("error") is not None:
                    raise MarketCapFetchError(f"Yahoo API error: {payload['error']}")
                if not isinstance(payload.get("result"), list):
                    raise MarketCapFetchError("missing Yahoo quote results")
                seen = set()
                for item in payload["result"]:
                    if not isinstance(item, dict) or not isinstance(item.get("symbol"), str):
                        raise MarketCapFetchError("malformed Yahoo quote entry")
                    ticker = item["symbol"]
                    if ticker not in batch or ticker in seen:
                        raise MarketCapFetchError("unexpected or duplicate Yahoo quote symbol")
                    seen.add(ticker)
                    symbol = mapping[ticker]
                    cap = item.get("marketCap")
                    if _positive_number(cap):
                        caps[symbol] = float(cap)
                    if (
                        item.get("quoteType") == "EQUITY"
                        and item.get("currency") == "USD"
                        and item.get("exchange")
                        in {"NYQ", "NMS", "NGM", "NCM", "ASE", "PCX", "BTS"}
                    ):
                        listings.add(symbol)
            return YahooMarketCapResult(
                market_caps=caps,
                us_listed=frozenset(listings),
                retrieved_at=self.clock(),
            )
        finally:
            if own_client:
                http.close()


@dataclass(frozen=True, slots=True, kw_only=True)
class EligibilityResult:
    eligible: frozenset[str]
    excluded_low_price: frozenset[str]
    excluded_low_cap: frozenset[str]
    excluded_non_us: frozenset[str]
    excluded_missing_cap: frozenset[str]
    excluded_missing_price: frozenset[str]


def filter_eligible(
    members: tuple[str, ...],
    prices: Mapping[str, float],
    market_caps: Mapping[str, float],
    us_listed: frozenset[str],
    min_price: float = COMPETITION_MIN_PRICE,
    min_cap: float = COMPETITION_MIN_MARKET_CAP,
) -> EligibilityResult:
    if (
        not _positive_number(min_price)
        or min_price < COMPETITION_MIN_PRICE
        or not _positive_number(min_cap)
        or min_cap < COMPETITION_MIN_MARKET_CAP
    ):
        raise ValueError("eligibility thresholds cannot weaken competition floors")
    low_price, low_cap, non_us, missing_cap, missing_price = (set() for _ in range(5))
    for symbol in members:
        if symbol not in us_listed:
            non_us.add(symbol)
        price, cap = prices.get(symbol), market_caps.get(symbol)
        if not _positive_number(price):
            missing_price.add(symbol)
        elif price < min_price:
            low_price.add(symbol)
        if not _positive_number(cap):
            missing_cap.add(symbol)
        elif cap < min_cap:
            low_cap.add(symbol)
    excluded = low_price | low_cap | non_us | missing_cap | missing_price
    return EligibilityResult(
        eligible=frozenset(set(members) - excluded),
        excluded_low_price=frozenset(low_price),
        excluded_low_cap=frozenset(low_cap),
        excluded_non_us=frozenset(non_us),
        excluded_missing_cap=frozenset(missing_cap),
        excluded_missing_price=frozenset(missing_price),
    )
