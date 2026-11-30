"""Stub-agent harness: one full S1..S8 cycle with canned agents (ARTIFACTS.md section 11).

This is the "pipelines before agents" gate. Every agent stage goes through
``ingest_agent_output`` exactly as a real Qoder session would: the stub
returns JSON *text*, the harness validates it, retries once, defaults, and
stamps the envelope. Every stage records the artifacts it read in ``inputs``,
so each run is a hash-linked chain from signal to reconciliation.

The planner, RiskEngine and broker here are deliberately trivial stand-ins.
They exist to exercise the artifact layer, not to model trading.

Scenarios:

- ``clean``: Researcher vetoes TSLA with evidence, PM accepts at full scale,
  auditor shrinks MSFT, orders execute and reconcile.
- ``researcher_malformed``: Researcher answers with prose, then invalid JSON
  on retry. The safe default (keep all) is stored and the run continues.
- ``kill_switch``: the auditor activates the kill switch. Nothing that adds
  risk is approved, so the Executor is never called.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Literal

from foundry.artifacts.contracts import ExecutionReport, PmDecision, ResearcherReview, RiskReview
from foundry.artifacts.envelope import RunStamp, StoredArtifact, ref_to
from foundry.artifacts.gate import apply_kill_request, merge_gate
from foundry.artifacts.ingest import AgentMeta, IngestResult, ingest_agent_output
from foundry.artifacts.pack import ContextPackIndex, EvidenceItem
from foundry.artifacts.records import (
    ApprovedList,
    BrokerResults,
    OrderPlan,
    PlanApplied,
    SignalBook,
    SignalTarget,
)
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType, Ruling
from foundry.artifacts.validate import ValidationContext
from foundry.core.enums import BrokerOrderStatus, OrderSide
from foundry.core.ids import content_hash
from foundry.domain.order import BrokerOrderResult, OrderIntent, deterministic_intent_id
from foundry.domain.reconciliation import Reconciliation
from foundry.domain.risk import RiskDecision
from foundry.risk.kill_switch import InMemoryKillSwitchStore, KillSwitch

Scenario = Literal["clean", "researcher_malformed", "kill_switch"]
SCENARIOS: tuple[Scenario, ...] = ("clean", "researcher_malformed", "kill_switch")

CYCLE = date(2026, 11, 18)
CUTOFF = date(2026, 11, 17)
STRATEGY_ID = "stub-ls-v1"
STRATEGY_HASH = "0" * 64
PACK_BUILT = datetime(2026, 11, 18, 12, 40, tzinfo=UTC)  # 07:40 ET


@dataclass(frozen=True, slots=True, kw_only=True)
class StubRun:
    scenario: Scenario
    run: RunStamp
    artifacts: dict[ArtifactType, StoredArtifact] = field(default_factory=dict)
    outcomes: dict[ArtifactType, str] = field(default_factory=dict)
    kill_switch_active: bool = False
    approved: ApprovedList | None = None


def _meta(seat: str, context: object) -> AgentMeta:
    return AgentMeta(
        agent_id=f"stub-{seat}",
        prompt_version="stub-v1",
        model="stub",
        session_id=f"stub-session-{seat}",
        context_pack_sha256=content_hash(context),
    )


def _targets() -> tuple[SignalTarget, ...]:
    return (
        SignalTarget(
            symbol="AAPL",
            side=OrderSide.BUY,
            rank=1,
            signal_value=0.91,
            target_qty=10,
            current_qty=0,
            reference_price=350.0,
        ),
        SignalTarget(
            symbol="MSFT",
            side=OrderSide.BUY,
            rank=2,
            signal_value=0.74,
            target_qty=8,
            current_qty=0,
            reference_price=450.0,
        ),
        SignalTarget(
            symbol="TSLA",
            side=OrderSide.SELL,
            rank=1,
            signal_value=-0.88,
            target_qty=-9,
            current_qty=0,
            reference_price=400.0,
        ),
    )


def _pack() -> ContextPackIndex:
    evidence = (
        EvidenceItem(
            ref="ev-tsla-earnings",
            kind="news",
            symbol="TSLA",
            source="moomoo-news-search",
            as_of=datetime(2026, 11, 18, 11, 5, tzinfo=UTC),  # overnight, after bar cutoff
        ),
        EvidenceItem(
            ref="ev-aapl-digest",
            kind="digest",
            symbol="AAPL",
            source="moomoo-stock-digest",
            as_of=datetime(2026, 11, 17, 21, 0, tzinfo=UTC),
        ),
    )
    body = [e.model_dump(mode="json") for e in evidence]
    return ContextPackIndex(pack_sha256=content_hash(body), built_at=PACK_BUILT, evidence=evidence)


# ---------------------------------------------------------- stub agents
# Each returns raw text, as a session log would.


def _researcher_answer(scenario: Scenario, scope: tuple[str, ...]) -> str:
    if scenario == "researcher_malformed":
        return "Sure! I reviewed the names and I think TSLA looks risky this week."
    decisions = []
    for symbol in scope:
        if scenario == "clean" and symbol == "TSLA":
            decisions.append(
                {
                    "symbol": symbol,
                    "decision": "veto",
                    "veto_codes": ["earnings_event"],
                    "confidence": "high",
                    "evidence_refs": ["ev-tsla-earnings"],
                    "note": "Earnings after close today; short into the print is unhedged.",
                    "rationale": (
                        "TSLA reports after the close (ev-tsla-earnings). The signal has it as "
                        "the top short, but the last four prints moved the stock 8-12% overnight "
                        "and short interest is elevated, so a beat risks a squeeze the backtest "
                        "never sized for. Vetoing for this cycle only; it re-enters next cycle "
                        "if the signal still ranks it. Would keep it if the print were next week."
                    ),
                }
            )
        else:
            decisions.append({"symbol": symbol, "decision": "keep"})
    vetoed = scenario == "clean"
    summary = (
        f"Reviewed {len(scope)} signal-selected names against overnight news and the stock "
        "digest. "
        + (
            "AAPL and MSFT: nothing event-driven before the next rebalance. TSLA: earnings "
            "tonight, vetoed. "
            if vetoed
            else "Nothing event-driven before the next rebalance. "
        )
        + "No sector-wide or macro item justified a broader veto."
    )
    return json.dumps({"decisions": decisions, "summary": summary})


def _researcher_retry(_errors: tuple[str, ...]) -> str:
    # Still wrong: an enum value outside the contract.
    return json.dumps({"decisions": [{"symbol": "AAPL", "decision": "maybe"}]})


def _pm_answer(vetoes: tuple[str, ...]) -> str:
    rulings = [{"symbol": s, "ruling": Ruling.ACCEPT.value} for s in vetoes]
    for r in rulings:
        r["rationale"] = (
            "The veto cites a dated, symbol-specific event inside the holding period. "
            "Dropping one short leaves net exposure within 0.20, so accepting costs little."
        )
    return json.dumps(
        {
            "veto_rulings": rulings,
            "gross_scale": 1.0,
            "pause": False,
            "rationale": "No drawdown, data or execution issues in the ledger; full scale.",
            "summary": "Accepted the earnings veto; kept the book at full scale.",
        }
    )


def _auditor_answer(scenario: Scenario, plan: OrderPlan) -> str:
    verdicts = []
    for intent in plan.intents:
        if scenario == "clean" and intent.symbol == "MSFT":
            verdicts.append(
                {
                    "intent_id": intent.intent_id,
                    "verdict": "shrink",
                    "shrink_qty": 4,
                    "audit_codes": ["concentration"],
                    "note": "Halve MSFT; tech long exposure is crowded this week.",
                    "rationale": (
                        "With TSLA vetoed, the long book is AAPL and MSFT only, both mega-cap "
                        "tech. Halving MSFT keeps single-theme exposure closer to the backtest's "
                        "average while still putting most of the planned trade on."
                    ),
                }
            )
        else:
            verdicts.append({"intent_id": intent.intent_id, "verdict": "approve"})
    body: dict[str, object] = {
        "verdicts": verdicts,
        "summary": f"Reviewed {len(verdicts)} planned orders against the risk pack.",
    }
    if scenario == "kill_switch":
        body |= {
            "activate_kill_switch": True,
            "kill_code": "systemic_market_event",
            "kill_note": "Exchange-wide halt reported pre-market; stop adding risk.",
            "kill_rationale": (
                "Pre-market feeds report a market-wide halt. Fills and prices at the open "
                "cannot be trusted, and the RiskEngine's staleness check may not catch a "
                "partial reopening. Stopping new risk until Han confirms the market is normal."
            ),
        }
    return json.dumps(body)


def _executor_answer(approved: ApprovedList) -> str:
    results = [
        {"intent_id": o.order.intent_id, "status": "submitted", "broker_order_id": f"B{n:06d}"}
        for n, o in enumerate(approved.orders, start=1)
    ]
    return json.dumps({"results": results})


# ------------------------------------------------- deterministic stand-ins


def _plan(book: SignalBook, pm: PmDecision, run: RunStamp) -> OrderPlan:
    accepted = tuple(r.symbol for r in pm.veto_rulings if r.ruling is Ruling.ACCEPT)
    applied = PlanApplied(
        gross_scale=pm.gross_scale,
        pause=pm.pause,
        accepted_vetoes=accepted,
        net_rebalance_scale=1.0,
    )
    if pm.pause:
        return OrderPlan(intents=(), applied=applied)
    stamp = datetime.combine(run.cycle_date, time(13, 30), tzinfo=UTC)
    intents = []
    for t in book.targets:
        if t.symbol in accepted:
            continue
        target = t.target_qty * pm.gross_scale
        delta = target - t.current_qty
        if delta == 0:
            continue
        intents.append(
            OrderIntent(
                intent_id=deterministic_intent_id(
                    strategy_id=run.strategy_id,
                    strategy_hash=run.strategy_hash,
                    symbol=t.symbol,
                    planned_execution_date=run.cycle_date,
                    target_qty=target,
                    current_qty=t.current_qty,
                ),
                strategy_id=run.strategy_id,
                symbol=t.symbol,
                side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
                target_qty=target,
                current_qty=t.current_qty,
                delta_qty=delta,
                reference_price=t.reference_price,
                decision_timestamp=stamp,
                planned_execution_date=run.cycle_date,
                reason="stub signal rebalance",
            )
        )
    return OrderPlan(intents=tuple(intents), applied=applied)


def _engine(plan: OrderPlan) -> dict[str, RiskDecision]:
    return {
        i.intent_id: RiskDecision(
            intent_id=i.intent_id, allowed=True, checks=(), blocked_reason=None
        )
        for i in plan.intents
    }


def _broker_fills(approved: ApprovedList, report: ExecutionReport | None) -> BrokerResults:
    ids = {r.intent_id: r.broker_order_id for r in report.results} if report else {}
    return BrokerResults(
        results=tuple(
            BrokerOrderResult(
                intent_id=o.order.intent_id,
                status=BrokerOrderStatus.FILLED,
                broker_order_id=ids.get(o.order.intent_id),
                filled_quantity=o.order.quantity,
                average_fill_price=o.order.reference_price,
            )
            for o in approved.orders
        )
    )


# ------------------------------------------------------------------ run


def run_stub_cycle(
    store: ArtifactStore, scenario: Scenario, *, kill_switch: KillSwitch | None = None
) -> StubRun:
    run = RunStamp.new(
        cycle_date=CYCLE, strategy_id=STRATEGY_ID, strategy_hash=STRATEGY_HASH, data_cutoff=CUTOFF
    )
    kill_switch = kill_switch or KillSwitch(InMemoryKillSwitchStore())
    arts: dict[ArtifactType, StoredArtifact] = {}
    outcomes: dict[ArtifactType, str] = {}

    def keep(result: IngestResult) -> None:
        arts[result.artifact.envelope.artifact_type] = result.artifact
        outcomes[result.artifact.envelope.artifact_type] = result.outcome.value

    # S1 signal
    book = SignalBook(targets=_targets(), scope=("AAPL", "MSFT", "TSLA"), rebalance_due=True)
    arts[ArtifactType.SIGNAL_BOOK] = store.put_record(ArtifactType.SIGNAL_BOOK, book, run=run)

    # S2 researcher
    pack = _pack()
    ctx = ValidationContext(scope=book.scope, pack=pack)
    review_result = ingest_agent_output(
        store,
        ArtifactType.RESEARCHER_REVIEW,
        _researcher_answer(scenario, book.scope),
        ctx=ctx,
        run=run,
        meta=_meta("researcher", pack.model_dump(mode="json")),
        inputs=(ref_to(arts[ArtifactType.SIGNAL_BOOK]),),
        retry=_researcher_retry,
    )
    keep(review_result)
    review = review_result.model
    assert isinstance(review, ResearcherReview)

    # S3 PM
    vetoes = tuple(sorted(review.vetoed_symbols))
    s3_inputs = (
        ref_to(arts[ArtifactType.SIGNAL_BOOK]),
        ref_to(arts[ArtifactType.RESEARCHER_REVIEW]),
    )
    pm_result = ingest_agent_output(
        store,
        ArtifactType.PM_DECISION,
        _pm_answer(vetoes),
        ctx=ValidationContext(researcher_vetoes=vetoes),
        run=run,
        meta=_meta("pm", [a.sha256 for a in s3_inputs]),
        inputs=s3_inputs,
    )
    keep(pm_result)
    pm = pm_result.model
    assert isinstance(pm, PmDecision)

    # S4 planner
    plan = _plan(book, pm, run)
    arts[ArtifactType.ORDER_PLAN] = store.put_record(
        ArtifactType.ORDER_PLAN,
        plan,
        run=run,
        inputs=(ref_to(arts[ArtifactType.SIGNAL_BOOK]), ref_to(arts[ArtifactType.PM_DECISION])),
    )
    if not plan.intents:
        return StubRun(scenario=scenario, run=run, artifacts=arts, outcomes=outcomes)

    # S5 risk auditor
    plan_ref = ref_to(arts[ArtifactType.ORDER_PLAN])
    audit_result = ingest_agent_output(
        store,
        ArtifactType.RISK_REVIEW,
        _auditor_answer(scenario, plan),
        ctx=ValidationContext(planned_qty={i.intent_id: i.quantity for i in plan.intents}),
        run=run,
        meta=_meta("risk_auditor", plan_ref.sha256),
        inputs=(plan_ref,),
    )
    keep(audit_result)
    risk = audit_result.model
    assert isinstance(risk, RiskReview)

    # S6 gate
    active = apply_kill_request(risk, kill_switch)
    approved = merge_gate(plan, risk, _engine(plan), kill_switch_active=active)
    arts[ArtifactType.APPROVED_LIST] = store.put_record(
        ArtifactType.APPROVED_LIST,
        approved,
        run=run,
        inputs=(plan_ref, ref_to(arts[ArtifactType.RISK_REVIEW])),
    )
    approved_ref = ref_to(arts[ArtifactType.APPROVED_LIST])

    # S7 executor: sees the approved orders and nothing else
    report: ExecutionReport | None = None
    if approved.orders:
        exec_result = ingest_agent_output(
            store,
            ArtifactType.EXECUTION_REPORT,
            _executor_answer(approved),
            ctx=ValidationContext(approved_intent_ids=approved.intent_ids),
            run=run,
            meta=_meta("executor", approved_ref.sha256),
            inputs=(approved_ref,),
        )
        keep(exec_result)
        assert isinstance(exec_result.model, ExecutionReport)
        report = exec_result.model

    # S8 reconcile from the (stub) broker, never from the executor's report
    s8_inputs = (approved_ref,)
    if ArtifactType.EXECUTION_REPORT in arts:
        s8_inputs = (*s8_inputs, ref_to(arts[ArtifactType.EXECUTION_REPORT]))
    broker = _broker_fills(approved, report)
    arts[ArtifactType.BROKER_RESULTS] = store.put_record(
        ArtifactType.BROKER_RESULTS, broker, run=run, inputs=s8_inputs
    )
    recon = Reconciliation(positions_match=True, orders_match=True)
    arts[ArtifactType.RECONCILIATION] = store.put_record(
        ArtifactType.RECONCILIATION,
        recon,
        run=run,
        inputs=(approved_ref, ref_to(arts[ArtifactType.BROKER_RESULTS])),
    )

    return StubRun(
        scenario=scenario,
        run=run,
        artifacts=arts,
        outcomes=outcomes,
        kill_switch_active=active,
        approved=approved,
    )


__all__ = ["SCENARIOS", "Scenario", "StubRun", "run_stub_cycle"]
