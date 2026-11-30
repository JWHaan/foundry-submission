"""Validation, ingestion, store, gate and stub-harness tests (ARTIFACTS.md sections 6-11)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from foundry.artifacts import (
    AgentCall,
    AgentMeta,
    ArtifactConflictError,
    ArtifactIntegrityError,
    ArtifactStore,
    ArtifactType,
    BlockReason,
    ContextPackIndex,
    EvidenceItem,
    MalformedArtifact,
    OrderPlan,
    OrderVerdict,
    Outcome,
    PlanApplied,
    ResearcherReview,
    RiskReview,
    RunStamp,
    SignalBook,
    ValidationContext,
    apply_kill_request,
    default_pm_decision,
    default_researcher_review,
    ingest_agent_output,
    merge_gate,
    parse_agent_output,
    ref_to,
    retry_prompt,
)
from foundry.artifacts.schema_export import agent_schemas, envelope_schema
from foundry.artifacts.stub import run_stub_cycle
from foundry.artifacts.types import Decision, Verdict
from foundry.core.enums import OrderSide
from foundry.core.errors import SafetyError
from foundry.domain.order import OrderIntent
from foundry.domain.risk import RiskDecision
from foundry.risk.kill_switch import InMemoryKillSwitchStore, KillSwitch

REPO = Path(__file__).resolve().parents[2]
HASH = "a" * 64
BUILT = datetime(2026, 11, 18, 12, 40, tzinfo=UTC)
RR = ArtifactType.RESEARCHER_REVIEW


def _run(run_id: str = "run-1", cycle: date = date(2026, 11, 18)) -> RunStamp:
    return RunStamp(
        run_id=run_id,
        cycle_date=cycle,
        strategy_id="strat-x",
        strategy_hash=HASH,
        data_cutoff=date(2026, 11, 17),
    )


def _meta() -> AgentMeta:
    return AgentMeta(
        agent_id="a",
        prompt_version="v1",
        model="m",
        session_id="s",
        context_pack_sha256=HASH,
        tokens_in=900,
        tokens_out=120,
        cost_credits=0.4,
    )


def _pack() -> ContextPackIndex:
    return ContextPackIndex(
        pack_sha256=HASH,
        built_at=BUILT,
        evidence=(
            EvidenceItem(ref="ev-tsla", kind="news", symbol="TSLA", source="news", as_of=BUILT),
            EvidenceItem(ref="ev-macro", kind="macro", source="news", as_of=BUILT),
        ),
    )


def _researcher_ctx(scope: tuple[str, ...] = ("AAPL", "TSLA")) -> ValidationContext:
    pack = _pack()
    extra = tuple(
        EvidenceItem(ref=f"ev-{s}", kind="news", symbol=s, source="news", as_of=BUILT)
        for s in scope
    )
    return ValidationContext(
        scope=scope,
        pack=ContextPackIndex(
            pack_sha256=pack.pack_sha256,
            built_at=pack.built_at,
            evidence=(*pack.evidence, *extra),
        ),
    )


def _veto(symbol: str, ref: str | None = None) -> dict:
    return {
        "symbol": symbol,
        "decision": "veto",
        "veto_codes": ["earnings_event"],
        "confidence": "high",
        "evidence_refs": [ref if ref is not None else f"ev-{symbol}"],
    }


def _review_json(*decisions: dict) -> str:
    return json.dumps({"decisions": list(decisions)})


def _intent(symbol: str, delta: float, price: float = 100.0, current: float = 0.0) -> OrderIntent:
    return OrderIntent(
        intent_id=f"int-{symbol}",
        strategy_id="strat-x",
        symbol=symbol,
        side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
        target_qty=current + delta,
        current_qty=current,
        delta_qty=delta,
        reference_price=price,
        decision_timestamp=BUILT,
        planned_execution_date=date(2026, 11, 18),
        reason="test",
    )


def _plan(*intents: OrderIntent) -> OrderPlan:
    applied = PlanApplied(gross_scale=1.0, pause=False, accepted_vetoes=(), net_rebalance_scale=1)
    return OrderPlan(intents=intents, applied=applied)


def _allow(plan: OrderPlan) -> dict[str, RiskDecision]:
    return {
        i.intent_id: RiskDecision(
            intent_id=i.intent_id, allowed=True, checks=(), blocked_reason=None
        )
        for i in plan.intents
    }


@pytest.fixture()
def store(tmp_path: Path) -> ArtifactStore:
    return ArtifactStore(tmp_path / "ledger")


# ------------------------------------------------------------ L1 / L2 / L3


def test_l1_rejects_prose_and_reports_path() -> None:
    with pytest.raises(MalformedArtifact, match="not valid JSON"):
        parse_agent_output(RR, "I think TSLA is risky", _researcher_ctx())
    with pytest.raises(MalformedArtifact) as exc:
        parse_agent_output(
            RR, _review_json({"symbol": "AAPL", "decision": "maybe"}), _researcher_ctx()
        )
    assert any(e.startswith("decisions.0.decision") for e in exc.value.errors)


def test_l2_unmentioned_scope_is_a_keep_but_invented_names_fail() -> None:
    # Code completes coverage (11-23: a lost name on resubmission defaulted the seat).
    partial = parse_agent_output(
        RR, _review_json({"symbol": "AAPL", "decision": "keep"}), _researcher_ctx()
    )
    assert {d.symbol: d.decision.value for d in partial.decisions} == {
        "AAPL": "keep",
        "TSLA": "keep",
    }
    invented = _review_json(
        {"symbol": "AAPL", "decision": "keep"},
        {"symbol": "TSLA", "decision": "keep"},
        {"symbol": "NVDA", "decision": "keep"},
    )
    with pytest.raises(MalformedArtifact, match="not in input"):
        parse_agent_output(RR, invented, _researcher_ctx())


def test_l2_evidence_must_exist_and_match_symbol() -> None:
    unknown = _review_json({"symbol": "AAPL", "decision": "keep"}, _veto("TSLA", "ev-nope"))
    with pytest.raises(MalformedArtifact, match="not in the pack"):
        parse_agent_output(RR, unknown, _researcher_ctx())
    wrong_symbol = _review_json(_veto("AAPL", "ev-tsla"), {"symbol": "TSLA", "decision": "keep"})
    with pytest.raises(MalformedArtifact, match="belongs to TSLA"):
        parse_agent_output(RR, wrong_symbol, _researcher_ctx())
    ok = _review_json({"symbol": "AAPL", "decision": "keep"}, _veto("TSLA", "ev-tsla"))
    assert isinstance(parse_agent_output(RR, ok, _researcher_ctx()), ResearcherReview)


def test_symbol_less_pack_evidence_cannot_support_a_veto() -> None:
    raw = _review_json({"symbol": "AAPL", "decision": "keep"}, _veto("TSLA", "ev-macro"))
    with pytest.raises(MalformedArtifact, match="no symbol binding"):
        parse_agent_output(RR, raw, _researcher_ctx())


def test_mixed_scoped_and_unscoped_citations_rejected() -> None:
    decision = _veto("TSLA", "ev-tsla")
    decision["evidence_refs"].append("ev-macro")
    raw = _review_json({"symbol": "AAPL", "decision": "keep"}, decision)
    with pytest.raises(MalformedArtifact, match="no symbol binding"):
        parse_agent_output(RR, raw, _researcher_ctx())


def test_researcher_validation_without_pack_is_a_harness_error() -> None:
    with pytest.raises(ValueError, match="context pack"):
        parse_agent_output(RR, _review_json(), ValidationContext(scope=("AAPL",)))


def test_l2_pm_must_rule_on_exactly_the_vetoes() -> None:
    ctx = ValidationContext(researcher_vetoes=("TSLA",))
    with pytest.raises(MalformedArtifact, match="missing"):
        parse_agent_output(ArtifactType.PM_DECISION, {"gross_scale": 1.0}, ctx)
    extra = {
        "gross_scale": 1.0,
        "veto_rulings": [
            {"symbol": "TSLA", "ruling": "accept"},
            {"symbol": "AAPL", "ruling": "accept"},
        ],
    }
    with pytest.raises(MalformedArtifact, match="not in input"):
        parse_agent_output(ArtifactType.PM_DECISION, extra, ctx)


def test_l2_auditor_coverage_and_shrink_below_planned() -> None:
    ctx = ValidationContext(planned_qty={"i1": 10.0, "i2": 5.0})
    only_one = {"verdicts": [{"intent_id": "i1", "verdict": "approve"}]}
    with pytest.raises(MalformedArtifact, match="missing"):
        parse_agent_output(ArtifactType.RISK_REVIEW, only_one, ctx)
    not_smaller = {
        "verdicts": [
            {"intent_id": "i1", "verdict": "shrink", "shrink_qty": 10, "audit_codes": ["gap_risk"]},
            {"intent_id": "i2", "verdict": "approve"},
        ]
    }
    with pytest.raises(MalformedArtifact, match="below planned"):
        parse_agent_output(ArtifactType.RISK_REVIEW, not_smaller, ctx)


def test_l2_executor_cannot_report_unapproved_orders() -> None:
    ctx = ValidationContext(approved_intent_ids=("i1",))
    rogue = {
        "results": [
            {"intent_id": "i1", "status": "submitted", "broker_order_id": "B1"},
            {"intent_id": "i9", "status": "submitted", "broker_order_id": "B2"},
        ]
    }
    with pytest.raises(MalformedArtifact, match="not in input"):
        parse_agent_output(ArtifactType.EXECUTION_REPORT, rogue, ctx)


NINETY = tuple(f"S{n:02d}" for n in range(90))


@pytest.mark.parametrize("vetoes", [0, 5, 6, 21, 90])
def test_valid_review_keeps_every_veto_regardless_of_count(vetoes: int) -> None:
    raw = _review_json(
        *[_veto(s) for s in NINETY[:vetoes]],
        *[{"symbol": s, "decision": "keep"} for s in NINETY[vetoes:]],
    )
    model = parse_agent_output(RR, raw, _researcher_ctx(NINETY))
    assert isinstance(model, ResearcherReview)
    assert model.vetoed_symbols == frozenset(NINETY[:vetoes])


def test_ninety_name_scope_is_completed_by_code_and_extras_fail() -> None:
    keep = [{"symbol": s, "decision": "keep"} for s in NINETY]
    parse_agent_output(RR, _review_json(*keep), _researcher_ctx(NINETY))
    vetoless = parse_agent_output(RR, _review_json(*keep[:3]), _researcher_ctx(NINETY))
    assert [d.symbol for d in vetoless.decisions][3:] == list(NINETY[3:])
    extra = [*keep, {"symbol": "ZZZ", "decision": "keep"}]
    with pytest.raises(MalformedArtifact, match="not in input"):
        parse_agent_output(RR, _review_json(*extra), _researcher_ctx(NINETY))


def test_over_cap_review_still_checks_citations() -> None:
    scope = NINETY[:6]
    raw = _review_json(*[_veto(s, ref=f"ev-{s.lower()}-missing") for s in scope[:6]])
    with pytest.raises(MalformedArtifact, match="not in the pack"):
        parse_agent_output(RR, raw, _researcher_ctx(scope))


# --------------------------------------------------------------- ingest


def test_ingest_valid_first_time(store: ArtifactStore) -> None:
    raw = _review_json(
        {"symbol": "AAPL", "decision": "keep"}, {"symbol": "TSLA", "decision": "keep"}
    )
    result = ingest_agent_output(store, RR, raw, ctx=_researcher_ctx(), run=_run(), meta=_meta())
    call = result.artifact.envelope.agent_call
    assert result.outcome is Outcome.VALID and call is not None
    assert call.attempts == 1 and call.tokens_in == 900
    assert len(call.raw_refs) == 1 and (store.root / call.raw_refs[0]).read_text() == raw


def test_ingest_retry_sends_errors_only_and_can_recover(store: ArtifactStore) -> None:
    seen: list[tuple[str, ...]] = []

    def retry(errors: tuple[str, ...]) -> str:
        seen.append(errors)
        return _review_json(
            {"symbol": "AAPL", "decision": "keep"}, {"symbol": "TSLA", "decision": "keep"}
        )

    result = ingest_agent_output(
        store, RR, "not json", ctx=_researcher_ctx(), run=_run(), meta=_meta(), retry=retry
    )
    assert result.outcome is Outcome.VALID_AFTER_RETRY and result.attempts == 2
    assert len(seen) == 1 and "not valid JSON" in seen[0][0]
    assert "Do not change any decision" in retry_prompt(seen[0])
    raw_refs = result.artifact.envelope.agent_call.raw_refs
    assert (store.root / raw_refs[0]).read_text() == "not json"
    assert len(raw_refs) == 2


def test_ingest_defaults_after_second_failure(store: ArtifactStore) -> None:
    result = ingest_agent_output(
        store,
        RR,
        "nope",
        ctx=_researcher_ctx(),
        run=_run(),
        meta=_meta(),
        retry=lambda _e: "still nope",
    )
    assert result.outcome is Outcome.DEFAULTED and result.attempts == 2
    assert result.model.decisions == default_researcher_review(("AAPL", "TSLA")).decisions
    assert result.errors
    assert result.model.summary.startswith("Safe default applied after 2 attempt(s)")
    assert store.rows("run-1")[0]["outcome"] == "defaulted"
    raw_dir = store.root / "artifacts" / "2026-11-18" / "run-1" / "raw"
    assert sorted(p.name for p in raw_dir.iterdir()) == [
        "S2_researcher_review_1.txt",
        "S2_researcher_review_2.txt",
    ]


def test_ingest_no_response_defaults_without_retry(store: ArtifactStore) -> None:
    calls: list[object] = []
    result = ingest_agent_output(
        store,
        ArtifactType.RISK_REVIEW,
        None,
        ctx=ValidationContext(planned_qty={"i1": 3.0}),
        run=_run(),
        meta=_meta(),
        retry=lambda e: calls.append(e),
    )
    assert result.outcome is Outcome.DEFAULTED and not calls
    review = result.model
    assert isinstance(review, RiskReview) and not review.activate_kill_switch
    assert all(v.verdict is Verdict.REJECT for v in review.verdicts)


def test_ingest_stores_over_cap_review_as_valid_with_all_vetoes(store: ArtifactStore) -> None:
    scope = NINETY[:21]
    raw = _review_json(*[_veto(s) for s in scope])
    result = ingest_agent_output(
        store, RR, raw, ctx=_researcher_ctx(scope), run=_run(), meta=_meta()
    )
    assert result.outcome is Outcome.VALID and result.attempts == 1
    assert len(result.model.vetoed_symbols) == 21


# ---------------------------------------------------------------- store


def test_same_payload_on_two_days_is_two_artifacts(store: ArtifactStore) -> None:
    review = default_researcher_review(("AAPL", "MSFT"))
    a = store.put_model(RR, review, run=_run("run-a", date(2026, 11, 18)), agent_call=_call())
    b = store.put_model(RR, review, run=_run("run-b", date(2026, 11, 19)), agent_call=_call())
    assert a.envelope.artifact_id != b.envelope.artifact_id
    assert a.envelope.payload_sha256 == b.envelope.payload_sha256


def _call() -> AgentCall:
    return AgentCall(
        agent_id="a",
        prompt_version="v1",
        model="m",
        session_id="s",
        context_pack_sha256=HASH,
        attempts=1,
        outcome=Outcome.VALID,
    )


def test_same_slot_rewrite_is_noop_but_different_content_conflicts(store: ArtifactStore) -> None:
    first = store.put_model(RR, default_researcher_review(("A",)), run=_run(), agent_call=_call())
    again = store.put_model(RR, default_researcher_review(("A",)), run=_run(), agent_call=_call())
    assert again.envelope.artifact_id == first.envelope.artifact_id
    with pytest.raises(ArtifactConflictError):
        store.put_model(RR, default_researcher_review(("B",)), run=_run(), agent_call=_call())
    assert len(store.rows("run-1")) == 1


def test_agent_seats_need_an_agent_call_and_the_right_model(store: ArtifactStore) -> None:
    with pytest.raises(ValueError, match="agent_call"):
        store.put_model(RR, default_researcher_review(("A",)), run=_run())
    with pytest.raises(TypeError):
        store.put_model(ArtifactType.PM_DECISION, default_researcher_review(("A",)), run=_run())


def test_tampered_payload_is_detected(store: ArtifactStore) -> None:
    art = store.put_model(RR, default_researcher_review(("A",)), run=_run(), agent_call=_call())
    path = store.root / store.rows()[0]["path"]
    body = json.loads(path.read_text())
    body["payload"]["decisions"][0]["decision"] = "veto"
    path.write_text(json.dumps(body))
    with pytest.raises(ArtifactIntegrityError, match="payload"):
        store.get(art.envelope.artifact_id)
    with pytest.raises(ArtifactIntegrityError):
        store.verify_all()


def test_unindexed_file_fails_startup_check(store: ArtifactStore) -> None:
    store.put_model(RR, default_researcher_review(("A",)), run=_run(), agent_call=_call())
    stray = store.root / "artifacts" / "2026-11-18" / "run-1" / "S9_stray.json"
    stray.write_text("{}")
    with pytest.raises(ArtifactIntegrityError, match="not in the index"):
        store.verify_all()


def test_inputs_must_match_stored_hashes(store: ArtifactStore) -> None:
    book = store.put_record(
        ArtifactType.SIGNAL_BOOK, SignalBook(targets=(), scope=(), rebalance_due=False), run=_run()
    )
    good = ref_to(book)
    art = store.put_model(
        RR, default_researcher_review(("A",)), run=_run(), inputs=(good,), agent_call=_call()
    )
    assert store.find_inputs(art)[0].envelope.artifact_id == book.envelope.artifact_id
    bad = good.model_copy(update={"sha256": "f" * 64})
    with pytest.raises(ArtifactIntegrityError, match="hash"):
        store.put_model(
            ArtifactType.PM_DECISION,
            default_pm_decision(),
            run=_run(),
            inputs=(bad,),
            agent_call=_call(),
        )


# ----------------------------------------------------------------- gate


def _review(*verdicts: OrderVerdict, kill: bool = False) -> RiskReview:
    extra = (
        {"activate_kill_switch": True, "kill_code": "other", "kill_note": "test"} if kill else {}
    )
    return RiskReview(verdicts=verdicts, **extra)


def test_gate_auditor_binds_down_and_coerces_small_shrinks() -> None:
    plan = _plan(_intent("AAPL", 10, price=100), _intent("MSFT", 10, price=100))
    review = _review(
        OrderVerdict(
            intent_id="int-AAPL", verdict=Verdict.SHRINK, shrink_qty=6, audit_codes=("gap_risk",)
        ),
        OrderVerdict(
            intent_id="int-MSFT", verdict=Verdict.SHRINK, shrink_qty=4, audit_codes=("gap_risk",)
        ),
    )
    approved = merge_gate(plan, review, _allow(plan), kill_switch_active=False)
    assert [(o.order.symbol, o.order.quantity, o.planned_qty) for o in approved.orders] == [
        ("AAPL", 6.0, 10.0)
    ]
    assert approved.orders[0].order.remark == "int-AAPL"
    assert [(b.symbol, b.reason) for b in approved.blocked] == [
        ("MSFT", BlockReason.COERCED_REJECT)
    ]


def test_gate_full_exit_below_minimum_notional_is_approved() -> None:
    plan = _plan(_intent("AAPL", -2, price=220, current=2))  # $440 full exit
    review = _review(OrderVerdict(intent_id="int-AAPL", verdict=Verdict.APPROVE))
    approved = merge_gate(plan, review, _allow(plan), kill_switch_active=False)
    assert [(o.order.symbol, o.order.side, o.order.quantity) for o in approved.orders] == [
        ("AAPL", OrderSide.SELL, 2.0)
    ]
    assert not approved.blocked


def test_gate_small_full_cover_of_a_short_is_approved() -> None:
    plan = _plan(_intent("AAPL", 2, price=220, current=-2))
    review = _review(OrderVerdict(intent_id="int-AAPL", verdict=Verdict.APPROVE))
    approved = merge_gate(plan, review, _allow(plan), kill_switch_active=False)
    assert [(o.order.side, o.order.quantity) for o in approved.orders] == [(OrderSide.BUY, 2.0)]


def test_gate_minimum_notional_still_binds_everything_but_unshrunk_full_exits() -> None:
    plan = _plan(
        _intent("AAPL", -4, price=220, current=4),  # full exit, shrunk by the auditor
        _intent("MSFT", -2, price=220, current=10),  # partial trim under the minimum
        _intent("TSLA", 2, price=220),  # opening buy under the minimum
    )
    review = _review(
        OrderVerdict(
            intent_id="int-AAPL", verdict=Verdict.SHRINK, shrink_qty=2, audit_codes=("gap_risk",)
        ),
        OrderVerdict(intent_id="int-MSFT", verdict=Verdict.APPROVE),
        OrderVerdict(intent_id="int-TSLA", verdict=Verdict.APPROVE),
    )
    approved = merge_gate(plan, review, _allow(plan), kill_switch_active=False)
    assert not approved.orders
    assert [(b.symbol, b.reason) for b in approved.blocked] == [
        ("AAPL", BlockReason.COERCED_REJECT),
        ("MSFT", BlockReason.COERCED_REJECT),
        ("TSLA", BlockReason.COERCED_REJECT),
    ]


def test_gate_small_full_exit_still_needs_the_auditor_and_the_engine() -> None:
    plan = _plan(
        _intent("AAPL", -2, price=220, current=2), _intent("MSFT", -2, price=220, current=2)
    )
    review = _review(
        OrderVerdict(intent_id="int-AAPL", verdict=Verdict.REJECT, audit_codes=("liquidity",)),
        OrderVerdict(intent_id="int-MSFT", verdict=Verdict.APPROVE),
    )
    approved = merge_gate(plan, review, {}, kill_switch_active=False)
    assert not approved.orders
    assert [(b.symbol, b.reason) for b in approved.blocked] == [
        ("AAPL", BlockReason.AUDITOR_REJECT),
        ("MSFT", BlockReason.ENGINE_BLOCK),
    ]


def test_gate_kill_switch_lets_only_reduce_only_through() -> None:
    plan = _plan(_intent("AAPL", 10), _intent("MSFT", -6, current=10))
    review = _review(
        OrderVerdict(intent_id="int-AAPL", verdict=Verdict.APPROVE),
        OrderVerdict(intent_id="int-MSFT", verdict=Verdict.APPROVE),
    )
    approved = merge_gate(plan, review, _allow(plan), kill_switch_active=True)
    assert [o.order.symbol for o in approved.orders] == ["MSFT"]
    assert approved.blocked[0].reason is BlockReason.KILL_SWITCH


def test_gate_blocks_on_reject_and_on_missing_engine_decision() -> None:
    plan = _plan(_intent("AAPL", 10), _intent("MSFT", 10))
    review = _review(
        OrderVerdict(intent_id="int-AAPL", verdict=Verdict.REJECT, audit_codes=("liquidity",)),
        OrderVerdict(intent_id="int-MSFT", verdict=Verdict.APPROVE),
    )
    approved = merge_gate(plan, review, {}, kill_switch_active=False)
    assert not approved.orders
    assert {b.reason for b in approved.blocked} == {
        BlockReason.AUDITOR_REJECT,
        BlockReason.ENGINE_BLOCK,
    }


def test_auditor_activates_durable_kill_switch_but_cannot_clear_it() -> None:
    switch = KillSwitch(InMemoryKillSwitchStore())
    review = _review(OrderVerdict(intent_id="i", verdict=Verdict.APPROVE), kill=True)
    assert apply_kill_request(review, switch)
    assert switch.state.activated_by == "risk_auditor"
    with pytest.raises(SafetyError):
        switch.clear(actor="risk_auditor", human_confirmed=False)


# ----------------------------------------------------------- stub harness


@pytest.mark.parametrize("scenario", ["clean", "researcher_malformed", "kill_switch"])
def test_stub_cycle_produces_a_verified_hash_chain(store: ArtifactStore, scenario) -> None:
    result = run_stub_cycle(store, scenario)
    stored = store.list_run(result.run.run_id)
    for art in stored:
        if art.envelope.artifact_type is not ArtifactType.SIGNAL_BOOK:
            assert art.envelope.inputs, f"{art.envelope.artifact_type} has no inputs"
        for ref in art.envelope.inputs:
            assert store.get(ref.artifact_id).envelope.payload_sha256 == ref.sha256
    assert store.verify_all() == len(stored)


def test_stub_clean_scenario_outcomes(store: ArtifactStore) -> None:
    result = run_stub_cycle(store, "clean")
    assert result.approved is not None
    assert {o.order.symbol: o.order.quantity for o in result.approved.orders} == {
        "AAPL": 10.0,
        "MSFT": 4.0,
    }
    assert set(result.outcomes.values()) == {"valid"}


def test_stub_malformed_researcher_defaults_and_run_continues(store: ArtifactStore) -> None:
    result = run_stub_cycle(store, "researcher_malformed")
    assert result.outcomes[ArtifactType.RESEARCHER_REVIEW] == "defaulted"
    review = ResearcherReview.model_validate(result.artifacts[RR].payload)
    assert all(d.decision is Decision.KEEP for d in review.decisions)
    assert ArtifactType.RECONCILIATION in result.artifacts


def test_stub_kill_switch_scenario_never_calls_executor(store: ArtifactStore) -> None:
    result = run_stub_cycle(store, "kill_switch")
    assert result.kill_switch_active
    assert result.approved is not None and not result.approved.orders
    assert ArtifactType.EXECUTION_REPORT not in result.artifacts


# ---------------------------------------------------------------- schemas


def test_committed_schemas_match_fresh_export() -> None:
    schemas = {**agent_schemas(), "envelope": envelope_schema()}
    for name, schema in schemas.items():
        committed = json.loads((REPO / "schemas" / f"{name}.schema.json").read_text())
        assert committed == schema, f"schemas/{name}.schema.json is stale; re-run write_schemas"


# ------------------------------------------------------- reasoning ledger


def test_rationale_is_display_only_and_bounded() -> None:
    raw = _review_json(
        {"symbol": "AAPL", "decision": "keep", "rationale": "Nothing scheduled.\nNo news."},
        {**_veto("TSLA", "ev-tsla"), "rationale": "Earnings tonight."},
    )
    review = parse_agent_output(RR, raw, _researcher_ctx())
    assert review.decisions[1].rationale == "Earnings tonight."
    too_long = _review_json(
        {"symbol": "AAPL", "decision": "keep", "rationale": "x" * 1001},
        {"symbol": "TSLA", "decision": "keep"},
    )
    with pytest.raises(MalformedArtifact, match="rationale"):
        parse_agent_output(RR, too_long, _researcher_ctx())


def test_reasoning_ledger_has_a_row_per_decision(store: ArtifactStore) -> None:
    raw = json.dumps(
        {
            "decisions": [
                {"symbol": "AAPL", "decision": "keep"},
                {**_veto("TSLA", "ev-tsla"), "rationale": "Earnings tonight."},
            ],
            "summary": "Two names, one veto.",
        }
    )
    ingest_agent_output(store, RR, raw, ctx=_researcher_ctx(), run=_run(), meta=_meta())
    rows = store.reasoning(run_id="run-1")
    assert [(r["subject"], r["action"]) for r in rows] == [
        ("AAPL", "keep"),
        ("TSLA", "veto"),
        ("cycle", "summary"),
    ]
    tsla = rows[1]
    assert tsla["symbol"] == "TSLA" and tsla["seat"] == "researcher" and tsla["model"] == "m"
    assert tsla["codes"] == ["earnings_event"] and tsla["evidence_refs"] == ["ev-tsla"]
    assert tsla["confidence"] == "high" and tsla["rationale"] == "Earnings tonight."
    assert len(tsla["raw_refs"]) == 1 and tsla["session_id"] == "s"
    assert rows[2]["symbol"] is None and rows[2]["rationale"] == "Two names, one veto."


def test_reasoning_ledger_follows_a_symbol_across_seats(store: ArtifactStore) -> None:
    run_stub_cycle(store, "clean")
    msft = store.reasoning(symbol="MSFT")
    assert [(r["seat"], r["action"]) for r in msft] == [
        ("researcher", "keep"),
        ("risk_auditor", "shrink_to_4"),
        ("executor", "submitted"),
    ]
    assert "mega-cap tech" in msft[1]["rationale"]


def test_reasoning_ledger_records_kill_switch_and_gate_blocks(store: ArtifactStore) -> None:
    run_stub_cycle(store, "kill_switch")
    kill = store.reasoning(subject="kill_switch")
    assert kill[0]["action"] == "activate" and "market-wide halt" in kill[0]["rationale"]
    blocked = store.reasoning(seat="risk_gate")
    assert {r["symbol"] for r in blocked} == {"AAPL", "MSFT", "TSLA"}
    assert all(r["codes"] == ["kill_switch"] for r in blocked)


def test_reasoning_ledger_rebuilds_from_artifacts(store: ArtifactStore) -> None:
    run_stub_cycle(store, "clean")
    before = store.reasoning()
    assert store.rebuild_reasoning() == len(before)
    assert store.reasoning() == before
