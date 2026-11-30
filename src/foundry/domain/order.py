"""Typed order intent and paper-broker result models.

Ported from SignalFoundry ``domain/order.py``. ``OrderIntent.is_reduce_only``
is new: it is the geometric definition the risk engine uses for the
reduce-only rule (BUILD.md section 5).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from foundry.core.enums import BrokerOrderStatus, OrderSide
from foundry.core.ids import content_hash
from foundry.domain.errors import OrderPlanningError

#: Tolerance for comparing share quantities.
QUANTITY_TOLERANCE = 1e-9


def _utc_now() -> datetime:
    return datetime.now(UTC)


def deterministic_intent_id(
    *,
    strategy_id: str,
    strategy_hash: str,
    symbol: str,
    planned_execution_date: date,
    target_qty: float,
    current_qty: float,
) -> str:
    payload = {
        "strategy_id": strategy_id,
        "strategy_hash": strategy_hash,
        "symbol": symbol,
        "planned_execution_date": planned_execution_date.isoformat(),
        # Canonical numeric forms: int-vs-float and float jitter must not mint
        # distinct IDs for the same economic order (wire repr differences alone
        # cannot create a duplicate-order hazard).
        "target_qty": round(float(target_qty), 8) + 0.0,
        # The sleeve position at plan time is part of the decision: a trim back
        # to a target the book previously built up to must not share an ID with
        # the build-up order, or durable recovery attaches the wrong fill.
        "current_qty": round(float(current_qty), 8) + 0.0,
    }
    return f"intent_{content_hash(payload)[:24]}"


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderIntent:
    intent_id: str
    strategy_id: str
    symbol: str
    side: OrderSide
    target_qty: float
    current_qty: float
    delta_qty: float
    reference_price: float
    decision_timestamp: datetime
    planned_execution_date: date
    reason: str

    def __post_init__(self) -> None:
        if not self.intent_id.strip() or not self.strategy_id.strip() or not self.symbol.strip():
            raise ValueError("intent, strategy, and symbol identifiers are required")
        if self.decision_timestamp.tzinfo is None or self.decision_timestamp.utcoffset() is None:
            raise ValueError("decision timestamp must be timezone-aware")

    @property
    def quantity(self) -> float:
        return abs(self.delta_qty)

    @property
    def notional(self) -> float:
        return self.quantity * self.reference_price

    @property
    def delta_is_consistent(self) -> bool:
        """True when ``delta_qty`` really is ``target_qty - current_qty``."""

        values = (self.target_qty, self.current_qty, self.delta_qty)
        if not all(math.isfinite(value) for value in values):
            return False
        return math.isclose(
            self.delta_qty,
            self.target_qty - self.current_qty,
            rel_tol=0.0,
            abs_tol=QUANTITY_TOLERANCE,
        )

    @property
    def is_reduce_only(self) -> bool:
        """True when the order only shrinks an existing position toward zero.

        The position must exist, the target must be on the same side or flat
        (never across zero), and the absolute size must fall. A malformed
        intent — non-finite numbers, or a delta that disagrees with
        target minus current — is never reduce-only.
        """

        if not self.delta_is_consistent:
            return False
        current, target = self.current_qty, self.target_qty
        if abs(current) <= QUANTITY_TOLERANCE:
            return False
        if abs(target) > QUANTITY_TOLERANCE and (target > 0) != (current > 0):
            return False
        return abs(target) < abs(current) - QUANTITY_TOLERANCE


@dataclass(frozen=True, slots=True, kw_only=True)
class PaperOrder:
    intent_id: str
    strategy_id: str
    symbol: str
    side: OrderSide
    quantity: float
    reference_price: float
    order_type: str = "NORMAL"
    remark: str = ""

    @classmethod
    def from_intent(cls, intent: OrderIntent) -> PaperOrder:
        if not math.isfinite(intent.quantity) or intent.quantity <= 0:
            raise OrderPlanningError("risk-approved intent has an invalid order quantity")
        if not math.isfinite(intent.reference_price) or intent.reference_price <= 0:
            raise OrderPlanningError("risk-approved intent has an invalid reference price")
        expected_side = OrderSide.BUY if intent.delta_qty > 0 else OrderSide.SELL
        if intent.side is not expected_side:
            raise OrderPlanningError("order side is inconsistent with quantity delta")
        return cls(
            intent_id=intent.intent_id,
            strategy_id=intent.strategy_id,
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            reference_price=intent.reference_price,
            remark=intent.intent_id,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerPosition:
    symbol: str
    quantity: float
    market_price: float

    def __post_init__(self) -> None:
        if not self.symbol.strip():
            raise ValueError("broker position symbol is required")
        if not math.isfinite(self.quantity):
            raise ValueError("broker position quantity must be finite")
        if not math.isfinite(self.market_price) or self.market_price < 0:
            raise ValueError("broker position market price must be finite and non-negative")


@dataclass(frozen=True, slots=True, kw_only=True)
class BrokerOrderResult:
    intent_id: str
    status: BrokerOrderStatus
    broker_order_id: str | None = None
    filled_quantity: float | None = None
    average_fill_price: float | None = None
    message: str = ""
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    received_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not self.intent_id.strip():
            raise ValueError("broker result intent identifier is required")
        if (self.filled_quantity is None) is not (self.average_fill_price is None):
            raise ValueError("broker fill quantity and price must be supplied together")
        if self.filled_quantity is not None and (
            not math.isfinite(self.filled_quantity) or self.filled_quantity <= 0
        ):
            raise ValueError("broker filled quantity must be finite and positive")
        if self.average_fill_price is not None and (
            not math.isfinite(self.average_fill_price) or self.average_fill_price <= 0
        ):
            raise ValueError("broker average fill price must be finite and positive")
        if self.received_at.tzinfo is None or self.received_at.utcoffset() is None:
            raise ValueError("broker result timestamp must be timezone-aware")

    @property
    def uncertain(self) -> bool:
        return self.status is BrokerOrderStatus.UNCERTAIN

    @property
    def has_trustworthy_fill(self) -> bool:
        return (
            self.status is BrokerOrderStatus.FILLED
            and self.filled_quantity is not None
            and self.average_fill_price is not None
        )
