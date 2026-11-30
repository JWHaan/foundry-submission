"""Point-in-time universe membership and backtest integrity checks."""

from __future__ import annotations

import csv
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from foundry.core.ids import content_hash
from foundry.domain.symbol import canonical_broker_form

_REQUIRED_COLUMNS = frozenset({"canonical_security_id", "symbol", "effective_from", "effective_to"})


@dataclass(frozen=True, slots=True)
class MembershipInterval:
    canonical_security_id: str
    symbol: str
    effective_from: date
    effective_to: date | None = None
    listing_date: date | None = None
    delisting_date: date | None = None
    sector: str | None = None
    industry: str | None = None

    def __post_init__(self) -> None:
        if not self.canonical_security_id.strip() or not self.symbol.strip():
            raise ValueError("membership security ID and symbol are required")
        if canonical_broker_form(self.symbol) != self.symbol:
            raise ValueError("point-in-time membership supports US.* symbols only")
        if self.effective_to is not None and self.effective_from > self.effective_to:
            raise ValueError("membership interval is inverted")
        if self.listing_date is not None and self.listing_date > self.effective_from:
            raise ValueError("listing date cannot follow membership start")
        if (
            self.delisting_date is not None
            and self.effective_to is not None
            and self.delisting_date < self.effective_to
        ):
            raise ValueError("delisting date cannot precede membership end")

    def active_on(self, trading_date: date) -> bool:
        return self.effective_from <= trading_date and (
            self.effective_to is None or trading_date <= self.effective_to
        )


class PointInTimeUniverse:
    """Resolve historical membership without substituting today's symbols."""

    def __init__(self, intervals: Iterable[MembershipInterval]) -> None:
        resolved = tuple(intervals)
        if not resolved:
            raise ValueError("point-in-time universe requires membership intervals")
        self._intervals = resolved
        self._validate_non_overlapping()

    @property
    def symbols(self) -> tuple[str, ...]:
        """Return every symbol represented by the membership history."""

        return tuple(sorted({interval.symbol for interval in self._intervals}))

    @property
    def content_hash(self) -> str:
        """Return the stable identity of the membership history."""

        records = [
            {
                "canonical_security_id": interval.canonical_security_id,
                "symbol": interval.symbol,
                "effective_from": interval.effective_from.isoformat(),
                "effective_to": (
                    interval.effective_to.isoformat() if interval.effective_to is not None else None
                ),
                "listing_date": (
                    interval.listing_date.isoformat() if interval.listing_date is not None else None
                ),
                "delisting_date": (
                    interval.delisting_date.isoformat()
                    if interval.delisting_date is not None
                    else None
                ),
                "sector": interval.sector,
                "industry": interval.industry,
            }
            for interval in sorted(
                self._intervals,
                key=lambda item: (
                    item.canonical_security_id,
                    item.effective_from,
                    item.symbol,
                ),
            )
        ]
        return content_hash(records)

    def intervals_for(self, symbol: str) -> tuple[MembershipInterval, ...]:
        """Return the membership intervals recorded for one symbol."""

        return tuple(interval for interval in self._intervals if interval.symbol == symbol)

    def members_on(self, trading_date: date) -> tuple[str, ...]:
        symbols = {
            interval.symbol for interval in self._intervals if interval.active_on(trading_date)
        }
        return tuple(sorted(symbols))

    def security_ids_on(self, trading_date: date) -> tuple[str, ...]:
        ids = {
            interval.canonical_security_id
            for interval in self._intervals
            if interval.active_on(trading_date)
        }
        return tuple(sorted(ids))

    def symbols_between(self, start: date, end: date) -> tuple[str, ...]:
        """Return symbols active at least once in an inclusive date range."""

        if start > end:
            raise ValueError("point-in-time membership range is inverted")
        symbols = {
            interval.symbol
            for interval in self._intervals
            if interval.effective_from <= end
            and (interval.effective_to is None or interval.effective_to >= start)
        }
        return tuple(sorted(symbols))

    def active_ranges(self, symbol: str, start: date, end: date) -> tuple[tuple[date, date], ...]:
        """Return inclusive fetch ranges clipped to actual membership intervals."""

        if start > end:
            raise ValueError("point-in-time membership range is inverted")
        ranges = [
            (
                max(start, interval.effective_from),
                min(end, interval.effective_to or end),
            )
            for interval in self._intervals
            if interval.symbol == symbol
            and interval.effective_from <= end
            and (interval.effective_to is None or interval.effective_to >= start)
        ]
        return tuple(sorted(ranges))

    def validate_symbols(self, trading_date: date, symbols: Iterable[str]) -> None:
        expected = set(self.members_on(trading_date))
        actual = {str(symbol) for symbol in symbols}
        unknown = sorted(actual - expected)
        if unknown:
            raise ValueError(
                f"point-in-time universe contains symbols not active on {trading_date}: {unknown}"
            )

    def _validate_non_overlapping(self) -> None:
        checks: tuple[tuple[str, Callable[[MembershipInterval], str]], ...] = (
            ("security ID", lambda interval: interval.canonical_security_id),
            ("symbol", lambda interval: interval.symbol),
        )
        for label, key in checks:
            grouped: dict[str, list[MembershipInterval]] = {}
            for interval in self._intervals:
                grouped.setdefault(key(interval), []).append(interval)
            for value, intervals in grouped.items():
                self._validate_group(label, value, intervals)

    @staticmethod
    def _validate_group(
        label: str,
        value: str,
        intervals: list[MembershipInterval],
    ) -> None:
        ordered = sorted(intervals, key=lambda item: item.effective_from)
        for index in range(1, len(ordered)):
            prior = ordered[index - 1]
            current = ordered[index]
            if prior.effective_to is None or current.effective_from <= prior.effective_to:
                raise ValueError(f"overlapping membership intervals for {label} {value}")


def load_membership_csv(path: str | Path) -> PointInTimeUniverse:
    """Load a versioned membership interval CSV and validate its topology."""

    membership_path = Path(path)
    if not membership_path.exists():
        raise FileNotFoundError(f"point-in-time membership dataset not found: {membership_path}")
    with membership_path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        columns = frozenset(reader.fieldnames or ())
        missing = sorted(_REQUIRED_COLUMNS - columns)
        if missing:
            raise ValueError(
                f"point-in-time membership dataset is missing columns: {', '.join(missing)}"
            )
        intervals: list[MembershipInterval] = []
        for row_number, row in enumerate(reader, start=2):
            try:
                intervals.append(
                    MembershipInterval(
                        canonical_security_id=str(row["canonical_security_id"] or "").strip(),
                        symbol=str(row["symbol"] or "").strip(),
                        effective_from=date.fromisoformat(str(row["effective_from"]).strip()),
                        effective_to=_optional_date(row.get("effective_to")),
                        listing_date=_optional_date(row.get("listing_date")),
                        delisting_date=_optional_date(row.get("delisting_date")),
                        sector=_optional_text(row.get("sector")),
                        industry=_optional_text(row.get("industry")),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"invalid membership row {row_number} in {membership_path}: {exc}"
                ) from exc
    return PointInTimeUniverse(intervals)


def _optional_date(value: str | None) -> date | None:
    text = str(value or "").strip()
    return date.fromisoformat(text) if text else None


def _optional_text(value: str | None) -> str | None:
    text = str(value or "").strip()
    return text or None


__all__ = ["MembershipInterval", "PointInTimeUniverse", "load_membership_csv"]
