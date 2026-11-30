"""Compact per-name and market-regime facts from Moomoo quote snapshots.

This module is context for the Researcher, PM and Risk Auditor seats only. It
turns ``quote_market_snapshot`` rows into small, deterministic facts and flags
that those seats can read when reviewing a plan. It enforces nothing: no order,
sizing, or risk limit depends on its output. It performs no network access and
no I/O, and every unavailable input is reported as None rather than raising.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from typing import Any

REGIME_SYMBOLS: tuple[str, ...] = ("US.SPY", "US.QQQ", "US.IWM", "US..VIX")

_US_PREFIX = "US."
_GAP_BREADTH_PCT = 2.0
_VIX_STRESS_LEVEL = 25.0
_INDEX_DROP_STRESS_PCT = -1.5
_BREADTH_STRESS_SHARE = 0.25


@dataclass(frozen=True)
class FlagThresholds:
    """Cut-offs for the flags emitted by ``name_facts``."""

    gap_pct: float = 3.0
    ret_5d_pct: float = 10.0
    ret_20d_pct: float = 20.0
    volume_ratio: float = 2.5


DEFAULT_THRESHOLDS = FlagThresholds()


@dataclass(frozen=True, slots=True)
class NameFacts:
    """Review context for one name. Numbers are percent unless named otherwise."""

    symbol: str
    last: float | None
    prev_close: float | None
    gap_pct: float | None
    premarket_pct: float | None
    ret_5d_pct: float | None
    ret_20d_pct: float | None
    volume_ratio: float | None
    off_52w_high_pct: float | None
    status: str
    flags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a plain dict with None-valued fields omitted and flags as a list."""
        out: dict[str, Any] = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if value is None:
                continue
            out[field.name] = list(value) if field.name == "flags" else value
        return out


