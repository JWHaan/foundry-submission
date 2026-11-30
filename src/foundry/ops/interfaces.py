"""Injectable boundaries for the cycle orchestrator."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from foundry.artifacts.contracts import PmDecision
from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import OrderPlan, SignalBook
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.domain.order import BrokerOrderResult, BrokerPosition
from foundry.domain.reconciliation import Reconciliation
from foundry.domain.risk import RiskContext
from foundry.domain.strategy import FrozenStrategy, StrategyTransition
from foundry.ops.pricing import Quote

#: Owner decisions (19 Nov): the most a cycle may approve for one Researcher review.
#: More vetoes than this drop every veto and cap gross scale instead of halting.
VETO_CAP = 5
#: Allowed gross-scale ceilings for the degraded paths. The owner default is 0.5;
#: configuration may only tighten it to 0.0, never loosen it above 0.5.
DEGRADED_SCALES = (0.0, 0.5)
#: The PM's failure base scale is fixed at full book, then every other cap applies.
PM_FAILURE_BASE_SCALE = 1.0

#: The cycle waits this many minutes past the 09:30 ET open before S7.
MIN_OPEN_DELAY_MINUTES = 5
#: Execution-time pricing bounds: config may tighten, never loosen these.
MAX_LIMIT_BUFFER_BPS = 50
MAX_PRICE_COLLAR = 0.05


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number, got {type(value).__name__}")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError(f"{name} must be finite")
    return number


def _strict_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    return value


def _ceiling(value: object, name: str) -> float:
    number = _finite_number(value, name)
    if number not in DEGRADED_SCALES:
        allowed = ", ".join(str(s) for s in DEGRADED_SCALES)
        raise ValueError(f"{name} must be one of {allowed}")
    return number


@dataclass(frozen=True, slots=True)
class CycleConfig:
    """Cycle configuration cannot loosen the existing execution controls."""

    #: Researcher defaulted, timed out or stale: no vetoes, entries frozen.
    degraded_researcher_max_scale: float = 0.5
    #: Researcher reported more than ``veto_cap`` vetoes: no vetoes, normal entries.
    over_cap_max_scale: float = 0.5
    #: Risk Auditor defaulted or timed out: reduce-only approvals at this ceiling.
    degraded_auditor_max_scale: float = 0.5
    veto_cap: int = VETO_CAP
    open_delay_minutes: int = 5
    dry_run: bool = False
    no_executor: bool = False
    #: Marketable-limit buffer over the ask (buys) / under the bid (sells).
    limit_buffer_bps: int = 10
    #: Largest allowed move of the limit from the audited reference price.
    price_collar: float = 0.03

    def __post_init__(self) -> None:
        _ceiling(self.degraded_researcher_max_scale, "degraded_researcher_max_scale")
        _ceiling(self.over_cap_max_scale, "over_cap_max_scale")
        _ceiling(self.degraded_auditor_max_scale, "degraded_auditor_max_scale")
        cap = _strict_int(self.veto_cap, "veto_cap")
        if not 0 <= cap <= VETO_CAP:
            raise ValueError(f"veto_cap must be in [0, {VETO_CAP}]")
        delay = _strict_int(self.open_delay_minutes, "open_delay_minutes")
        if delay < MIN_OPEN_DELAY_MINUTES:
            raise ValueError(f"open_delay_minutes cannot be below {MIN_OPEN_DELAY_MINUTES}")
        if not isinstance(self.dry_run, bool) or not isinstance(self.no_executor, bool):
            raise TypeError("dry_run and no_executor must be bool")
        buffer = _strict_int(self.limit_buffer_bps, "limit_buffer_bps")
        if not 0 <= buffer <= MAX_LIMIT_BUFFER_BPS:
            raise ValueError(f"limit_buffer_bps must be in [0, {MAX_LIMIT_BUFFER_BPS}]")
        collar = _finite_number(self.price_collar, "price_collar")
        if not 0 < collar <= MAX_PRICE_COLLAR:
            raise ValueError(f"price_collar must be in (0, {MAX_PRICE_COLLAR}]")


@runtime_checkable
class SignalBookBuilder(Protocol):
    """S1 (module 01): the frozen strategy against the latest bars."""

    def build(
        self,
        *,
        run: RunStamp,
        positions: tuple[BrokerPosition, ...],
        cash: float,
    ) -> SignalBook: ...


@runtime_checkable
class OrderPlanner(Protocol):
    """S4 (module 02): book + PM decision + broker truth -> deterministic plan.

    ``entries_frozen`` is harness-only: when true, no intent may open a symbol
    that broker truth holds flat. It is never read from agent output.
    """

    def plan(
        self,
        *,
        book: SignalBook,
        pm: PmDecision,
        run: RunStamp,
        positions: tuple[BrokerPosition, ...],
        entries_frozen: bool = False,
    ) -> OrderPlan: ...


@runtime_checkable
class PlanReporting(Protocol):
    """Optional for an OrderPlanner: JSON-only report of its last successful plan."""

    def last_report(self) -> dict[str, Any] | None: ...


@runtime_checkable
class BrokerReader(Protocol):
    """S8 (module 04): broker facts, read directly — never agent claims."""

    def positions(self) -> tuple[BrokerPosition, ...]: ...

    def orders(self, session: date) -> tuple[BrokerOrderResult, ...]: ...

    def cash(self) -> float: ...

    def account(self) -> PaperAccountContext: ...


@runtime_checkable
class SnapshotBrokerReader(Protocol):
    """Optional for a BrokerReader: one coherent observation, pinned for the caller.

    Positions, cash and (with ``orders``) the session's orders in the returned reader
    come from a single refresh. ``fresh`` forces that refresh now.
    """

    def snapshot(
        self, session: date, *, orders: bool = True, fresh: bool = False
    ) -> BrokerReader: ...


@runtime_checkable
class Reconciler(Protocol):
    """S8 (module 04): ledger vs broker truth."""

    def reconcile(self, *, run: RunStamp, broker: BrokerReader) -> Reconciliation: ...


@runtime_checkable
class Clock(Protocol):
    """Injectable time so tests can sit anywhere in the cycle window."""

    def now_et(self) -> datetime: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class CycleChecks:
    data_as_of: datetime
    quotes_as_of: datetime
    data_quality_ok: bool
    budget_ok: bool

    def __post_init__(self) -> None:
        for value in (self.data_as_of, self.quotes_as_of):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("freshness timestamps must be timezone-aware")
        if type(self.data_quality_ok) is not bool or type(self.budget_ok) is not bool:
            raise TypeError("quality and budget checks must be bool")


class RuntimeControls(Protocol):
    def strategy(self) -> FrozenStrategy: ...

    def save_strategy(self, strategy: FrozenStrategy, transition: StrategyTransition) -> None: ...

    def checks(self) -> CycleChecks: ...

    def risk_context(
        self,
        plan: OrderPlan,
        *,
        claimed: frozenset[str] = frozenset(),
        deployment_phase: bool | None = None,
    ) -> RiskContext:
        """The plan projected onto broker truth.

        ``claimed`` are intent ids already durably claimed for submission; they are left
        out of the forward-looking buy and short notionals. ``deployment_phase`` is the
        value persisted at S4; None derives it from the current positions.
        """
        ...

    def quotes(self, symbols: tuple[str, ...]) -> Mapping[str, Quote]:
        """Fresh bid/ask per symbol for execution-time pricing (missing = no quote)."""
        ...


__all__ = [
    "DEGRADED_SCALES",
    "MAX_LIMIT_BUFFER_BPS",
    "MAX_PRICE_COLLAR",
    "MIN_OPEN_DELAY_MINUTES",
    "PM_FAILURE_BASE_SCALE",
    "VETO_CAP",
    "BrokerReader",
    "Clock",
    "CycleChecks",
    "CycleConfig",
    "OrderPlanner",
    "PlanReporting",
    "Reconciler",
    "RuntimeControls",
    "SignalBookBuilder",
    "SnapshotBrokerReader",
]
