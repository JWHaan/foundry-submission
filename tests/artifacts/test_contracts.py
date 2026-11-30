"""Contract and record model tests (ARTIFACTS.md section 5)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from foundry.artifacts import (
    ArtifactType,
    OrderSubmission,
    OrderVerdict,
    PmDecision,
    ResearcherReview,
    RiskReview,
    SignalBook,
    SignalTarget,
    VetoDecision,
    VetoRuling,
    default_for,
    default_pm_decision,
    default_risk_review,
)
from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    BrokerResults,
    OrderPlan,
    PlanApplied,
    record_from_json,
    record_to_json,
)
from foundry.artifacts.types import (
    AuditCode,
    Confidence,
    Decision,
    KillCode,
    OverrideCode,
    PauseCode,
    Ruling,
    SubmitStatus,
    Verdict,
    VetoCode,
)
from foundry.core.enums import OrderSide
from foundry.domain.order import BrokerOrderResult, BrokerOrderStatus, OrderIntent, PaperOrder
from foundry.domain.reconciliation import ReconBreak, ReconBreakType, Reconciliation
from foundry.domain.risk import RiskDecision

CYCLE = date(2026, 11, 16)
CUTOFF = date(2026, 11, 14)
HASH = "a" * 64


def _intent(intent_id: str = "int-1", symbol: str = "AAPL") -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="strat-x",
        symbol=symbol,
        side=OrderSide.BUY,
        target_qty=10.0,
        current_qty=0.0,
        delta_qty=10.0,
        reference_price=100.0,
        decision_timestamp=datetime(2026, 11, 16, 8, 0, tzinfo=UTC),
        planned_execution_date=CYCLE,
        reason="test",
    )


def _paper_order(intent_id: str = "int-1") -> PaperOrder:
    return PaperOrder(
        intent_id=intent_id,
        strategy_id="strat-x",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10.0,
        reference_price=100.0,
        remark=intent_id,
    )


def _risk_decision(intent_id: str = "int-1", allowed: bool = True) -> RiskDecision:
    return RiskDecision(intent_id=intent_id, allowed=allowed, checks=(), blocked_reason=None)


# ---------------------------------------------------------------- contracts


def test_researcher_review_valid() -> None:
    review = ResearcherReview(
        decisions=(
            VetoDecision(symbol="AAPL", decision=Decision.KEEP),
            VetoDecision(
                symbol="TSLA",
                decision=Decision.VETO,
                veto_codes=(VetoCode.EARNINGS_EVENT,),
                confidence=Confidence.HIGH,
                evidence_refs=("ev-1",),
            ),
        )
    )
    assert review.vetoed_symbols == frozenset({"TSLA"})


def test_veto_requires_codes_confidence_evidence() -> None:
    with pytest.raises(ValidationError):
        VetoDecision(symbol="X", decision=Decision.VETO)


def test_keep_must_not_carry_veto_fields() -> None:
    with pytest.raises(ValidationError):
        VetoDecision(
            symbol="X",
            decision=Decision.KEEP,
            veto_codes=(VetoCode.LIQUIDITY,),
        )


def test_duplicate_symbol_rejected() -> None:
    with pytest.raises(ValidationError):
        ResearcherReview(
            decisions=(
                VetoDecision(symbol="X", decision=Decision.KEEP),
                VetoDecision(symbol="X", decision=Decision.KEEP),
            )
        )


def test_pm_gross_scale_literal_only() -> None:
    with pytest.raises(ValidationError):
        PmDecision.model_validate({"gross_scale": 0.75})
    # gross_scale 0.0 (flatten) is distinct from pause=True (hold)
    flat = PmDecision(gross_scale=0.0)
    hold = PmDecision(gross_scale=1.0, pause=True, pause_code=PauseCode.MARKET_EVENT)
    assert flat.gross_scale == 0.0 and not flat.pause
    assert hold.pause and hold.gross_scale == 1.0


def test_pause_requires_code() -> None:
    with pytest.raises(ValidationError):
        PmDecision(gross_scale=1.0, pause=True)
    with pytest.raises(ValidationError):
        PmDecision(gross_scale=1.0, pause_code=PauseCode.DATA_QUALITY)


def test_override_requires_code() -> None:
    with pytest.raises(ValidationError):
        VetoRuling(symbol="X", ruling=Ruling.OVERRIDE)
    ok = VetoRuling(
        symbol="X",
        ruling=Ruling.OVERRIDE,
        override_code=OverrideCode.EVIDENCE_INSUFFICIENT,
        note="evidence stale",
    )
    assert ok.override_code is OverrideCode.EVIDENCE_INSUFFICIENT


def test_risk_review_shrink_requires_qty() -> None:
    with pytest.raises(ValidationError):
        OrderVerdict(intent_id="i", verdict=Verdict.SHRINK)
    with pytest.raises(ValidationError):
        OrderVerdict(intent_id="i", verdict=Verdict.APPROVE, shrink_qty=5)
    with pytest.raises(ValidationError):
        OrderVerdict(intent_id="i", verdict=Verdict.APPROVE, audit_codes=(AuditCode.OTHER,))
    with pytest.raises(ValidationError):
        OrderVerdict(intent_id="i", verdict=Verdict.REJECT)


def test_kill_switch_requires_code_and_note() -> None:
    with pytest.raises(ValidationError):
        RiskReview(
            verdicts=(OrderVerdict(intent_id="i", verdict=Verdict.APPROVE),),
            activate_kill_switch=True,
        )
    ok = RiskReview(
        verdicts=(OrderVerdict(intent_id="i", verdict=Verdict.APPROVE),),
        activate_kill_switch=True,
        kill_code=KillCode.RECONCILIATION_BREAK,
        kill_note="unmatched broker order",
    )
    assert ok.activate_kill_switch


def test_execution_report_submitted_needs_broker_id() -> None:
    with pytest.raises(ValidationError):
        OrderSubmission(intent_id="i", status=SubmitStatus.SUBMITTED)
    with pytest.raises(ValidationError):
        OrderSubmission(intent_id="i", status=SubmitStatus.NOT_SUBMITTED, broker_order_id="b1")
    ok = OrderSubmission(intent_id="i", status=SubmitStatus.SUBMITTED, broker_order_id="b1")
    assert ok.broker_order_id == "b1"


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        PmDecision.model_validate({"gross_scale": 1.0, "side": "buy"})


# ---------------------------------------------------------------- defaults


def test_defaults_are_subtractive() -> None:
    researcher = default_for(ArtifactType.RESEARCHER_REVIEW)(("A", "B"))
    assert all(d.decision is Decision.KEEP for d in researcher.decisions)

    pm = default_pm_decision(("TSLA",))
    assert pm.gross_scale == 0.5 and not pm.pause
    assert [r.symbol for r in pm.veto_rulings] == ["TSLA"]
    assert all(r.ruling is Ruling.ACCEPT for r in pm.veto_rulings)

    auditor = default_risk_review(("i1", "i2"))
    assert all(v.verdict is Verdict.REJECT for v in auditor.verdicts)
    assert not auditor.activate_kill_switch

    executor = default_for(ArtifactType.EXECUTION_REPORT)(("i1",))
    assert all(r.status is SubmitStatus.NOT_SUBMITTED for r in executor.results)


# ---------------------------------------------------------------- records


def test_signal_book_roundtrip() -> None:
    book = SignalBook(
        targets=(
            SignalTarget(
                symbol="AAPL",
                side=OrderSide.BUY,
                rank=1,
                signal_value=0.9,
                target_qty=10.0,
                current_qty=0.0,
                reference_price=100.0,
            ),
        ),
        scope=("AAPL", "MSFT"),
        rebalance_due=True,
    )
    payload = record_to_json(book, ArtifactType.SIGNAL_BOOK)
    back = record_from_json(payload, ArtifactType.SIGNAL_BOOK)
    assert back == book


def test_order_plan_no_backfill_shape() -> None:
    plan = OrderPlan(
        intents=(_intent(),),
        applied=PlanApplied(
            gross_scale=0.5,
            pause=False,
            accepted_vetoes=("TSLA",),
            net_rebalance_scale=0.5,
        ),
    )
    payload = record_to_json(plan, ArtifactType.ORDER_PLAN)
    back = record_from_json(payload, ArtifactType.ORDER_PLAN)
    assert back.applied.accepted_vetoes == ("TSLA",)
    assert len(back.intents) == 1


def test_approved_list_roundtrip() -> None:
    approved = ApprovedList(
        orders=(
            ApprovedOrder(
                order=_paper_order(),
                planned_qty=10.0,
                auditor_verdict="approve",
                engine=_risk_decision(),
            ),
        )
    )
    payload = record_to_json(approved, ArtifactType.APPROVED_LIST)
    back = record_from_json(payload, ArtifactType.APPROVED_LIST)
    assert back.orders[0].order.quantity == 10.0
    assert back.intent_ids == ("int-1",)


def test_broker_results_roundtrip() -> None:
    results = BrokerResults(
        results=(
            BrokerOrderResult(
                intent_id="int-1",
                status=BrokerOrderStatus.FILLED,
                broker_order_id="1000039",
                filled_quantity=10.0,
                average_fill_price=351.99,
            ),
        )
    )
    payload = record_to_json(results, ArtifactType.BROKER_RESULTS)
    back = record_from_json(payload, ArtifactType.BROKER_RESULTS)
    assert back.results[0].broker_order_id == "1000039"


def test_reconciliation_record() -> None:
    recon = Reconciliation(
        positions_match=True,
        orders_match=False,
        unmatched_broker_orders=("mystery-order",),
        breaks=(ReconBreak(break_type=ReconBreakType.ORDER_ORPHAN, detail="no intent"),),
    )
    payload = record_to_json(recon, ArtifactType.RECONCILIATION)
    back = record_from_json(payload, ArtifactType.RECONCILIATION)
    assert back.requires_kill_switch and back.requires_suspend


def test_approved_list_requires_remark_equal_intent_id() -> None:
    order = PaperOrder(
        intent_id="int-1",
        strategy_id="strat-x",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10.0,
        reference_price=100.0,
        remark="something-else",
    )
    with pytest.raises(ValueError, match="remark"):
        ApprovedList(
            orders=(
                ApprovedOrder(
                    order=order,
                    planned_qty=10.0,
                    auditor_verdict="approve",
                    engine=_risk_decision(),
                ),
            )
        )
