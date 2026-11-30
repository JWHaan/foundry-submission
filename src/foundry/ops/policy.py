"""Deterministic degraded-seat policy derived from durable inputs, never agent prose."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from foundry.artifacts.contracts import PmDecision, ResearcherReview, VetoDecision
from foundry.artifacts.types import Decision
from foundry.core.enums import OrderSide
from foundry.domain.order import OrderIntent
from foundry.ops.interfaces import PM_FAILURE_BASE_SCALE, CycleConfig

#: Full book: the ceiling a healthy Researcher review leaves in place.
FULL_SCALE = 1.0
#: Seat healths that mean "no usable output". ``stale`` is the harness's own verdict.
RESEARCH_DEGRADED = frozenset({"defaulted", "timed-out", "stale"})
SEAT_DEGRADED = frozenset({"defaulted", "timed-out"})
#: Share granularity of a capped reduction for fractional holdings (whole shares otherwise).
SLICE_GRID = 1e-6
_GRID_TOL = 1e-9


@dataclass(frozen=True, slots=True, kw_only=True)
class ResearchPolicy:
    """What the Researcher's health and review mean for this cycle. JSON-stable."""

    researcher_health: str
    raw_artifact_id: str
    pack_sha256: str
    raw_vetoes: tuple[str, ...]
    degraded: bool
    over_cap: bool
    #: Vetoes the PM must rule on and the cycle applies. Empty unless the review is valid.
    vetoes: tuple[str, ...]
    gross_scale_ceiling: float
    entries_frozen: bool
    reasons: tuple[str, ...]
    #: Harness-derived keep-all review sent to the PM instead of the raw one, or None.
    derived_review: dict[str, Any] | None

    def to_json(self) -> dict[str, Any]:
        return {
            "researcher_health": self.researcher_health,
            "raw_artifact_id": self.raw_artifact_id,
            "pack_sha256": self.pack_sha256,
            "raw_vetoes": list(self.raw_vetoes),
            "degraded": self.degraded,
            "over_cap": self.over_cap,
            "vetoes": list(self.vetoes),
            "gross_scale_ceiling": self.gross_scale_ceiling,
            "entries_frozen": self.entries_frozen,
            "reasons": list(self.reasons),
            "derived_review": self.derived_review,
        }


def keep_all_review(scope: Iterable[str], reason: str) -> ResearcherReview:
    """The PM's stand-in for a review that cannot supply vetoes: keep every name, marked derived."""

    return ResearcherReview(
        decisions=tuple(VetoDecision(symbol=s, decision=Decision.KEEP) for s in scope),
        summary=(
            f"HARNESS-DERIVED keep-all review ({reason}). This is not a Researcher judgment; "
            "the original Researcher artifact is retained unchanged for audit."
        ),
    )


def research_policy(
    *,
    health: str,
    review: ResearcherReview,
    raw_artifact_id: str,
    pack_sha256: str,
    scope: tuple[str, ...],
    veto_cap: int,
    config: CycleConfig,
) -> ResearchPolicy:
    """Derive the Researcher-side policy from durable health and the validated review."""

    degraded = health in RESEARCH_DEGRADED
    raw_vetoes = tuple(sorted(review.vetoed_symbols))
    over_cap = len(raw_vetoes) > veto_cap
    reasons: list[str] = []
    if degraded:
        reasons.append(f"researcher_{health.replace('-', '_')}")
    if over_cap:
        reasons.append("veto_over_cap")
    ceiling = FULL_SCALE
    if degraded:
        ceiling = min(ceiling, config.degraded_researcher_max_scale)
    if over_cap:
        ceiling = min(ceiling, config.over_cap_max_scale)
    replaced = degraded or over_cap
    derived = keep_all_review(scope, ", ".join(reasons)) if replaced else None
    return ResearchPolicy(
        researcher_health=health,
        raw_artifact_id=raw_artifact_id,
        pack_sha256=pack_sha256,
        raw_vetoes=raw_vetoes,
        degraded=degraded,
        over_cap=over_cap,
        vetoes=() if replaced else raw_vetoes,
        gross_scale_ceiling=ceiling,
        entries_frozen=degraded,
        reasons=tuple(reasons),
        derived_review=derived.model_dump(mode="json") if derived is not None else None,
    )


