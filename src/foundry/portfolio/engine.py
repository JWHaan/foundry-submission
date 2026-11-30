"""Deterministic target scaling and vetoes without weight reallocation."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from pydantic import ValidationError

from foundry.artifacts.contracts import PmDecision
from foundry.artifacts.records import PlanApplied, SignalBook, SignalTarget
from foundry.artifacts.types import Ruling
from foundry.core.enums import OrderSide
from foundry.ops.cycle import CycleStop

#: The only gross scales the PM may emit (contracts.PmDecision.gross_scale).
_ALLOWED_SCALES: tuple[float, ...] = (1.0, 0.5, 0.0)


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetBook:
    """Symbol-sorted targets after vetoes and scale."""

    targets: tuple[SignalTarget, ...]
    applied: PlanApplied

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", tuple(self.targets))


def _stop(detail: str) -> CycleStop:
    return CycleStop("data_quality", detail)


def _is_real(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _finite(value: Any, name: str) -> float:
    if not _is_real(value) or not math.isfinite(value):
        raise _stop(f"{name} must be a finite number")
    return float(value)


def _validated_pm(pm: Any) -> PmDecision:
    if not isinstance(pm, PmDecision):
        raise _stop("pm decision must be a PmDecision")
    scale = pm.gross_scale
    if not isinstance(scale, float) or scale not in _ALLOWED_SCALES:
        raise _stop("pm gross_scale must be exactly 1.0, 0.5 or 0.0")
    if not isinstance(pm.pause, bool):
        raise _stop("pm pause must be a bool")
    try:
        # Re-run the contract validators on the actual values (model_copy skips them).
        return PmDecision.model_validate(pm.model_dump(mode="python"))
    except (ValidationError, TypeError, ValueError, AttributeError) as exc:
        raise _stop(f"pm decision failed validation: {exc}") from exc


def _validated_book(book: Any) -> tuple[SignalTarget, ...]:
    if not isinstance(book, SignalBook):
        raise _stop("signal book must be a SignalBook")
    if not isinstance(book.rebalance_due, bool):
        raise _stop("signal book rebalance_due must be a bool")
    if not isinstance(book.targets, Iterable):
        raise _stop("signal book targets must be a sequence")
    targets = tuple(book.targets)
    seen: set[str] = set()
    for target in targets:
        if not isinstance(target, SignalTarget):
            raise _stop("signal book target must be a SignalTarget")
        symbol = target.symbol
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            raise _stop("signal target symbol must be a non-empty, unpadded string")
        if symbol in seen:
            raise _stop(f"duplicate target symbol {symbol}")
        seen.add(symbol)
        if not isinstance(target.side, OrderSide):
            raise _stop(f"{symbol}: side must be an OrderSide")
        if not _is_real(target.rank) or isinstance(target.rank, float) or target.rank < 1:
            raise _stop(f"{symbol}: rank must be a positive integer")
        _finite(target.signal_value, f"{symbol}: signal_value")
        _finite(target.target_qty, f"{symbol}: target_qty")
        _finite(target.current_qty, f"{symbol}: current_qty")
        if _finite(target.reference_price, f"{symbol}: reference_price") <= 0:
            raise _stop(f"{symbol}: reference_price must be positive")
    return targets


def target_book(book: SignalBook, pm: PmDecision) -> TargetBook:
    """Scale toward zero without reallocation; the planner separately enforces pause."""

    decision = _validated_pm(pm)
    targets = _validated_book(book)
    scale = float(decision.gross_scale)

    book_symbols = {t.symbol for t in targets}
    accepted = {r.symbol for r in decision.veto_rulings if r.ruling is Ruling.ACCEPT}
    vetoed = accepted & book_symbols

    scaled: list[SignalTarget] = []
    for target in targets:
        qty = 0 if target.symbol in vetoed else int(target.target_qty * scale)
        scaled.append(replace(target, target_qty=float(qty)))
    scaled.sort(key=lambda t: t.symbol)

    applied = PlanApplied(
        gross_scale=scale,
        pause=decision.pause,
        accepted_vetoes=tuple(sorted(vetoed)),
        net_rebalance_scale=1.0,
    )
    return TargetBook(targets=tuple(scaled), applied=applied)


__all__ = ["TargetBook", "target_book"]