def _finite(value: Any) -> float | None:
    """Return value as a finite float, or None for missing, boolean, or non-numeric input."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _positive(value: Any) -> float | None:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _nonzero(value: Any) -> float | None:
    number = _finite(value)
    return number if number is not None and number != 0 else None


def _pct_change(value: float | None, base: float | None) -> float | None:
    """Percent change of value against a positive base, or None if not computable."""
    if value is None or base is None or base <= 0:
        return None
    result = round((value / base - 1.0) * 100.0, 9)  # trims float noise at thresholds
    return result if math.isfinite(result) else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _bare_symbol(code: str) -> str:
    """Strip one leading "US." prefix, e.g. "US.BF.B" -> "BF.B"."""
    return code[len(_US_PREFIX) :] if code.startswith(_US_PREFIX) else code


def _row_symbol(row: Mapping[str, Any]) -> str | None:
    code = row.get("code")
    if not isinstance(code, str) or not code.strip():
        return None
    symbol = _bare_symbol(code.strip())
    return symbol or None


def name_facts(
    row: Mapping[str, Any],
    *,
    reference_price: float | None = None,
    thresholds: FlagThresholds = DEFAULT_THRESHOLDS,
) -> NameFacts | None:
    """Build facts for one snapshot row.

    The compared price is ``pre_price`` while the regular session has not traded
    (``last_price`` still equals ``prev_close_price``: the pre-open seats), else
    ``last_price`` (after the open a snapshot keeps a stale ``pre_price``). The
    gap is measured against ``reference_price`` when it is given and positive,
    otherwise against ``prev_close_price``. Returns None if the row has no usable
    ``code``.
    """
    symbol = _row_symbol(row)
    if symbol is None:
        return None

    pre = _positive(row.get("pre_price"))
    last = _positive(row.get("last_price"))
    prev = _positive(row.get("prev_close_price"))
    regular_traded = last is not None and (prev is None or abs(last - prev) > 1e-9)
    price = last if regular_traded or pre is None else pre
    reference = _positive(reference_price)
    base = reference if reference is not None else prev

    gap = _pct_change(price, base)
    premarket = _nonzero(row.get("pre_change_rate"))
    ret_5d = _pct_change(last, _positive(row.get("close_price_5day")))
    ret_20d = _pct_change(last, _positive(row.get("close_price_20day")))
    off_high = _pct_change(last, _positive(row.get("highest52weeks_price")))
    volume_ratio = _positive(row.get("volume_ratio"))

    suspended = row.get("suspension") is True
    sec_raw = row.get("sec_status")
    sec_text = sec_raw.strip() if isinstance(sec_raw, str) and sec_raw.strip() else None
    if suspended:
        status = "SUSPENDED"
    elif sec_text is not None:
        status = sec_text
    else:
        status = "UNKNOWN"
    halted = suspended or (sec_text is not None and sec_text != "NORMAL")

    flags: set[str] = set()
    if gap is not None and abs(gap) >= thresholds.gap_pct:
        flags.add("gap")
    if ret_5d is not None and abs(ret_5d) >= thresholds.ret_5d_pct:
        flags.add("move_5d")
    if ret_20d is not None and abs(ret_20d) >= thresholds.ret_20d_pct:
        flags.add("move_20d")
    if volume_ratio is not None and volume_ratio >= thresholds.volume_ratio:
        flags.add("volume")
    if halted:
        flags.add("halted")
    if last is None and pre is None:
        flags.add("no_quote")

    return NameFacts(
        symbol=symbol,
        last=_round(last),
        prev_close=_round(prev),
        gap_pct=_round(gap),
        premarket_pct=_round(premarket),
        ret_5d_pct=_round(ret_5d),
        ret_20d_pct=_round(ret_20d),
        volume_ratio=_round(volume_ratio),
        off_52w_high_pct=_round(off_high),
        status=status,
        flags=tuple(sorted(flags)),
    )


def book_facts(
    rows: Iterable[Mapping[str, Any]],
    scope: Iterable[str],
    *,
    reference_prices: Mapping[str, float] | None = None,
    thresholds: FlagThresholds = DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    """Facts for the scoped symbols only, matched by bare symbol.

    Scope entries are bare symbols such as "AAPL" or "BF.B". When a symbol
    appears in several rows, the first row wins. ``reference_prices`` is keyed
    by bare symbol.
    """
    wanted = {_bare_symbol(s.strip()) for s in scope if isinstance(s, str) and s.strip()}
    prices = reference_prices or {}
    found: dict[str, NameFacts] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        symbol = _row_symbol(row)
        if symbol is None or symbol not in wanted or symbol in found:
            continue
        facts = name_facts(row, reference_price=prices.get(symbol), thresholds=thresholds)
        if facts is not None:
            found[symbol] = facts

    return {
        "names": {symbol: found[symbol].to_dict() for symbol in sorted(found)},
        "flagged": sorted(symbol for symbol, facts in found.items() if facts.flags),
        "missing": sorted(wanted - found.keys()),
        "thresholds": asdict(thresholds),
    }


def market_regime(
    rows: Iterable[Mapping[str, Any]],
    book: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarise index moves and, when ``book`` is given, name breadth and stress.

    Index keys drop the "US." prefix and any leading ".", so "US..VIX" is "VIX".
    The ``breadth`` key is present only when ``book`` is given.
    """
    indices: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        code = row.get("code")
        if not isinstance(code, str) or code not in REGIME_SYMBOLS:
            continue
        key = _bare_symbol(code).lstrip(".")
        if key in indices:
            continue
        last = _positive(row.get("last_price"))
        prev = _positive(row.get("prev_close_price"))
        entry = {
            "last": _round(last),
            "change_pct": _round(_pct_change(last, prev)),
            "premarket_pct": _round(_nonzero(row.get("pre_change_rate"))),
        }
        indices[key] = {name: value for name, value in entry.items() if value is not None}

    vix_last = indices.get("VIX", {}).get("last")
    spy = indices.get("SPY", {})
    spy_move = spy.get("change_pct")
    if spy_move is None:
        spy_move = spy.get("premarket_pct")

    result: dict[str, Any] = {"indices": indices}
    stress = False
    if vix_last is not None and vix_last >= _VIX_STRESS_LEVEL:
        stress = True
    if spy_move is not None and spy_move <= _INDEX_DROP_STRESS_PCT:
        stress = True

    if book is not None:
        names = book.get("names") or {}
        gaps: list[float] = []
        for facts in names.values():
            gap = facts.get("gap_pct") if isinstance(facts, Mapping) else None
            if isinstance(gap, float):
                gaps.append(gap)
        count = len(names)
        down = sum(1 for gap in gaps if gap <= -_GAP_BREADTH_PCT)
        breadth: dict[str, Any] = {
            "names": count,
            "down_2pct": down,
            "up_2pct": sum(1 for gap in gaps if gap >= _GAP_BREADTH_PCT),
            "flagged": len(book.get("flagged") or []),
        }
        result["breadth"] = breadth
        if count > 0 and down >= _BREADTH_STRESS_SHARE * count:
            stress = True

    result["stress"] = stress
    return result
