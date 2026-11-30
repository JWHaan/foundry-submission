"""Pure policy for degraded and over-cap seats (module 06): the owner table, row by row."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from foundry.artifacts.contracts import PmDecision, ResearcherReview, VetoDecision, VetoRuling
from foundry.artifacts.defaults import reduce_only_risk_review
from foundry.artifacts.types import AuditCode, Decision, Ruling, Verdict
from foundry.core.enums import OrderSide
from foundry.domain.order import OrderIntent
from foundry.ops.interfaces import CycleConfig
from foundry.ops.policy import (
    capped_reduction_ok,
    effective_pm,
    keep_all_review,
    late_eligible,
    position_bounds,
    research_policy,
    within_bound,
)

SCOPE = tuple(f"S{n:02d}" for n in range(90))
PRICE = 250.0
MAX = 10_000.0


def _review(vetoes: tuple[str, ...] = (), scope: tuple[str, ...] = SCOPE) -> ResearcherReview:
    decisions = []
    for symbol in scope:
        if symbol in vetoes:
            decisions.append(
                VetoDecision(
                    symbol=symbol,
                    decision=Decision.VETO,
                    veto_codes=("earnings_event",),
                    confidence="high",
                    evidence_refs=(f"ev-{symbol.lower()}",),
                    rationale="Dated event; the raw rationale must never reach the PM.",
                )
            )
        else:
            decisions.append(VetoDecision(symbol=symbol, decision=Decision.KEEP))
    return ResearcherReview(decisions=tuple(decisions), summary="raw Researcher summary")


def _policy(health: str, review: ResearcherReview, config: CycleConfig | None = None, cap=5):
    return research_policy(
        health=health,
        review=review,
        raw_artifact_id="art-1",
        pack_sha256="f" * 64,
        scope=SCOPE,
        veto_cap=cap,
        config=config or CycleConfig(),
    )


# ------------------------------------------------------- research: owner table


@pytest.mark.parametrize("count", [0, 1, 5])
def test_valid_review_within_cap_applies_its_vetoes_at_full_scale(count: int) -> None:
    vetoes = SCOPE[:count]
    policy = _policy("valid", _review(vetoes))
    assert policy.vetoes == tuple(sorted(vetoes))
    assert policy.gross_scale_ceiling == 1.0
    assert policy.entries_frozen is False and policy.reasons == ()
    assert policy.derived_review is None and policy.over_cap is False


@pytest.mark.parametrize("count", [6, 21, 90])
def test_over_cap_drops_every_veto_and_caps_scale_without_choosing_a_subset(count: int) -> None:
    policy = _policy("valid", _review(SCOPE[:count]))
    assert policy.over_cap is True and policy.vetoes == ()
    assert policy.raw_vetoes == tuple(sorted(SCOPE[:count]))
    assert policy.gross_scale_ceiling == 0.5
    assert policy.entries_frozen is False
    assert policy.reasons == ("veto_over_cap",)


@pytest.mark.parametrize("health", ["defaulted", "timed-out", "stale"])
def test_degraded_research_has_no_vetoes_freezes_entries_and_caps_scale(health: str) -> None:
    policy = _policy(health, _review(SCOPE[:3]))
    assert policy.degraded is True and policy.over_cap is False
    assert policy.vetoes == () and policy.gross_scale_ceiling == 0.5
    assert policy.entries_frozen is True
    assert policy.reasons == (f"researcher_{health.replace('-', '_')}",)


@pytest.mark.parametrize("health", ["defaulted", "timed-out", "stale"])
@pytest.mark.parametrize("over_cap_scale", [0.0, 0.5])
def test_degraded_over_cap_review_records_both_reasons_and_takes_minimum_cap(
    health: str, over_cap_scale: float
) -> None:
    policy = _policy(health, _review(SCOPE[:6]), CycleConfig(over_cap_max_scale=over_cap_scale))
    assert policy.degraded and policy.over_cap and policy.entries_frozen
    assert policy.vetoes == () and policy.raw_vetoes == SCOPE[:6]
    assert policy.gross_scale_ceiling == over_cap_scale
    assert policy.reasons == (f"researcher_{health.replace('-', '_')}", "veto_over_cap")


def test_the_five_veto_boundary_is_inclusive_and_six_is_over() -> None:
    assert _policy("valid", _review(SCOPE[:5])).over_cap is False
    assert _policy("valid", _review(SCOPE[:6])).over_cap is True


def test_strict_cap_zero_turns_any_veto_into_an_over_cap_review() -> None:
    policy = _policy("valid", _review(SCOPE[:1]), cap=0)
    assert policy.over_cap is True and policy.vetoes == ()


def test_derived_review_is_keep_all_for_exactly_the_scope_and_marked_derived() -> None:
    policy = _policy("valid", _review(SCOPE[:6]))
    derived = ResearcherReview.model_validate(policy.derived_review)
    assert [(d.symbol, d.decision) for d in derived.decisions] == [
        (s, Decision.KEEP) for s in SCOPE
    ]
    assert derived.vetoed_symbols == frozenset()
    assert derived.summary.startswith("HARNESS-DERIVED keep-all review")
    assert "raw" not in derived.summary.lower().replace("harness-derived", "")


def test_derived_review_carries_no_raw_rationale_or_evidence() -> None:
    derived = keep_all_review(SCOPE[:4], "veto_over_cap")
    assert all(d.rationale is None and d.evidence_refs == () for d in derived.decisions)


def test_config_can_only_tighten_the_degraded_ceilings() -> None:
    tight = _policy("defaulted", _review(), CycleConfig(degraded_researcher_max_scale=0.0))
    assert tight.gross_scale_ceiling == 0.0
    over = _policy("valid", _review(SCOPE[:6]), CycleConfig(over_cap_max_scale=0.0))
    assert over.gross_scale_ceiling == 0.0


def test_raw_review_is_never_modified_by_the_policy() -> None:
    raw = _review(SCOPE[:6])
    before = raw.model_dump(mode="json")
    _policy("valid", raw)
    assert raw.model_dump(mode="json") == before
    assert raw.vetoed_symbols == frozenset(SCOPE[:6])


# ------------------------------------------------------------- PM effective


def _pm(gross: float = 1.0, *, pause: bool = False, vetoes: tuple[str, ...] = ()) -> PmDecision:
    kwargs = {"pause_code": "operational"} if pause else {}
    return PmDecision(
        veto_rulings=tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in vetoes),
        gross_scale=gross,
        pause=pause,
        **kwargs,
    )


def test_valid_pm_keeps_its_rulings_and_is_capped_by_the_research_ceiling() -> None:
    research = _policy("defaulted", _review())
    result = effective_pm(pm_health="valid", pm=_pm(1.0), research=research)
    assert result.gross_scale == 0.5 and result.pause is False and result.veto_rulings == ()


@pytest.mark.parametrize("health", ["timed-out", "defaulted"])
def test_pm_failure_is_base_full_scale_with_no_pause_or_vetoes(health: str) -> None:
    research = _policy("valid", _review(SCOPE[:2]))
    result = effective_pm(pm_health=health, pm=None, research=research)
    assert result.gross_scale == 1.0 and result.pause is False and result.pause_code is None
    assert result.veto_rulings == ()


def test_pm_failure_under_degraded_research_is_capped_and_releases_no_vetoes() -> None:
    research = _policy("timed-out", _review(SCOPE[:2]))
    result = effective_pm(pm_health="defaulted", pm=None, research=research)
    assert result.gross_scale == 0.5 and result.veto_rulings == () and not result.pause


def test_valid_pm_pause_is_preserved() -> None:
    research = _policy("valid", _review())
    result = effective_pm(pm_health="valid", pm=_pm(0.0, pause=True), research=research)
    assert result.pause is True and result.pause_code is not None


def test_valid_pm_without_its_stored_decision_is_refused() -> None:
    with pytest.raises(ValueError, match="stored PM decision"):
        effective_pm(pm_health="valid", pm=None, research=_policy("valid", _review()))


# ----------------------------------------------------------- late Auditor


def _intent(
    symbol: str = "AAPL",
    *,
    current: float,
    target: float,
    price: float = PRICE,
) -> OrderIntent:
    delta = target - current
    return OrderIntent(
        intent_id=f"i-{symbol}-{target:g}",
        strategy_id="policy-test",
        symbol=symbol,
        side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
        target_qty=target,
        current_qty=current,
        delta_qty=delta,
        reference_price=price,
        decision_timestamp=datetime(2026, 11, 18, 13, 30, tzinfo=UTC),
        planned_execution_date=datetime(2026, 11, 18).date(),
        reason="test",
    )


def test_position_bounds_zero_a_vetoed_name_and_scale_the_rest() -> None:
    bounds = position_bounds([("A", 5.0), ("B", 7.0)], {"B"}, 0.5)
    assert bounds == {"A": 2, "B": 0}


@pytest.mark.parametrize(
    ("target", "bound", "expected"),
    [(2.0, 2, True), (0.0, 2, True), (3.0, 2, False), (-1.0, 2, False), (0.0, 0, True)],
)
def test_within_bound_is_the_closed_interval_on_the_bound_side(
    target: float, bound: int, expected: bool
) -> None:
    assert within_bound(target, bound) is expected


def test_reduction_within_the_bound_is_late_eligible() -> None:
    intent = _intent(current=40.0, target=2.0)
    assert late_eligible(intent, current=40.0, bound=2, price=PRICE, maximum=MAX)


def test_an_entry_is_never_late_eligible() -> None:
    intent = _intent(current=0.0, target=2.0)
    assert not late_eligible(intent, current=0.0, bound=2, price=PRICE, maximum=MAX)


def test_a_crossing_order_is_never_late_eligible() -> None:
    intent = _intent(current=-40.0, target=2.0)
    assert not late_eligible(intent, current=-40.0, bound=2, price=PRICE, maximum=MAX)


def test_reduction_outside_the_bound_needs_the_exact_maximum_notional_slice() -> None:
    # 100 shares to 60: the notional maximum permits 40 shares, so the slice is 60 exactly.
    slice_intent = _intent(current=100.0, target=60.0)
    assert late_eligible(slice_intent, current=100.0, bound=2, price=PRICE, maximum=MAX)
    # Same direction, one share short of the slice: not the maximum, so refused.
    short = _intent(current=100.0, target=61.0)
    assert not late_eligible(short, current=100.0, bound=2, price=PRICE, maximum=MAX)
    # One share further than the maximum allows: also refused.
    over = _intent(current=100.0, target=59.0)
    assert not late_eligible(over, current=100.0, bound=2, price=PRICE, maximum=MAX)


def test_slice_check_refuses_a_mismatched_price_or_position() -> None:
    slice_intent = _intent(current=100.0, target=60.0)
    assert not capped_reduction_ok(
        slice_intent, current=100.0, bound=2, price=PRICE + 1, maximum=MAX
    )
    assert not capped_reduction_ok(slice_intent, current=99.0, bound=2, price=PRICE, maximum=MAX)


def test_reduce_only_review_approves_eligible_and_rejects_the_rest_without_a_kill() -> None:
    review = reduce_only_risk_review(
        ("ok", "entry", "outside"),
        frozenset({"ok"}),
        non_reductions=frozenset({"entry"}),
    )
    verdicts = {v.intent_id: v for v in review.verdicts}
    assert verdicts["ok"].verdict is Verdict.APPROVE
    assert verdicts["entry"].verdict is Verdict.REJECT
    assert verdicts["entry"].audit_codes == (AuditCode.REDUCE_ONLY_MODE,)
    assert verdicts["outside"].verdict is Verdict.REJECT
    assert verdicts["outside"].audit_codes == (AuditCode.OTHER,)
    assert review.activate_kill_switch is False and review.kill_code is None


def test_default_risk_review_still_rejects_everything_for_other_callers() -> None:
    from foundry.artifacts.defaults import default_risk_review

    review = default_risk_review(("a", "b"))
    assert all(v.verdict is Verdict.REJECT for v in review.verdicts)
    assert review.activate_kill_switch is False