def effective_pm(*, pm_health: str, pm: PmDecision | None, research: ResearchPolicy) -> PmDecision:
    """The PmDecision the planner and S4 audit actually use. Never edits the stored artifact."""

    if pm_health in SEAT_DEGRADED:
        return PmDecision(
            veto_rulings=(),
            gross_scale=min(PM_FAILURE_BASE_SCALE, research.gross_scale_ceiling),
            pause=False,
        )
    if pm is None:
        raise ValueError("a valid PM health needs the stored PM decision")
    body = pm.model_dump(mode="json")
    body["gross_scale"] = min(float(pm.gross_scale), research.gross_scale_ceiling)
    return PmDecision.model_validate(body)


# ----------------------------------------------------------- sizing bounds


def position_bounds(
    targets: Iterable[tuple[str, float]], vetoes: frozenset[str] | set[str], scale: float
) -> dict[str, int]:
    """Per-symbol target bound: scaled book weight, or zero for a vetoed name."""

    return {symbol: 0 if symbol in vetoes else int(target * scale) for symbol, target in targets}


def within_bound(target: float, bound: int) -> bool:
    return min(0, bound) <= target <= max(0, bound)


def capped_reduction_ok(
    intent: OrderIntent,
    *,
    current: float,
    bound: int,
    price: float | None,
    maximum: float,
) -> bool:
    """Independently recompute the maximum-notional slice toward ``bound`` and compare.

    Accepts only a same-side reduction whose target is the largest share count the
    notional limit permits, still outside the bound, and whose full move to the bound
    would have exceeded the limit. A planner that is wrong about the slice fails here.
    """

    if (
        price is None
        or not math.isfinite(price)
        or price <= 0
        or intent.reference_price != price
        or intent.current_qty != current
        or not intent.is_reduce_only
    ):
        return False
    sign = 1.0 if current > 0 else -1.0
    target = float(intent.target_qty)
    if (target > 0) != (current > 0) or bound * sign < 0:
        return False
    if not abs(bound) < abs(target) < abs(current):
        return False
    if (abs(current) - abs(bound)) * price <= maximum:
        return False
    step = 1.0 if float(current).is_integer() and float(bound).is_integer() else SLICE_GRID
    quantity = math.floor(maximum / price / step + _GRID_TOL) * step
    expected_side = OrderSide.SELL if current > 0 else OrderSide.BUY
    for _ in range(2):
        if quantity <= 0:
            return False
        expected_target = current - sign * quantity
        expected_delta = expected_target - current
        if (
            abs(bound) < abs(expected_target) < abs(current)
            and abs(expected_delta) * price <= maximum
        ):
            return (
                target == expected_target
                and intent.delta_qty == expected_delta
                and intent.side is expected_side
            )
        quantity -= step
    return False


def late_eligible(
    intent: OrderIntent,
    *,
    current: float,
    bound: int,
    price: float | None,
    maximum: float,
) -> bool:
    """Whether an original planned order may proceed under a tightened late bound.

    Eligible: a reduce-only order whose target already lies within the bound, or
    the exact maximum-notional slice toward it. Nothing else, and nothing enlarged.
    """

    return intent.is_reduce_only and (
        within_bound(intent.target_qty, bound)
        or capped_reduction_ok(intent, current=current, bound=bound, price=price, maximum=maximum)
    )


__all__ = [
    "FULL_SCALE",
    "RESEARCH_DEGRADED",
    "SEAT_DEGRADED",
    "ResearchPolicy",
    "capped_reduction_ok",
    "effective_pm",
    "keep_all_review",
    "late_eligible",
    "position_bounds",
    "research_policy",
    "within_bound",
]
