"""S6 binding rules: merge the planned orders, the auditor's review and the
RiskEngine's decisions into the approved list (ARTIFACTS.md section 5.3).

- The auditor binds downward only: final qty = min(planned, auditor shrink).
  The engine is pass/fail per order and still runs every check.
- A shrink that leaves notional below the minimum order becomes a reject
  (``coerced_reject``), not a validation failure. A full exit the auditor did
  not shrink is exempt from the minimum, as it is in the S4 planner.
- While the kill switch is active, only reduce-only orders pass (BUILD.md
  section 5). This duplicates the engine's own check on purpose.
- An order with no engine decision is blocked. Missing evidence fails closed.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import replace

from foundry.artifacts.contracts import RiskReview
from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    BlockedOrder,
    BlockReason,
    OrderPlan,
)
from foundry.artifacts.types import Verdict
from foundry.domain.order import PaperOrder
from foundry.domain.risk import RiskDecision
from foundry.risk.kill_switch import KillSwitch

#: BUILD.md section 5: fee stays at or below 0.2% of the order.
MIN_ORDER_NOTIONAL = 500.0


def apply_kill_request(review: RiskReview, kill_switch: KillSwitch) -> bool:
    """Activate the durable kill switch if the auditor asked. Returns active state.

    The auditor can only activate. Clearing needs a human (``KillSwitch.clear``).
    """

    if review.activate_kill_switch:
        code = review.kill_code.value if review.kill_code else "unspecified"
        kill_switch.activate(actor="risk_auditor", reason=f"{code}: {review.kill_note}")
    return kill_switch.active


def merge_gate(
    plan: OrderPlan,
    review: RiskReview,
    engine: Mapping[str, RiskDecision],
    *,
    kill_switch_active: bool,
    min_notional: float = MIN_ORDER_NOTIONAL,
) -> ApprovedList:
    verdicts = {v.intent_id: v for v in review.verdicts}
    orders: list[ApprovedOrder] = []
    blocked: list[BlockedOrder] = []

    for intent in plan.intents:
        planned = intent.quantity
        verdict = verdicts.get(intent.intent_id)

        def block(reason: BlockReason, detail: str, _i=intent, _p=planned) -> None:
            blocked.append(
                BlockedOrder(
                    intent_id=_i.intent_id,
                    symbol=_i.symbol,
                    planned_qty=_p,
                    reason=reason,
                    detail=detail,
                )
            )

        if verdict is None or verdict.verdict is Verdict.REJECT:
            codes = ",".join(c.value for c in verdict.audit_codes) if verdict else "no verdict"
            block(BlockReason.AUDITOR_REJECT, codes)
            continue

        final = planned
        if verdict.verdict is Verdict.SHRINK and verdict.shrink_qty is not None:
            final = min(planned, float(verdict.shrink_qty))
        full_exit = (
            intent.target_qty == 0 and intent.current_qty != 0 and math.isclose(final, planned)
        )
        if not full_exit and final * intent.reference_price < min_notional:
            block(
                BlockReason.COERCED_REJECT,
                f"{final:g} x {intent.reference_price:g} is below ${min_notional:g}",
            )
            continue

        if kill_switch_active and not intent.is_reduce_only:
            block(BlockReason.KILL_SWITCH, "kill switch active; only reduce-only orders pass")
            continue

        decision = engine.get(intent.intent_id)
        if decision is None or not decision.allowed:
            block(
                BlockReason.ENGINE_BLOCK,
                (decision.blocked_reason or "blocked") if decision else "no engine decision",
            )
            continue

        order = PaperOrder.from_intent(intent)
        if not math.isclose(final, planned):
            order = replace(order, quantity=final)
        orders.append(
            ApprovedOrder(
                order=order,
                planned_qty=planned,
                auditor_verdict=verdict.verdict.value,
                engine=decision,
            )
        )

    return ApprovedList(
        orders=tuple(orders), blocked=tuple(blocked), kill_switch_active=kill_switch_active
    )


__all__ = ["MIN_ORDER_NOTIONAL", "apply_kill_request", "merge_gate"]
