"""S4 order planner: PM policy, day mode, size and cap rules into deterministic intents."""

from __future__ import annotations

import math
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, time
from typing import Any

from foundry.artifacts.contracts import PmDecision
from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import OrderPlan, SignalBook, record_to_json
from foundry.artifacts.types import ArtifactType
from foundry.core.config import Settings
from foundry.core.enums import OrderSide
from foundry.core.ids import content_hash
from foundry.domain.order import (
    BrokerPosition,
    OrderIntent,
    deterministic_intent_id,
)
from foundry.ops.cycle import CycleStop
from foundry.ops.interfaces import Clock
from foundry.portfolio.engine import target_book
from foundry.portfolio.rules import (
    DayMode,
    DroppedIntent,
    SliceRecord,
    apply_size_rules,
    day_mode,
    filter_entries,
    filter_mode,
    slice_reductions,
    validate_candidates,
    validate_limits,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class PlannerReport:
    """Notes the OrderPlan cannot carry: day mode, pause, slices and dropped candidates."""

    mode: DayMode
    paused: bool
    below_minimum: tuple[str, ...] = ()
    mode_dropped: tuple[str, ...] = ()
    slices: tuple[SliceRecord, ...] = ()
    dropped: tuple[DroppedIntent, ...] = ()
    #: Harness-imposed: no entries into symbols broker truth holds flat.
    entries_frozen: bool = False

    def to_json(self) -> dict[str, Any]:
        """Plain JSON data for the durable cycle summary."""

        return {
            "mode": self.mode.value,
            "paused": self.paused,
            "entries_frozen": self.entries_frozen,
            "below_minimum": list(self.below_minimum),
            "mode_dropped": list(self.mode_dropped),
            "slices": [asdict(s) for s in self.slices],
            "dropped": [asdict(d) for d in self.dropped],
        }


def _fail(detail: str) -> CycleStop:
    return CycleStop("data_quality", detail)


def _finite_number(value: Any, name: str) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value):
        raise _fail(f"{name} must be a finite number")
    return float(value)


def _check_now(now: Any) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise _fail("planner clock must return a timezone-aware datetime")


def _check_run(run: Any) -> None:
    if not isinstance(run, RunStamp):
        raise _fail("run must be a RunStamp")
    if not isinstance(run.strategy_id, str) or not run.strategy_id.strip():
        raise _fail("run strategy_id must be a non-empty string")
    if not isinstance(run.strategy_hash, str) or not run.strategy_hash:
        raise _fail("run strategy_hash must be a non-empty string")
    if not isinstance(run.cycle_date, date) or isinstance(run.cycle_date, datetime):
        raise _fail("run cycle_date must be a date")


def _check_settings(settings: Any) -> None:
    if not isinstance(settings, Settings):
        raise _fail("settings must be a Settings")


def _broker_state(positions: Any) -> tuple[dict[str, float], dict[str, float]]:
    """Return broker quantities and marks for held names; flat rows need no mark."""

    if not isinstance(positions, Sequence) or isinstance(positions, str):
        raise _fail("broker positions must be a sequence")
    quantities: dict[str, float] = {}
    marks: dict[str, float] = {}
    seen: set[str] = set()
    for position in positions:
        if not isinstance(position, BrokerPosition):
            raise _fail(f"position is not a BrokerPosition: {type(position).__name__}")
        symbol = position.symbol
        if not isinstance(symbol, str) or not symbol or symbol != symbol.strip():
            raise _fail("broker position symbol must be a non-empty, unpadded string")
        if symbol in seen:
            raise _fail(f"duplicate broker position symbol: {symbol}")
        seen.add(symbol)
        quantity = _finite_number(position.quantity, f"{symbol}: broker quantity")
        if quantity == 0.0:
            continue
        mark = _finite_number(position.market_price, f"{symbol}: broker market price")
        if mark <= 0:
            raise _fail(f"{symbol}: broker market price must be positive")
        marks[symbol] = mark
        quantities[symbol] = quantity
    return quantities, marks


def _reason(*, in_book: bool, vetoed: bool, target_qty: float, raw_qty: float) -> str:
    if vetoed and target_qty == 0.0:
        return "veto_exit"
    if not in_book or (raw_qty == 0.0 and target_qty == 0.0):
        return "flatten"
    if abs(target_qty) < abs(raw_qty):
        return "scale_down"
    return "rebalance"


def _intent_id(run: RunStamp, intent: OrderIntent) -> str:
    return deterministic_intent_id(
        strategy_id=run.strategy_id,
        strategy_hash=run.strategy_hash,
        symbol=intent.symbol,
        planned_execution_date=run.cycle_date,
        target_qty=intent.target_qty,
        current_qty=intent.current_qty,
    )


def _candidates(
    *,
    book: SignalBook,
    treated_targets: Sequence[Any],
    accepted: frozenset[str],
    held: dict[str, float],
    marks: dict[str, float],
    run: RunStamp,
    stamp: datetime,
) -> list[OrderIntent]:
    raw = {t.symbol: float(t.target_qty) for t in book.targets}
    scaled = {t.symbol: t for t in treated_targets}
    symbols = sorted(set(scaled) | set(held))
    candidates: list[OrderIntent] = []
    for symbol in symbols:
        target = scaled.get(symbol)
        target_qty = float(target.target_qty) if target is not None else 0.0
        current = held.get(symbol, 0.0)
        delta = target_qty - current
        if delta == 0:
            continue
        price = target.reference_price if target is not None else marks[symbol]
        reason = _reason(
            in_book=target is not None,
            vetoed=symbol in accepted,
            target_qty=target_qty,
            raw_qty=raw.get(symbol, 0.0),
        )
        intent = OrderIntent(
            intent_id="pending",
            strategy_id=run.strategy_id,
            symbol=symbol,
            side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
            target_qty=target_qty,
            current_qty=current,
            delta_qty=delta,
            reference_price=float(price),
            decision_timestamp=stamp,
            planned_execution_date=run.cycle_date,
            reason=reason,
        )
        candidates.append(replace(intent, intent_id=_intent_id(run, intent)))
    return candidates


