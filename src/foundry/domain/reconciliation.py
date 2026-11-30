"""Ledger-vs-broker reconciliation records.

Broker truth is read directly (positions, order history, cash). The ledger is
what the pipeline intended and recorded. ``Reconciliation`` is the S8 record;
any break puts the strategy in SUSPEND and hold (BUILD.md section 5), and any
broker order whose ``remark`` is not a known ``intent_id`` activates the kill
switch.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ReconBreakType(StrEnum):
    POSITION_MISMATCH = "position_mismatch"
    ORDER_ORPHAN = "order_orphan"
    FILL_MISSING = "fill_missing"
    CASH_MISMATCH = "cash_mismatch"
    UNMATCHED_BROKER_ORDER = "unmatched_broker_order"


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconBreak:
    break_type: ReconBreakType
    detail: str
    symbol: str | None = None

    def __post_init__(self) -> None:
        if not self.detail.strip():
            raise ValueError("reconciliation break detail is required")


@dataclass(frozen=True, slots=True, kw_only=True)
class Reconciliation:
    positions_match: bool
    orders_match: bool
    unmatched_broker_orders: tuple[str, ...] = ()
    breaks: tuple[ReconBreak, ...] = ()
    broker_snapshot_sha256: str = ""
    ledger_snapshot_sha256: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "unmatched_broker_orders", tuple(self.unmatched_broker_orders))
        object.__setattr__(self, "breaks", tuple(self.breaks))
        for name in ("broker_snapshot_sha256", "ledger_snapshot_sha256"):
            value = getattr(self, name)
            if value and (len(value) != 64 or not all(c in "0123456789abcdef" for c in value)):
                raise ValueError(f"{name} must be a sha256 hex digest or empty")

    @property
    def clean(self) -> bool:
        return self.positions_match and self.orders_match and not self.breaks

    @property
    def requires_kill_switch(self) -> bool:
        """True when an order exists at the broker that no intent authorised."""

        return bool(self.unmatched_broker_orders)

    @property
    def requires_suspend(self) -> bool:
        return not self.clean
