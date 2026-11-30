"""Deterministic record payloads (ARTIFACTS.md section 5).

These are written by code, not agents. They wrap the existing frozen
dataclasses in ``foundry.domain`` — no order/risk type is defined twice.
Serialisation goes through ``pydantic.TypeAdapter`` over the dataclasses.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import TypeAdapter

from foundry.artifacts.types import ArtifactType
from foundry.core.enums import OrderSide
from foundry.domain.order import BrokerOrderResult, OrderIntent, PaperOrder
from foundry.domain.reconciliation import Reconciliation
from foundry.domain.risk import RiskDecision


@dataclass(frozen=True, slots=True, kw_only=True)
class SignalTarget:
    symbol: str
    side: OrderSide
    rank: int
    signal_value: float
    target_qty: float
    current_qty: float
    reference_price: float

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("signal target symbol is required")
        if self.rank < 1:
            raise ValueError("rank must be positive")
        if self.reference_price <= 0:
            raise ValueError("reference_price must be positive")


@dataclass(frozen=True, slots=True, kw_only=True)
class SignalBook:
    """S1: what the frozen strategy wants, before any agent sees it."""

    targets: tuple[SignalTarget, ...]
    scope: tuple[str, ...]
    rebalance_due: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", tuple(self.targets))
        object.__setattr__(self, "scope", tuple(self.scope))


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanApplied:
    """What the planner did with the PM decision."""

    gross_scale: float
    pause: bool
    accepted_vetoes: tuple[str, ...]
    net_rebalance_scale: float


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderPlan:
    """S4: OrderIntents after vetoes, scale and pause are applied."""

    intents: tuple[OrderIntent, ...]
    applied: PlanApplied

    def __post_init__(self) -> None:
        object.__setattr__(self, "intents", tuple(self.intents))
        object.__setattr__(self, "applied", self.applied)


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovedOrder:
    """One order to submit. ``order.quantity`` is the final, bound quantity."""

    order: PaperOrder
    planned_qty: float
    auditor_verdict: str
    engine: RiskDecision


class BlockReason(StrEnum):
    AUDITOR_REJECT = "auditor_reject"
    COERCED_REJECT = "coerced_reject"  # auditor shrink left notional below the minimum
    ENGINE_BLOCK = "engine_block"
    KILL_SWITCH = "kill_switch"


@dataclass(frozen=True, slots=True, kw_only=True)
class BlockedOrder:
    """A planned order that will not be submitted, and why."""

    intent_id: str
    symbol: str
    planned_qty: float
    reason: BlockReason
    detail: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovedList:
    """S6: the security boundary.

    ``orders`` is the only thing the Executor may see. ``blocked`` stays on
    the Mac for the decision log, so a rejected order can never be mistaken
    for one to submit.
    """

    orders: tuple[ApprovedOrder, ...]
    blocked: tuple[BlockedOrder, ...] = ()
    kill_switch_active: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "orders", tuple(self.orders))
        object.__setattr__(self, "blocked", tuple(self.blocked))
        ids = [o.order.intent_id for o in self.orders] + [b.intent_id for b in self.blocked]
        if len(set(ids)) != len(ids):
            raise ValueError("each intent appears once across orders and blocked")
        for o in self.orders:
            if o.order.remark != o.order.intent_id:
                raise ValueError("order remark must equal intent_id (kill-switch matching key)")

    @property
    def intent_ids(self) -> tuple[str, ...]:
        return tuple(o.order.intent_id for o in self.orders)


@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerResults:
    """S8a: what the broker actually did, read directly — never agent claims."""

    results: tuple[BrokerOrderResult, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "results", tuple(self.results))


#: artifact_type -> TypeAdapter for deterministic records.
RECORD_ADAPTERS: dict[ArtifactType, TypeAdapter[Any]] = {
    ArtifactType.SIGNAL_BOOK: TypeAdapter(SignalBook),
    ArtifactType.ORDER_PLAN: TypeAdapter(OrderPlan),
    ArtifactType.APPROVED_LIST: TypeAdapter(ApprovedList),
    ArtifactType.BROKER_RESULTS: TypeAdapter(BrokerResults),
    ArtifactType.RECONCILIATION: TypeAdapter(Reconciliation),
}


def record_to_json(record: Any, artifact_type: ArtifactType) -> dict[str, Any]:
    """Serialise a record payload to its canonical JSON-ready dict."""

    return RECORD_ADAPTERS[artifact_type].dump_python(record, mode="json")


def record_from_json(payload: dict[str, Any], artifact_type: ArtifactType) -> Any:
    """Parse a stored payload dict back into the record dataclass."""

    return RECORD_ADAPTERS[artifact_type].validate_python(payload)


__all__ = [
    "RECORD_ADAPTERS",
    "ApprovedList",
    "ApprovedOrder",
    "BlockReason",
    "BlockedOrder",
    "BrokerResults",
    "OrderPlan",
    "PlanApplied",
    "SignalBook",
    "SignalTarget",
    "record_from_json",
    "record_to_json",
]
