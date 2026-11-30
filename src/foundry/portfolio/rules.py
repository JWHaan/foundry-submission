"""Pure day-mode, order-size and projected-position rules."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from typing import Any, NoReturn

from foundry.core.config import Settings
from foundry.core.enums import OrderSide
from foundry.domain.order import BrokerPosition, OrderIntent
from foundry.ops.cycle import CycleStop

#: Share granularity for fractional holdings; whole shares whenever both ends are whole.
FRACTIONAL_SLICE_STEP = 1e-6


class DayMode(StrEnum):
    """What the planner may order on a session."""

    REBALANCE = "rebalance"
    HOLD = "hold"
    REDUCE_ONLY = "reduce_only"


@dataclass(frozen=True, slots=True, kw_only=True)
class SliceRecord:
    """An oversized reduction: requested versus emitted quantity (zero when unplaceable)."""

    symbol: str
    requested_qty: float
    emitted_qty: float
    reference_price: float


@dataclass(frozen=True, slots=True, kw_only=True)
class DroppedIntent:
    """A candidate that did not reach the plan, and why."""

    symbol: str
    quantity: float
    reference_price: float
    reason: str


def _fail(detail: str) -> NoReturn:
    raise CycleStop("data_quality", detail)


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def day_mode(
    *, rebalance_due: bool, session: date, forced_reduce_only_sessions: Iterable[str]
) -> DayMode:
    """Mode for ``session``: configured forced reduce-only sessions, else rebalance or hold."""

    if session.isoformat() in frozenset(forced_reduce_only_sessions):
        return DayMode.REDUCE_ONLY
    return DayMode.REBALANCE if rebalance_due else DayMode.HOLD


def _check_settings(settings: Settings) -> None:
    minimum = settings.execution.min_order_notional
    maximum = settings.risk.max_single_order_notional
    if not math.isfinite(minimum) or minimum < 0:
        _fail("execution.min_order_notional must be finite and non-negative")
    if not math.isfinite(maximum) or maximum <= 0:
        _fail("risk.max_single_order_notional must be finite and positive")
    if settings.risk.max_positions < 0:
        _fail("risk.max_positions must be non-negative")
    if settings.risk.max_orders_per_day < 0:
        _fail("risk.max_orders_per_day must be non-negative")


def _check_candidate(intent: OrderIntent) -> None:
    """Raise unless ``intent`` is a well-formed, self-consistent order."""

    if not isinstance(intent, OrderIntent):
        _fail(f"candidate is not an OrderIntent: {type(intent).__name__}")
    symbol = intent.symbol
    values = {
        "target_qty": intent.target_qty,
        "current_qty": intent.current_qty,
        "delta_qty": intent.delta_qty,
        "reference_price": intent.reference_price,
    }
    for name, value in values.items():
        if not math.isfinite(value):
            _fail(f"{symbol}: {name} is not finite")
    if intent.reference_price <= 0:
        _fail(f"{symbol}: reference_price must be positive")
    if not intent.delta_is_consistent:
        _fail(f"{symbol}: delta_qty disagrees with target_qty - current_qty")
    if intent.delta_qty == 0:
        _fail(f"{symbol}: zero-delta intent")
    expected = OrderSide.BUY if intent.delta_qty > 0 else OrderSide.SELL
    if not isinstance(intent.side, OrderSide) or intent.side is not expected:
        _fail(f"{symbol}: side {intent.side!r} is inconsistent with delta_qty")


def _is_exit(intent: OrderIntent) -> bool:
    """A full close: target flat, position currently held."""

    return intent.target_qty == 0 and intent.current_qty != 0


def _position_quantities(positions: Iterable[BrokerPosition]) -> dict[str, float]:
    """Quantities by symbol; flat rows need no usable mark, held rows do."""

    quantities: dict[str, float] = {}
    seen: set[str] = set()
    for position in positions:
        if not isinstance(position, BrokerPosition):
            _fail(f"position is not a BrokerPosition: {type(position).__name__}")
        symbol = position.symbol
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            _fail("broker position symbol must be a non-empty, unpadded string")
        if symbol in seen:
            _fail(f"duplicate broker position symbol: {symbol}")
        seen.add(symbol)
        if not _is_finite_number(position.quantity):
            _fail(f"{symbol}: broker quantity is not finite")
        if position.quantity == 0:
            quantities[symbol] = 0.0
            continue
        if not _is_finite_number(position.market_price) or position.market_price <= 0:
            _fail(f"{symbol}: broker market price must be finite and positive")
        quantities[symbol] = position.quantity
    return quantities


def validate_candidates(intents: Sequence[OrderIntent], settings: Settings) -> None:
    """Validate before filtering; oversized reductions proceed to capped sizing."""

    _check_settings(settings)
    maximum = settings.risk.max_single_order_notional
    seen: set[str] = set()
    for intent in intents:
        _check_candidate(intent)
        if intent.symbol in seen:
            _fail(f"duplicate intent symbol: {intent.symbol}")
        seen.add(intent.symbol)
        if intent.notional > maximum and not (intent.is_reduce_only or _is_exit(intent)):
            _fail(f"{intent.symbol}: notional {intent.notional:.2f} exceeds maximum {maximum:.2f}")


def filter_mode(
    intents: Sequence[OrderIntent], mode: DayMode
) -> tuple[tuple[OrderIntent, ...], tuple[str, ...]]:
    """Return kept intents in input order and dropped symbols in sorted order."""

    if not isinstance(mode, DayMode):
        _fail(f"unknown day mode: {mode!r}")
    for intent in intents:
        _check_candidate(intent)
    if mode is DayMode.REBALANCE:
        return tuple(intents), ()
    kept: list[OrderIntent] = []
    dropped: list[str] = []
    for intent in intents:
        if intent.is_reduce_only:
            kept.append(intent)
        else:
            dropped.append(intent.symbol)
    return tuple(kept), tuple(sorted(dropped))


def filter_entries(
    intents: Sequence[OrderIntent],
) -> tuple[tuple[OrderIntent, ...], tuple[str, ...]]:
    """Drop every intent that would open a symbol broker truth holds flat.

    Held names keep their exits and resizes; only ``current_qty == 0`` is an entry.
    Returns kept intents in input order and dropped symbols in sorted order.
    """

    kept: list[OrderIntent] = []
    dropped: list[str] = []
    for intent in intents:
        _check_candidate(intent)
        if intent.current_qty == 0:
            dropped.append(intent.symbol)
        else:
            kept.append(intent)
    return tuple(kept), tuple(sorted(dropped))


def _slice_step(current: float, target: float) -> float:
    whole = float(current).is_integer() and float(target).is_integer()
    return 1.0 if whole else FRACTIONAL_SLICE_STEP


def _capped_reduction(intent: OrderIntent, maximum: float) -> OrderIntent | None:
    """Largest same-side reduction on the share grid whose notional fits ``maximum``."""

    step = _slice_step(intent.current_qty, intent.target_qty)
    sign = 1.0 if intent.current_qty > 0 else -1.0
    qty = math.floor(maximum / intent.reference_price / step + 1e-9) * step
    # One lower grid point absorbs boundary roundoff without an unbounded float-decrement loop.
    for _ in range(2):
        if qty <= 0:
            break
        target = intent.current_qty - sign * qty
        candidate = replace(
            intent,
            target_qty=target,
            delta_qty=target - intent.current_qty,
            side=OrderSide.BUY if target - intent.current_qty > 0 else OrderSide.SELL,
        )
        if (
            candidate.is_reduce_only
            and abs(target) >= abs(intent.target_qty)
            and candidate.notional <= maximum
        ):
            return candidate
        qty -= step
    return None


def slice_reductions(
    intents: Sequence[OrderIntent], settings: Settings
) -> tuple[tuple[OrderIntent, ...], tuple[SliceRecord, ...]]:
    """Cap each oversized reduction to one permitted slice; unplaceable ones are dropped."""

    _check_settings(settings)
    maximum = settings.risk.max_single_order_notional
    kept: list[OrderIntent] = []
    records: list[SliceRecord] = []
    for intent in intents:
        _check_candidate(intent)
        if intent.notional <= maximum or not (intent.is_reduce_only or _is_exit(intent)):
            kept.append(intent)
            continue
        emitted = _capped_reduction(intent, maximum)
        records.append(
            SliceRecord(
                symbol=intent.symbol,
                requested_qty=intent.quantity,
                emitted_qty=emitted.quantity if emitted is not None else 0.0,
                reference_price=intent.reference_price,
            )
        )
        if emitted is not None:
            kept.append(emitted)
    return tuple(kept), tuple(sorted(records, key=lambda r: r.symbol))


def apply_size_rules(
    intents: Sequence[OrderIntent], settings: Settings
) -> tuple[tuple[OrderIntent, ...], tuple[str, ...]]:
    """Cap reductions, then apply the minimum except to full exits."""

    sized, _ = slice_reductions(intents, settings)
    minimum = settings.execution.min_order_notional
    maximum = settings.risk.max_single_order_notional
    kept: list[OrderIntent] = []
    below: list[str] = []
    for intent in sized:
        _check_candidate(intent)
        if intent.notional > maximum:
            _fail(f"{intent.symbol}: notional {intent.notional:.2f} exceeds maximum {maximum:.2f}")
        if _is_exit(intent) or intent.notional >= minimum:
            kept.append(intent)
        else:
            below.append(intent.symbol)
    return tuple(kept), tuple(sorted(below))


def validate_limits(
    intents: Sequence[OrderIntent],
    positions: Sequence[BrokerPosition],
    settings: Settings,
) -> None:
    """Project only retained intents so filtered holdings still count toward the cap."""

    _check_settings(settings)
    held = _position_quantities(positions)
    seen: set[str] = set()
    for intent in intents:
        _check_candidate(intent)
        if intent.symbol in seen:
            _fail(f"duplicate intent symbol: {intent.symbol}")
        seen.add(intent.symbol)
        if intent.current_qty != held.get(intent.symbol, 0.0):
            _fail(f"{intent.symbol}: current_qty disagrees with broker position")

    if len(intents) > settings.risk.max_orders_per_day:
        _fail(f"{len(intents)} orders exceed max_orders_per_day {settings.risk.max_orders_per_day}")

    projected = dict(held)
    for intent in intents:
        projected[intent.symbol] = intent.target_qty
    open_positions = sum(1 for quantity in projected.values() if quantity != 0)
    if open_positions > settings.risk.max_positions:
        _fail(
            f"{open_positions} projected positions exceed max_positions "
            f"{settings.risk.max_positions}"
        )