def _dropped(
    *,
    candidates: Sequence[OrderIntent],
    sized: Sequence[OrderIntent],
    frozen: Sequence[str],
    mode_dropped: Sequence[str],
    below_minimum: Sequence[str],
    slices: Sequence[SliceRecord],
) -> tuple[DroppedIntent, ...]:
    by_candidate = {i.symbol: i for i in candidates}
    by_sized = {i.symbol: i for i in sized}
    rows = [_dropped_row(by_candidate[s], "entries_frozen") for s in frozen]
    rows += [_dropped_row(by_candidate[s], "mode") for s in mode_dropped]
    rows += [_dropped_row(by_sized[s], "below_minimum") for s in below_minimum]
    rows += [
        DroppedIntent(
            symbol=record.symbol,
            quantity=record.requested_qty,
            reference_price=record.reference_price,
            reason="unplaceable_slice",
        )
        for record in slices
        if record.emitted_qty == 0
    ]
    return tuple(sorted(rows, key=lambda row: (row.symbol, row.reason)))


def _dropped_row(intent: OrderIntent, reason: str) -> DroppedIntent:
    return DroppedIntent(
        symbol=intent.symbol,
        quantity=intent.quantity,
        reference_price=intent.reference_price,
        reason=reason,
    )


def plan_orders(
    book: SignalBook,
    pm: PmDecision,
    run: RunStamp,
    positions: tuple[BrokerPosition, ...],
    settings: Settings,
    now: datetime,
    *,
    entries_frozen: bool = False,
) -> tuple[OrderPlan, PlannerReport]:
    """Diff broker holdings against the scaled book; any invalid input raises CycleStop.

    With ``entries_frozen`` no candidate may open a symbol that broker truth holds
    flat. Exits and resizes of held names pass through the scaled bounds unchanged.
    """

    _check_now(now)
    _check_run(run)
    _check_settings(settings)
    if type(entries_frozen) is not bool:
        raise _fail("entries_frozen must be a bool")
    # Intent timestamps are anchored to the session, so identical inputs serialize identically.
    stamp = datetime.combine(run.cycle_date, time.min, tzinfo=UTC)
    held, marks = _broker_state(positions)
    treated = target_book(book, pm)
    applied = treated.applied
    mode = day_mode(
        rebalance_due=book.rebalance_due,
        session=run.cycle_date,
        forced_reduce_only_sessions=settings.execution.forced_reduce_only_sessions,
    )

    candidates = _candidates(
        book=book,
        treated_targets=treated.targets,
        accepted=frozenset(applied.accepted_vetoes),
        held=held,
        marks=marks,
        run=run,
        stamp=stamp,
    )
    validate_candidates(candidates, settings)
    if applied.pause:
        validate_limits((), positions, settings)
        return OrderPlan(intents=(), applied=applied), PlannerReport(
            mode=mode,
            paused=True,
            entries_frozen=entries_frozen,
            dropped=tuple(_dropped_row(intent, "pause") for intent in candidates),
        )

    if entries_frozen:
        unfrozen, frozen = filter_entries(candidates)
    else:
        unfrozen, frozen = tuple(candidates), ()
    kept, mode_dropped = filter_mode(unfrozen, mode)
    sized, slices = slice_reductions(kept, settings)
    final, below_minimum = apply_size_rules(sized, settings)
    # Identifiers are derived only after slicing, from the emitted target and current quantity.
    intents = tuple(
        sorted(
            (replace(i, intent_id=_intent_id(run, i)) for i in final),
            key=lambda i: (0 if i.is_reduce_only else 1, i.symbol),
        )
    )
    validate_limits(intents, positions, settings)
    report = PlannerReport(
        mode=mode,
        paused=False,
        entries_frozen=entries_frozen,
        below_minimum=below_minimum,
        mode_dropped=mode_dropped,
        slices=slices,
        dropped=_dropped(
            candidates=candidates,
            sized=sized,
            frozen=frozen,
            mode_dropped=mode_dropped,
            below_minimum=below_minimum,
            slices=slices,
        ),
    )
    return OrderPlan(intents=intents, applied=applied), report


class SettingsOrderPlanner:
    """OrderPlanner (ops.interfaces) bound to risk settings and an injected clock."""

    def __init__(self, settings: Settings, clock: Clock) -> None:
        self._settings = settings
        self._clock = clock
        self._last_report: dict[str, Any] | None = None

    def plan(
        self,
        *,
        book: SignalBook,
        pm: PmDecision,
        run: RunStamp,
        positions: tuple[BrokerPosition, ...],
        entries_frozen: bool = False,
    ) -> OrderPlan:
        self._last_report = None
        plan, report = plan_orders(
            book,
            pm,
            run,
            positions,
            self._settings,
            self._clock.now_et(),
            entries_frozen=entries_frozen,
        )
        self._last_report = {
            "run_id": run.run_id,
            "plan_hash": content_hash(record_to_json(plan, ArtifactType.ORDER_PLAN)),
            **report.to_json(),
        }
        return plan

    def last_report(self) -> dict[str, Any] | None:
        """The report for the most recent successful plan, bound to its run and plan hash."""
        return deepcopy(self._last_report)


__all__ = ["PlannerReport", "SettingsOrderPlanner", "plan_orders"]
