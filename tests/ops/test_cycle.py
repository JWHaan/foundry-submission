"""Offline orchestration, restart and failure-policy regression tests."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import (
    BROKER_ORDER_PREFIX,
    CUTOFF,
    CYCLE,
    ET,
    BrokerFacts,
    FakeBrokerReader,
    FakeClock,
    FakeOrderPlanner,
    FakeReconciler,
    FakeSignalBookBuilder,
    approved_from_plan,
    fake_pack,
    fake_quote,
    paper_account,
    seat_agents,
    seat_specs,
    signal_book,
)

from foundry.artifacts.contracts import PmDecision, ResearcherReview, VetoRuling
from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.pack import ContextPackIndex, EvidenceItem
from foundry.artifacts.records import (
    ApprovedOrder,
    OrderPlan,
    PlanApplied,
    record_from_json,
    record_to_json,
)
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType, Ruling
from foundry.broker.reader import BrokerReadError
from foundry.cloud.execution_contract import build_instructions
from foundry.cloud.fake import FakeQoder, mcp_call, submit, thinking
from foundry.cloud.gate_confirm import UnlimitedLimiter
from foundry.cloud.runner import SeatRunner, SeatSlotConflict
from foundry.core.config import Settings
from foundry.core.enums import BrokerOrderStatus, OrderSide, StrategyStatus
from foundry.core.ids import content_hash
from foundry.domain.order import BrokerOrderResult, BrokerPosition, OrderIntent, PaperOrder
from foundry.domain.reconciliation import Reconciliation
from foundry.domain.risk import RiskContext, RiskDecision
from foundry.domain.strategy import FrozenStrategy
from foundry.ops.cycle import CycleRunner
from foundry.ops.interfaces import VETO_CAP, CycleChecks, CycleConfig
from foundry.ops.pricing import marketable_limits
from foundry.ops.stop import FailureClass, GateBuildError, StopStage, failure_class
from foundry.portfolio.planner import SettingsOrderPlanner, plan_orders
from foundry.risk.kill_switch import KillSwitch
from foundry.risk.kill_switch_store import SqliteKillSwitchStore
from foundry.risk.policy import RiskPolicy


class FakeLimiter:
    def __init__(self):
        self.calls = []

    def acquire(self, now):
        self.calls.append(now)
        return None


class FakeRuntime:
    def __init__(self, clock):
        self.clock = clock
        policy = RiskPolicy.from_settings(Settings())
        self.frozen = FrozenStrategy(
            strategy_id="cycle-test",
            version=1,
            source_candidate_id="test-candidate",
            signal_dsl={"signal": "test"},
            canonical_signal="test",
            universe_spec={},
            portfolio_spec={},
            rebalance_spec={},
            execution_spec={},
            cost_spec={},
            risk_policy_id=policy.policy_id,
            risk_policy_spec=policy.spec,
            data_cutoff=CUTOFF,
            approved_by="test-human",
            approved_at=clock.now_et(),
            frozen_at=clock.now_et(),
            status=StrategyStatus.ACTIVE,
        )
        self.data_as_of = datetime(2026, 11, 17, 16, 0, tzinfo=ET)
        self.quotes_as_of = None
        self.quality_ok, self.budget_ok = True, True
        self.transitions = []
        self.risk_overrides = {}
        self.risk_calls = []
        self.submitted_count = lambda: 0
        self.quote_prices = {"AAPL": 250.0, "MSFT": 500.0}

    def strategy(self):
        return self.frozen

    def save_strategy(self, strategy, transition):
        self.frozen = strategy
        self.transitions.append(transition)

    def checks(self):
        return CycleChecks(
            data_as_of=self.data_as_of,
            quotes_as_of=self.quotes_as_of or self.clock.now_et(),
            data_quality_ok=self.quality_ok,
            budget_ok=self.budget_ok,
        )

    def quotes(self, symbols):
        now = self.clock.now_et()
        return {s: fake_quote(s, p, now) for s, p in self.quote_prices.items() if s in symbols}

    def risk_context(self, plan, *, claimed=frozenset(), deployment_phase=None):
        self.risk_calls.append((frozenset(claimed), deployment_phase))
        notionals = {i.symbol: i.target_qty * i.reference_price for i in plan.intents}
        context = RiskContext(
            strategy_status=self.frozen.status,
            is_paper_environment=True,
            data_is_fresh=True,
            market_session_valid=True,
            universe=frozenset({"AAPL", "MSFT"}),
            portfolio_value=100_000,
            projected_position_notionals=notionals,
            projected_gross_exposure=sum(abs(n) for n in notionals.values()) / 100_000,
            projected_net_exposure=sum(notionals.values()) / 100_000,
            cycle_turnover=sum(i.quantity * i.reference_price for i in plan.intents) / 100_000,
            available_buying_power=10_000,
            projected_buy_notional=2000,
            projected_position_count=len(plan.intents),
            orders_submitted_today=self.submitted_count(),
            market_caps={"AAPL": 3e12, "MSFT": 3e12},
            us_listed_symbols=frozenset({"AAPL", "MSFT"}),
            available_short_buying_power=10_000,
        )
        context = replace(context, **self.risk_overrides)
        if deployment_phase is not None:
            # As LiveRuntimeControls: a persisted phase wins over the live book.
            context = replace(context, deployment_phase=deployment_phase)
        return context


SCOPE = ("AAPL", "MSFT")


def expected_policy(variants, config, vetoes, scope=SCOPE):
    """The PM's effective decision the harness should derive, for building scripts.

    Mirrors ops/policy.py by hand so a harness bug cannot hide behind its own output.
    """

    research = variants.get("researcher", "valid")
    degraded = research in {"defaulted", "timed_out"}
    raw = tuple(scope) if research == "over_veto_cap" else tuple(vetoes)
    over = not degraded and len(raw) > config.veto_cap
    effective = () if (degraded or over) else raw
    ceiling = 1.0
    if degraded:
        ceiling = min(ceiling, config.degraded_researcher_max_scale)
    if over:
        ceiling = min(ceiling, config.over_cap_max_scale)
    return effective, ceiling, degraded


def make_cycle(
    tmp_path,
    *,
    variants=None,
    config=None,
    limiter=None,
    plan=None,
    vetoes=(),
    pack=None,
    planner=None,
    positions=(),
    settings=None,
    approved=None,
    book=None,
):
    book = book or signal_book()
    variants = variants or {}
    config = config or CycleConfig()
    clock = FakeClock()
    runtime = FakeRuntime(clock)
    stamp = RunStamp(
        run_id="script-inputs",
        cycle_date=CYCLE,
        strategy_id=runtime.frozen.strategy_id,
        strategy_hash=runtime.frozen.strategy_hash,
        data_cutoff=CUTOFF,
    )
    effective, ceiling, degraded = expected_policy(variants, config, vetoes, book.scope)
    planned_vetoes = () if variants.get("pm") in {"defaulted", "timed_out"} else effective
    pm = PmDecision(
        veto_rulings=tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in planned_vetoes),
        gross_scale=ceiling,
    )
    if plan is None:
        plan = FakeOrderPlanner().plan(
            book=book, pm=pm, run=stamp, positions=positions, entries_frozen=degraded
        )
    broker = FakeBrokerReader(BrokerFacts(account=paper_account(), positions=tuple(positions)))
    store = ArtifactStore(tmp_path)
    # The Researcher script gets the raw vetoes; the PM script only ever gets the effective set.
    api = FakeQoder(
        seat_agents(
            scope=book.scope,
            vetoes=tuple(vetoes),
            pm_vetoes=effective,
            plan=plan,
            approved=approved,
            variants=variants,
        ),
        now=clock.now_et,
    )

    def broker_orders(session):
        assert session == CYCLE
        received = {}
        for cloud in api._sessions.values():
            allowed = {
                e["tool_use_id"]
                for e in cloud.sent_events
                if e["type"] == "user.tool_confirmation" and e["result"] == "allow"
            }
            for event in cloud.log:
                if event.get("name") == "sim_trade_input_order" and event["id"] in allowed:
                    args = event["input"]
                    received[args["text"]] = BrokerOrderResult(
                        intent_id=args["text"],
                        status=BrokerOrderStatus.FILLED,
                        broker_order_id=f"broker-{len(received)}",
                        filled_quantity=float(args["qty"]),
                        average_fill_price=float(args["price"]),
                        received_at=clock.now_et(),
                    )
        return tuple(received.values())

    broker.order_source = broker_orders
    runtime.submitted_count = lambda: len(broker_orders(CYCLE))
    seats = seat_specs(variants)
    seat_runner = SeatRunner(
        api,
        store,
        clock=clock.monotonic,
        now=clock.now_et,
        sleep=clock.sleep,
        watchdog=False,
    )
    kill_path = tmp_path / "kill.sqlite"
    kill_switch = KillSwitch(SqliteKillSwitchStore.create(kill_path))
    kwargs = dict(
        store=store,
        builder=FakeSignalBookBuilder(book),
        planner=planner or FakeOrderPlanner(),
        broker=broker,
        reconciler=FakeReconciler(),
        runtime=runtime,
        clock=clock,
        kill_switch=kill_switch,
        account=paper_account(),
        limiter=limiter or FakeLimiter(),
        seat_runner=seat_runner,
        seats=seats,
        pack=pack or fake_pack(book.scope),
        data_cutoff=CUTOFF,
        settings=settings or Settings(),
        config=config,
        sleep=clock.sleep,
    )
    return SimpleNamespace(
        runner=CycleRunner(**kwargs),
        kwargs=kwargs,
        api=api,
        clock=clock,
        runtime=runtime,
        broker=broker,
        store=store,
        plan=plan,
    )


def payload(harness, artifact_type):
    artifact = harness.runner.artifacts[artifact_type]
    return record_from_json(artifact.payload, artifact_type)


def sessions(harness, seat):
    return [s for s in harness.api._sessions.values() if s.agent_id == seat]


def confirmations(harness):
    return [
        e
        for s in harness.api._sessions.values()
        for e in s.sent_events
        if e["type"] == "user.tool_confirmation"
    ]


def test_happy_path_validates_every_stage_and_broker_truth(tmp_path):
    h = make_cycle(tmp_path)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    assert h.store.verify_all() == 9
    assert set(h.runner.artifacts) == set(ArtifactType)
    assert h.store.reasoning(run_id=summary["run_id"])
    assert summary["seat_health"] == dict.fromkeys(
        ["researcher", "pm", "risk_auditor", "executor"],
        "valid",
    )
    assert len(confirmations(h)) == 2
    assert all(e["result"] == "allow" for e in confirmations(h))
    assert all(t.hour == 9 and t.minute == 35 for t in h.runner.limiter.calls)
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert all(len(o.engine.checks) == 23 for o in approved.orders)
    results = payload(h, ArtifactType.BROKER_RESULTS).results
    assert {r.broker_order_id for r in results} == {"broker-0", "broker-1"}
    with sqlite3.connect(tmp_path / "execution.sqlite") as db:
        ids = db.execute("SELECT broker_order_id FROM execution_claims").fetchall()
    assert {row[0] for row in ids} == {"broker-0", "broker-1"}
    message = json.loads(sessions(h, "executor")[0].sent_events[0]["content"][0]["text"])
    assert "artifacts" not in message
    assert "blocked" not in message
    assert message["seat_health"]["risk_auditor"] == "valid"


def test_repeat_completed_cycle_does_not_call_any_seat(tmp_path):
    h = make_cycle(tmp_path)
    first = h.runner.run()
    count = len(h.api._sessions)
    h.runner = CycleRunner(**h.kwargs)
    assert h.runner.run()["run_id"] == first["run_id"]
    assert len(h.api._sessions) == count
    assert h.store.verify_all() == 9


@pytest.mark.parametrize("after_allow", [False, True])
def test_s7_crash_restart_reconciles_without_any_resubmission(tmp_path, after_allow):
    h = make_cycle(tmp_path)
    if after_allow:
        original = h.runner._confirm

        def crash(event):
            assert original(event)[0]
            raise SystemExit("lost confirmation response")

        h.runner._confirm = crash
    else:

        def crash():
            raise SystemExit("crashed just after S7 started")

        h.runner.s7 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    assert h.runner.progress.state(h.runner.stamp.run_id)["S7"].status == "started"
    count = len(h.api._sessions)
    # A late restart and an active switch must not prevent read-only recovery.
    h.clock.advance(3600)
    h.runner.kill_switch.activate(actor="test", reason="stop after crash")
    h.runner = CycleRunner(**h.kwargs)
    summary = h.runner.run()
    assert summary["reason"] == "s7_recovery", summary
    assert summary["stages"]["S8"]["status"] == "done"
    assert len(h.api._sessions) == count
    assert len(h.runner.limiter.calls) == int(after_allow)
    assert payload(h, ArtifactType.BROKER_RESULTS).results == ()
    assert payload(h, ArtifactType.RECONCILIATION).clean
    h.store.verify_all()


def _stamp() -> RunStamp:
    """The stamp the runner will use: same strategy identity, so intent IDs line up."""

    frozen = FakeRuntime(FakeClock()).frozen
    return RunStamp(
        run_id="plan-inputs",
        cycle_date=CYCLE,
        strategy_id=frozen.strategy_id,
        strategy_hash=frozen.strategy_hash,
        data_cutoff=CUTOFF,
    )


def real_plan(positions=(), *, scale=1.0, entries_frozen=False, vetoes=()) -> OrderPlan:
    """What the real planner emits for the fixture book; scripts and the runner must agree."""

    pm = PmDecision(
        veto_rulings=tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in vetoes),
        gross_scale=scale,
    )
    plan, _ = plan_orders(
        signal_book(),
        pm,
        _stamp(),
        tuple(positions),
        Settings(),
        datetime(2026, 11, 18, 7, 30, tzinfo=ET),
        entries_frozen=entries_frozen,
    )
    return plan


def real_planner() -> SettingsOrderPlanner:
    return SettingsOrderPlanner(Settings(), FakeClock())


def restricted(plan: OrderPlan, keep_ids) -> OrderPlan:
    return replace(plan, intents=tuple(i for i in plan.intents if i.intent_id in keep_ids))


def pack_built(at: datetime, sha: str) -> ContextPackIndex:
    """The fixture evidence under a chosen build time and identity (no item after ``at``)."""

    evidence = tuple(
        EvidenceItem(
            ref=e.ref,
            kind=e.kind,
            symbol=e.symbol,
            source=e.source,
            as_of=min(e.as_of, at),
        )
        for e in fake_pack().evidence
    )
    return ContextPackIndex(pack_sha256=sha, built_at=at, evidence=evidence)


@pytest.mark.parametrize("variant", ["timed_out", "defaulted"])
def test_degraded_researcher_freezes_entries_and_caps_scale(tmp_path, variant):
    h = make_cycle(tmp_path, variants={"researcher": variant})
    summary = h.runner.run()
    # A flat book opens nothing while entries are frozen: a hold day, reconciled by S8.
    assert (summary["status"], summary["reason"]) == ("completed", "no_orders"), summary
    health = "timed-out" if variant == "timed_out" else "defaulted"
    assert summary["seat_health"]["researcher"] == health
    message = json.loads(sessions(h, "pm")[0].sent_events[0]["content"][0]["text"])
    assert message["coverage_missing"] is True
    assert message["entries_frozen"] is True
    assert message["gross_scale_cap"] == 0.5
    assert message["seat_health"]["researcher"] == health
    derived = message["artifacts"]["researcher_review"]
    assert [(d["symbol"], d["decision"]) for d in derived["decisions"]] == [
        (s, "keep") for s in SCOPE
    ]
    assert derived["summary"].startswith("HARNESS-DERIVED")
    research = summary["policy"]["research"]
    assert research["entries_frozen"] is True and research["vetoes"] == []
    assert research["gross_scale_ceiling"] == 0.5
    assert summary["policy"]["s4"]["scale_ceiling"] == 0.5
    assert h.runner.planner.entries_frozen_calls == [True]
    assert h.runner.planner.pm_decisions[0].gross_scale == 0.5
    assert h.store.verify_all() == 6


def test_retried_health_travels_downstream(tmp_path):
    h = make_cycle(tmp_path, variants={"pm": "retried"})
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert result["seat_health"]["pm"] == "retried"
    message = json.loads(sessions(h, "risk_auditor")[0].sent_events[0]["content"][0]["text"])
    assert message["seat_health"]["pm"] == "retried"


@pytest.mark.parametrize("variant", ["timed_out", "defaulted"])
def test_pm_failure_uses_full_s1_sizing_without_pause(tmp_path, variant):
    h = make_cycle(tmp_path, variants={"pm": variant})
    result = h.runner.run()
    assert result["status"] == "completed", result
    plan = payload(h, ArtifactType.ORDER_PLAN)
    assert plan.applied.gross_scale == 1.0 and not plan.applied.pause
    assert plan.applied.accepted_vetoes == ()
    # Deterministic S1 sizing at full scale: AAPL target 4, MSFT target 2.
    assert {i.symbol: i.target_qty for i in plan.intents} == {"AAPL": 4.0, "MSFT": 2.0}
    pm_seat = h.runner.planner.pm_decisions[0]
    assert pm_seat.gross_scale == 1.0 and pm_seat.pause is False and pm_seat.veto_rulings == ()
    # The stored default is untouched; only the effective decision changes.
    assert h.runner.artifacts[ArtifactType.PM_DECISION].payload["gross_scale"] == 0.5
    assert result["policy"]["effective_pm"]["pause"] is False
    assert sessions(h, "executor") and h.runner.limiter.calls
    h.store.verify_all()


@pytest.mark.parametrize("variant", ["timed_out", "defaulted"])
def test_pm_failure_drops_researcher_vetoes_and_preserves_raw_review(tmp_path, variant):
    h = make_cycle(tmp_path, variants={"pm": variant}, vetoes=("MSFT",))
    result = h.runner.run()
    assert result["status"] == "completed", result
    plan = payload(h, ArtifactType.ORDER_PLAN)
    assert plan.applied.accepted_vetoes == ()
    assert {i.symbol: i.target_qty for i in plan.intents} == {"AAPL": 4.0, "MSFT": 2.0}
    assert plan.applied.gross_scale == 1.0
    assert h.runner._load(ArtifactType.RESEARCHER_REVIEW).vetoed_symbols == frozenset({"MSFT"})
    assert result["policy"]["effective_pm"]["veto_rulings"] == []
    assert result["seat_health"]["risk_auditor"] == "valid"
    assert result["seat_health"]["executor"] == "valid"
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert {o.order.symbol for o in approved.orders} == {"AAPL", "MSFT"}


@pytest.mark.parametrize("variant", ["timed_out", "defaulted"])
def test_auditor_failure_rejects_entries_and_never_kills(tmp_path, variant):
    h = make_cycle(tmp_path, variants={"risk_auditor": variant})
    result = h.runner.run()
    assert result["status"] == "completed", result
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert not approved.orders and len(approved.blocked) == 2
    assert not sessions(h, "executor")
    assert not h.runner.limiter.calls
    assert not approved.kill_switch_active and not h.runner.kill_switch.active
    late = result["policy"]["late"]
    assert late["effective_scale"] == 0.5 and late["eligible"] == []
    assert late["kill_requested"] is False


@pytest.mark.parametrize("variant", ["timed_out", "defaulted"])
def test_auditor_failure_keeps_vetoed_exits_and_rejects_entries(tmp_path, variant):
    # AAPL is held and vetoed: its planned exit targets zero, inside the zero late bound, so
    # it stays eligible. MSFT is a new entry: rejected with an audit code, never approved.
    held = (BrokerPosition(symbol="AAPL", quantity=40.0, market_price=250.0),)
    plan = real_plan(held, vetoes=("AAPL",))
    exit_intent = next(i for i in plan.intents if i.symbol == "AAPL")
    assert exit_intent.target_qty == 0.0 and exit_intent.reason == "veto_exit"
    h = make_cycle(
        tmp_path,
        variants={"risk_auditor": variant},
        vetoes=("AAPL",),
        positions=held,
        plan=plan,
        planner=real_planner(),
        approved=approved_from_plan(restricted(plan, {exit_intent.intent_id})),
    )
    result = h.runner.run()
    assert result["status"] == "completed", result
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert [(o.order.symbol, o.order.quantity) for o in approved.orders] == [("AAPL", 40.0)]
    assert [b.symbol for b in approved.blocked] == ["MSFT"]
    late = result["policy"]["late"]
    assert late["eligible"] == [exit_intent.intent_id]
    assert result["effective_risk_review"]["activate_kill_switch"] is False


@pytest.mark.parametrize("veto_count", [5, 6, 90])
def test_ninety_name_book_veto_boundary_through_s6(tmp_path, veto_count):
    template = signal_book()
    scope = tuple(f"NAME{i:02}" for i in range(90))
    book = replace(
        template,
        scope=scope,
        targets=tuple(
            replace(
                template.targets[0],
                symbol=symbol,
                rank=i + 1,
                side=OrderSide.BUY if i < 45 else OrderSide.SELL,
                target_qty=10 if i < 45 else -10,
                reference_price=100.0,
            )
            for i, symbol in enumerate(scope)
        ),
    )
    effective_vetoes = scope[:veto_count] if veto_count <= 5 else ()
    scale = 1.0 if veto_count <= 5 else 0.5
    pm = PmDecision(
        veto_rulings=tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in effective_vetoes),
        gross_scale=scale,
    )
    plan, _ = plan_orders(book, pm, _stamp(), (), Settings(), FakeClock().now_et())
    h = make_cycle(
        tmp_path,
        book=book,
        plan=plan,
        planner=real_planner(),
        vetoes=scope[:veto_count],
        config=CycleConfig(no_executor=True),
    )
    h.runtime.risk_overrides.update(
        universe=frozenset(scope),
        market_caps=dict.fromkeys(scope, 3e12),
        us_listed_symbols=frozenset(scope),
        available_buying_power=100_000,
        available_short_buying_power=100_000,
        projected_buy_notional=sum(
            i.quantity * 100 for i in plan.intents if i.side is OrderSide.BUY
        ),
        projected_short_notional=sum(
            i.quantity * 100 for i in plan.intents if i.side is OrderSide.SELL
        ),
        deployment_phase=True,
    )
    result = h.runner.run()
    assert result["reason"] == "no_executor", result
    assert all(result["seat_health"][s] == "valid" for s in ("researcher", "pm", "risk_auditor"))
    raw = h.runner._load(ArtifactType.RESEARCHER_REVIEW)
    assert len(raw.decisions) == 90 and len(raw.vetoed_symbols) == veto_count
    actual = payload(h, ArtifactType.ORDER_PLAN)
    assert actual.applied.accepted_vetoes == effective_vetoes
    assert actual.applied.gross_scale == scale
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert len(approved.orders) == 90 - len(effective_vetoes)
    assert not approved.blocked
    assert result["policy"]["research"]["reasons"] == (["veto_over_cap"] if veto_count > 5 else [])
    assert not sessions(h, "executor")


def test_over_veto_cap_drops_every_veto_and_halves_scale_without_halting(tmp_path):
    h = make_cycle(
        tmp_path, variants={"researcher": "over_veto_cap"}, config=CycleConfig(veto_cap=1)
    )
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert "veto_halt" not in json.dumps(result)
    research = result["policy"]["research"]
    assert research["reasons"] == ["veto_over_cap"]
    assert research["vetoes"] == [] and research["over_cap"] is True
    assert research["raw_vetoes"] == list(SCOPE)
    assert research["entries_frozen"] is False
    pm_seat = h.runner.planner.pm_decisions[0]
    assert pm_seat.gross_scale == 0.5 and pm_seat.veto_rulings == ()
    message = json.loads(sessions(h, "pm")[0].sent_events[0]["content"][0]["text"])
    assert message["coverage_missing"] is False
    assert message["gross_scale_cap"] == 0.5
    assert message["artifacts"]["researcher_review"]["summary"].startswith("HARNESS-DERIVED")
    plan = payload(h, ArtifactType.ORDER_PLAN)
    assert plan.applied.accepted_vetoes == () and plan.applied.gross_scale == 0.5
    assert {i.symbol for i in plan.intents} == {"AAPL", "MSFT"}
    # The raw review is unchanged and still lists both vetoes for audit.
    raw = ResearcherReview.model_validate(
        h.runner.artifacts[ArtifactType.RESEARCHER_REVIEW].payload
    )
    assert raw.vetoed_symbols == frozenset(SCOPE)
    assert h.runner.planner.entries_frozen_calls == [False]


def test_valid_research_then_timeout_is_degraded_not_applied(tmp_path, monkeypatch):
    h = make_cycle(tmp_path, vetoes=("MSFT",))
    run = h.runner.seat_runner.run

    def timed_out_after_valid(spec, **kwargs):
        outcome = run(spec, **kwargs)
        return replace(outcome, timed_out=True) if spec.seat == "researcher" else outcome

    monkeypatch.setattr(h.runner.seat_runner, "run", timed_out_after_valid)
    result = h.runner.run()
    assert result["seat_health"]["researcher"] == "timed-out", result
    research = result["policy"]["research"]
    assert research["raw_vetoes"] == ["MSFT"] and research["vetoes"] == []
    assert research["entries_frozen"] is True
    assert h.runner.planner.pm_decisions[0].veto_rulings == ()


def test_stale_pack_never_reaches_the_researcher_and_freezes_entries(tmp_path):
    # Built two days before the 07:30 ET start, far beyond the 1440-minute data limit.
    stale = pack_built(datetime(2026, 11, 16, 12, 0, tzinfo=UTC), "a" * 64)
    held = (BrokerPosition(symbol="AAPL", quantity=40.0, market_price=250.0),)
    plan = real_plan(held, scale=0.5, entries_frozen=True)
    h = make_cycle(tmp_path, pack=stale, positions=held, planner=real_planner(), plan=plan)
    result = h.runner.run()
    assert result["seat_health"]["researcher"] == "stale", result
    assert not sessions(h, "researcher")
    freshness = result["research_freshness"]
    assert freshness["stale"] is True and freshness["pack_sha256"] == stale.pack_sha256
    assert freshness["age_minutes"] > freshness["limit_minutes"]
    message = json.loads(sessions(h, "pm")[0].sent_events[0]["content"][0]["text"])
    assert message["entries_frozen"] is True
    assert message["artifacts"]["researcher_review"]["summary"].startswith("HARNESS-DERIVED")
    assert result["status"] == "completed", result
    plan = payload(h, ArtifactType.ORDER_PLAN)
    assert {i.symbol for i in plan.intents} == {"AAPL"}
    assert all(i.is_reduce_only for i in plan.intents)


def test_pack_stamped_after_research_start_fails_closed(tmp_path):
    future = pack_built(datetime(2026, 11, 18, 14, 0, tzinfo=UTC), "d" * 64)
    h = make_cycle(tmp_path, pack=future)
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert not sessions(h, "researcher") and not sessions(h, "pm")


def test_freshness_uses_persisted_s2_start_not_later_wall_clock(tmp_path):
    h = make_cycle(tmp_path)
    original = h.runner.s2
    expected = h.clock.now_et()

    def delayed_research():
        h.clock.advance(120)
        return original()

    h.runner.s2 = delayed_research
    result = h.runner.run()
    assert result["status"] == "completed", result
    freshness = result["research_freshness"]
    assert datetime.fromisoformat(freshness["evaluated_at"]) == expected
    assert freshness["age_minutes"] == (expected - h.kwargs["pack"].built_at).total_seconds() / 60


def test_changed_pack_build_time_fails_closed_on_resume(tmp_path):
    h = make_cycle(tmp_path)

    def crash():
        raise SystemExit("before planning")

    h.runner.s4 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    pack = h.kwargs["pack"]
    h.kwargs["pack"] = pack.model_copy(update={"built_at": pack.built_at + timedelta(minutes=1)})
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert not sessions(h, "risk_auditor") and not sessions(h, "executor")


def test_freshness_verdict_is_persisted_once_and_reused_on_resume(tmp_path):
    h = make_cycle(tmp_path)

    def crash():
        raise SystemExit("before planner output")

    h.runner.s4 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    first = h.runner.progress.summary(h.runner.stamp.run_id)["research_freshness"]
    h.clock.advance(600)
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert result["research_freshness"] == first
    assert len(sessions(h, "researcher")) == 1


def test_changed_pack_on_resume_is_refused(tmp_path):
    h = make_cycle(tmp_path)

    def crash():
        raise SystemExit("before planner output")

    h.runner.s4 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    h.kwargs["pack"] = pack_built(datetime(2026, 11, 18, 11, 30, tzinfo=UTC), "e" * 64)
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert "changed on resume" in result["detail"]


def test_fake_planner_that_opens_a_flat_name_is_caught_by_s4(tmp_path):
    h = make_cycle(
        tmp_path,
        variants={"researcher": "defaulted"},
        planner=FakeOrderPlanner(ignore_freeze=True),
    )
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert "entries frozen" in result["detail"]
    assert not sessions(h, "risk_auditor") and not sessions(h, "executor")


def test_combined_degradation_takes_the_most_restrictive_column(tmp_path):
    # Researcher, PM and Auditor all fail. Scale: min(1.0, 0.5, 0.5). Entries: frozen.
    # Reductions: the held name is sold to its 0.5 bound (2 shares), a 38-share sale.
    held = (BrokerPosition(symbol="AAPL", quantity=40.0, market_price=250.0),)
    plan = real_plan(held, scale=0.5, entries_frozen=True)
    assert [i.symbol for i in plan.intents] == ["AAPL"] and plan.applied.gross_scale == 0.5
    h = make_cycle(
        tmp_path,
        variants={"researcher": "defaulted", "pm": "timed_out", "risk_auditor": "timed_out"},
        positions=held,
        plan=plan,
        planner=real_planner(),
        approved=approved_from_plan(plan),
    )
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert result["policy"]["effective_pm"]["gross_scale"] == 0.5
    assert result["policy"]["research"]["entries_frozen"] is True
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert [(o.order.symbol, o.order.side) for o in approved.orders] == [("AAPL", OrderSide.SELL)]
    assert approved.orders[0].order.quantity == 38.0
    assert result["policy"]["late"]["kill_requested"] is False
    assert not h.runner.kill_switch.active


def test_planner_report_must_record_the_freeze(tmp_path):
    class LyingReportPlanner(FakeOrderPlanner):
        """Honours the freeze but reports that it did not: S4 must refuse the report."""

        def plan(self, **kwargs):
            self._run, self._plan = kwargs["run"], super().plan(**kwargs)
            return self._plan

        def last_report(self):
            return {
                "run_id": self._run.run_id,
                "plan_hash": content_hash(record_to_json(self._plan, ArtifactType.ORDER_PLAN)),
                "entries_frozen": False,
            }

    h = make_cycle(tmp_path, variants={"researcher": "defaulted"}, planner=LyingReportPlanner())
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert "planner report" in result["detail"]


@pytest.mark.parametrize(
    "changes",
    [
        {"target_qty": 0.0, "delta_qty": 1.0},
        {"delta_qty": 0.0},
        {"side": OrderSide.SELL},
        {"reference_price": 1.0},
        {"reference_price": 0.0},
        {"reference_price": -1.0},
        {"reference_price": float("nan")},
        {"reference_price": float("inf")},
    ],
)
def test_s4_rejects_inconsistent_in_bound_intents_before_auditor(tmp_path, changes):
    class InconsistentPlanner(FakeOrderPlanner):
        def plan(self, **kwargs):
            plan = super().plan(**kwargs)
            return replace(plan, intents=(replace(plan.intents[0], **changes), *plan.intents[1:]))

    h = make_cycle(tmp_path, planner=InconsistentPlanner())
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert "quantity/side/price" in result["detail"]
    assert ArtifactType.ORDER_PLAN not in h.runner.artifacts
    assert not sessions(h, "risk_auditor") and not sessions(h, "executor")


def test_s4_rejects_buy_disguised_as_flat_target_on_a_vetoed_name(tmp_path):
    class VetoBypassPlanner(FakeOrderPlanner):
        def plan(self, **kwargs):
            plan = super().plan(**kwargs)
            forged = replace(plan.intents[0], symbol="MSFT", target_qty=0.0, reference_price=500.0)
            return replace(plan, intents=(forged,))

    h = make_cycle(tmp_path, vetoes=("MSFT",), planner=VetoBypassPlanner())
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert "quantity/side/price" in result["detail"]
    assert ArtifactType.ORDER_PLAN not in h.runner.artifacts
    assert not sessions(h, "risk_auditor")


def test_forced_reduce_only_session_refuses_planned_entries(tmp_path):
    settings = Settings()
    settings = replace(
        settings,
        execution=replace(settings.execution, forced_reduce_only_sessions=(CYCLE.isoformat(),)),
    )
    h = make_cycle(tmp_path, settings=settings)
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert "reduce-only session" in result["detail"]
    assert not sessions(h, "risk_auditor")


def test_no_executor_stops_after_s6_and_can_resume_same_run(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(no_executor=True))
    first = h.runner.run()
    assert first["reason"] == "no_executor", first
    assert h.store.verify_all() == 6
    assert first["stages"]["S6"]["status"] == "done"
    assert "S7" not in first["stages"]
    assert not sessions(h, "executor")
    h.clock.advance(7500)
    h.kwargs["config"] = CycleConfig()
    h.runner = CycleRunner(**h.kwargs)
    second = h.runner.run()
    assert second["status"] == "completed", second
    assert second["run_id"] == first["run_id"]
    assert len(sessions(h, "researcher")) == 1
    assert len(sessions(h, "executor")) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "kill_switch",
        "suspended",
        "recon_break",
        "data_quality",
        "stale_data",
        "budget",
        "late_start",
    ],
)
def test_guards_stop_before_s1_and_persist_exact_reason(tmp_path, reason):
    h = make_cycle(tmp_path)
    if reason == "kill_switch":
        h.runner.kill_switch.activate(actor="test", reason="testing guard")
    elif reason == "suspended":
        h.runtime.frozen = h.runtime.frozen.with_status(StrategyStatus.SUSPENDED)
    elif reason == "recon_break":
        h.runner.reconciler.result = Reconciliation(positions_match=False, orders_match=True)
    elif reason == "data_quality":
        h.runtime.quality_ok = False
    elif reason == "stale_data":
        h.runtime.data_as_of -= timedelta(days=2)
    elif reason == "budget":
        h.runtime.budget_ok = False
    else:
        h.clock.advance(3600)
    result = h.runner.run()
    assert result["reason"] == reason, result
    assert not h.runner.builder.calls and not h.api._sessions
    assert "S1" not in result["stages"]
    assert h.runner.progress.summary(result["run_id"])["reason"] == reason
    if reason in {"stale_data", "recon_break"}:
        assert h.runtime.frozen.status == StrategyStatus.SUSPENDED
        assert h.runtime.transitions[0].actor == "monitor"


def test_wrong_paper_account_stops_before_positions_are_used(tmp_path):
    h = make_cycle(tmp_path)
    h.broker.facts.account = replace(paper_account(), acc_id="other-paper")
    result = h.runner.run()
    assert result["reason"] == "recon_break", result
    assert h.broker.calls == ["account"]
    assert not h.runner.builder.calls


def test_unmatched_orders_activate_durable_kill_switch_even_if_match_flags_true(tmp_path):
    h = make_cycle(tmp_path)
    h.runner.reconciler.result = Reconciliation(
        positions_match=True,
        orders_match=True,
        unmatched_broker_orders=("foreign",),
    )
    result = h.runner.run()
    assert result["reason"] == "recon_break"
    assert KillSwitch(SqliteKillSwitchStore(tmp_path / "kill.sqlite")).blocks_orders
    assert h.runtime.frozen.status == StrategyStatus.SUSPENDED


def test_stale_s6_quotes_stop_before_executor(tmp_path):
    h = make_cycle(tmp_path)
    h.runtime.quotes_as_of = h.clock.now_et() - timedelta(minutes=6)
    result = h.runner.run()
    assert result["reason"] == "stale_data", result
    assert "S6" in result["stages"] and "S7" not in result["stages"]
    assert not sessions(h, "executor")


def test_switch_activated_while_waiting_blocks_s7(tmp_path):
    h = make_cycle(tmp_path)
    original = h.clock.sleep

    def activate(seconds):
        original(seconds)
        h.runner.kill_switch.activate(actor="test", reason="halt during wait")

    h.runner.sleep = activate
    result = h.runner.run()
    assert result["reason"] == "kill_switch", result
    assert "S7" not in result["stages"] and not sessions(h, "executor")


def test_real_risk_engine_blocks_failed_check_and_reserves_daily_order_room(tmp_path):
    h = make_cycle(tmp_path)
    h.runtime.risk_overrides["orders_submitted_today"] = 149
    result = h.runner.run()
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert len(approved.orders) == 1 and len(approved.blocked) == 1, result
    assert "daily_order_cap" in approved.blocked[0].detail
    assert len(h.runner.limiter.calls) == 1
    results = payload(h, ArtifactType.BROKER_RESULTS).results
    assert len(results) == 1 and results[0].intent_id == approved.orders[0].order.intent_id


def test_dry_run_denies_every_order_without_consuming_claims(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(dry_run=True), limiter=UnlimitedLimiter())
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert confirmations(h) and all(e["result"] == "deny" for e in confirmations(h))
    assert not h.runner.limiter.calls
    assert payload(h, ArtifactType.BROKER_RESULTS).results == ()
    with sqlite3.connect(tmp_path / "execution.sqlite") as db:
        assert db.execute("SELECT COUNT(*) FROM execution_claims").fetchone()[0] == 0


def test_unlimited_limiter_refused_outside_dry_run(tmp_path):
    with pytest.raises(ValueError, match="UnlimitedLimiter"):
        make_cycle(tmp_path, config=CycleConfig(no_executor=True), limiter=UnlimitedLimiter())


def test_completed_artifact_is_reused_after_pre_execution_crash(tmp_path):
    h = make_cycle(tmp_path, variants={"researcher": "timed_out"})

    def crash():
        raise SystemExit("before planner output")

    h.runner.s4 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    # Entries stay frozen on a flat book, so the resumed cycle is a hold day.
    assert (result["status"], result["reason"]) == ("completed", "no_orders"), result
    assert len(sessions(h, "researcher")) == 1 and len(sessions(h, "pm")) == 1
    assert result["seat_health"]["researcher"] == "timed-out"
    assert payload(h, ArtifactType.ORDER_PLAN).applied.gross_scale == 0.5


def test_changed_dry_run_binding_cannot_promote_old_approval(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(dry_run=True, no_executor=True))
    h.runner.run()
    h.kwargs["config"] = CycleConfig()
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["reason"] == "data_quality", result
    assert not sessions(h, "executor")


def test_cli_refuses_a_root_without_strategy_state_and_unlimited_limiter(tmp_path, capsys):
    path = Path(__file__).resolve().parents[2] / "tools" / "run_cycle.py"
    spec = importlib.util.spec_from_file_location("run_cycle_cli", path.resolve())
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    session_morning = datetime(2026, 11, 18, 7, 30, tzinfo=ET)
    assert cli.main(["--root", str(tmp_path), "--dry-run"], now=session_morning) == 1
    # An empty data root has no frozen-strategy state: refuse before any broker call.
    assert "strategy_state.json" in capsys.readouterr().err
    with pytest.raises(ValueError, match="UnlimitedLimiter"):
        cli.validate_limiter(UnlimitedLimiter(), dry_run=False)
    cli.validate_limiter(UnlimitedLimiter(), dry_run=True)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"veto_cap": VETO_CAP + 1},
        {"veto_cap": -1},
        {"veto_cap": 2.0},
        {"veto_cap": True},
        {"limit_buffer_bps": 51},
        {"price_collar": 0.06},
        {"price_collar": 0.0},
        {"open_delay_minutes": 4},
        {"degraded_researcher_max_scale": 1.0},
        {"degraded_researcher_max_scale": float("nan")},
        {"over_cap_max_scale": 1.0},
        {"over_cap_max_scale": True},
        {"degraded_auditor_max_scale": 0.75},
        {"degraded_auditor_max_scale": float("inf")},
    ],
)
def test_cycle_config_cannot_weaken_controls(kwargs):
    with pytest.raises((ValueError, TypeError)):
        CycleConfig(**kwargs)


def test_cycle_config_defaults_are_the_owner_decisions():
    config = CycleConfig()
    assert config.veto_cap == 5
    assert config.degraded_researcher_max_scale == 0.5
    assert config.over_cap_max_scale == 0.5
    assert config.degraded_auditor_max_scale == 0.5


def test_cycle_config_may_tighten_every_ceiling_to_zero():
    tight = CycleConfig(
        veto_cap=0,
        degraded_researcher_max_scale=0.0,
        over_cap_max_scale=0.0,
        degraded_auditor_max_scale=0.0,
    )
    assert (tight.veto_cap, tight.over_cap_max_scale) == (0, 0.0)


def test_run_cycle_cli_builds_the_config_from_defaults(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "tools" / "run_cycle.py"
    spec = importlib.util.spec_from_file_location("run_cycle_defaults", path.resolve())
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    seen = {}

    def capture(root, config, **_):
        seen["config"] = config
        raise RuntimeError("stop after config")

    monkeypatch.setattr(cli, "build_runner", capture)
    session_morning = datetime(2026, 11, 18, 7, 30, tzinfo=ET)
    assert cli.main(["--root", str(tmp_path)], now=session_morning) == 1
    assert seen["config"] == CycleConfig()
    assert seen["config"].veto_cap == 5
    assert seen["config"].degraded_researcher_max_scale == 0.5
    assert seen["config"].over_cap_max_scale == 0.5
    assert seen["config"].degraded_auditor_max_scale == 0.5


def test_s7_crash_after_delivered_allow_never_replays_received_order(tmp_path):
    h = make_cycle(tmp_path)
    original = h.api.send_events

    def crash_after_delivery(session_id, events):
        result = original(session_id, events)
        if any(e["type"] == "user.tool_confirmation" and e["result"] == "allow" for e in events):
            raise SystemExit("allow delivered, session outcome lost")
        return result

    h.api.send_events = crash_after_delivery
    with pytest.raises(SystemExit):
        h.runner.run()
    assert len(h.broker.orders(CYCLE)) == 1
    h.api.send_events = original
    h.clock.advance(3600)
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["reason"] == "s7_recovery", result
    assert len(sessions(h, "executor")) == 1
    assert len(h.runner.limiter.calls) == 1
    results = payload(h, ArtifactType.BROKER_RESULTS).results
    assert len(results) == 1 and results[0].broker_order_id == "broker-0"


def test_recovery_refuses_changed_account_before_gate_was_created(tmp_path):
    h = make_cycle(tmp_path)

    def crash():
        raise SystemExit("before gate binding")

    h.runner.s7 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    assert not (tmp_path / "execution.sqlite").exists()
    pinned = h.runner.progress.summary(h.runner.stamp.run_id)["account"]
    h.kwargs["account"] = replace(paper_account(), acc_id="other-paper")
    h.broker.facts.account = h.kwargs["account"]
    h.broker.calls.clear()
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["reason"] == "recon_break", result
    assert result["account"] == pinned
    assert not h.broker.calls and not sessions(h, "executor")
    assert not (tmp_path / "execution.sqlite").exists()


def test_account_binding_is_persisted_before_s1(tmp_path):
    h = make_cycle(tmp_path)

    def crash():
        raise SystemExit("before signal book")

    h.runner.s1 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    h.kwargs["account"] = replace(paper_account(), acc_id="other-paper")
    h.broker.facts.account = h.kwargs["account"]
    h.runner = CycleRunner(**h.kwargs)
    assert h.runner.run()["reason"] == "data_quality"
    assert not h.runner.builder.calls


def test_afternoon_resume_does_not_execute_morning_approval(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(no_executor=True))
    h.runner.run()
    h.clock.advance(8 * 3600)
    h.kwargs["config"] = CycleConfig()
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["reason"] == "late_start", result
    assert "S7" not in result["stages"]
    assert not sessions(h, "executor") and not h.runner.limiter.calls


def test_position_drift_after_planning_blocks_execution(tmp_path):
    h = make_cycle(tmp_path)
    original = h.runner.sleep

    def position_changes(seconds):
        original(seconds)
        h.broker.facts.positions = (BrokerPosition(symbol="AAPL", quantity=1, market_price=250),)

    h.runner.sleep = position_changes
    result = h.runner.run()
    assert result["reason"] == "recon_break", result
    assert h.runtime.frozen.status == StrategyStatus.SUSPENDED
    assert not sessions(h, "executor") and not h.runner.limiter.calls


def test_own_fill_does_not_block_another_unclaimed_symbol(tmp_path):
    h = make_cycle(tmp_path)
    original = h.api.send_events

    def fill_after_allow(session_id, events):
        reply = original(session_id, events)
        if any(e["type"] == "user.tool_confirmation" and e["result"] == "allow" for e in events):
            h.broker.facts.positions = (
                BrokerPosition(symbol="AAPL", quantity=4, market_price=250),
            )
        return reply

    h.api.send_events = fill_after_allow
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert len(h.runner.limiter.calls) == 2
    assert len(payload(h, ArtifactType.BROKER_RESULTS).results) == 2


def test_broker_fill_on_unclaimed_intent_is_not_treated_as_clean(tmp_path):
    h = make_cycle(tmp_path)
    original = h.runner.s8

    def unclaimed_fill():
        h.broker.facts.orders = (
            BrokerOrderResult(
                intent_id="foreign-intent",
                status=BrokerOrderStatus.ACCEPTED,
                broker_order_id="foreign-broker-order",
                received_at=h.clock.now_et(),
            ),
        )
        return original()

    h.runner.s8 = unclaimed_fill
    result = h.runner.run()
    assert result["reason"] == "recon_break", result
    assert h.runner.kill_switch.blocks_orders
    recon = payload(h, ArtifactType.RECONCILIATION)
    assert recon.unmatched_broker_orders == ("foreign-broker-order",)


def test_crash_after_broker_artifact_reads_fresh_orders_on_recovery(tmp_path):
    h = make_cycle(tmp_path)
    source = h.broker.order_source
    h.broker.order_source = lambda session: ()
    reconcile = h.runner.reconciler.reconcile

    def crash_before_recon(**kwargs):
        if h.runner._stage_name == "S8":
            raise SystemExit("broker artifact written, reconciliation not written")
        return reconcile(**kwargs)

    h.runner.reconciler.reconcile = crash_before_recon
    with pytest.raises(SystemExit):
        h.runner.run()
    assert payload(h, ArtifactType.BROKER_RESULTS).results == ()
    h.runner.reconciler.reconcile = reconcile
    h.broker.order_source = source
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert payload(h, ArtifactType.BROKER_RESULTS).results == ()
    assert len(result["recovery_observation"]["broker_results"]["results"]) == 2
    with sqlite3.connect(tmp_path / "execution.sqlite") as db:
        ids = db.execute("SELECT broker_order_id FROM execution_claims").fetchall()
    assert {row[0] for row in ids} == {"broker-0", "broker-1"}
    assert h.store.verify_all() == 9


@pytest.mark.parametrize("seat", ["pm", "risk_auditor"])
def test_valid_submission_followed_by_timeout_is_still_degraded(tmp_path, seat):
    h = make_cycle(tmp_path)
    original = h.api.send_events

    def expire_after_submission(session_id, events):
        reply = original(session_id, events)
        if h.api.session(session_id).agent_id == seat and any(
            e["type"] == "user.custom_tool_result" for e in events
        ):
            h.clock.advance(31)
        return reply

    h.api.send_events = expire_after_submission
    result = h.runner.run()
    assert result["seat_health"][seat] == "timed-out"
    assert result["seat_details"][seat]["outcome"] == "valid"
    if seat == "pm":
        # A PM timeout after a valid pause is still a PM failure: full S1 sizing, no pause.
        assert result["status"] == "completed", result
        assert result["effective_pm"]["gross_scale"] == 1.0
        assert result["effective_pm"]["pause"] is False
        assert h.runner.artifacts[ArtifactType.PM_DECISION].payload["gross_scale"] == 1
    else:
        assert all(v["verdict"] == "reject" for v in result["effective_risk_review"]["verdicts"])
        raw = h.runner.artifacts[ArtifactType.RISK_REVIEW].payload
        assert all(v["verdict"] == "approve" for v in raw["verdicts"])
        assert not payload(h, ArtifactType.APPROVED_LIST).orders
    assert h.runner.progress.summary(result["run_id"])["seat_health"][seat] == "timed-out"
    h.store.verify_all()


def test_seat_artifact_and_health_survive_crash_before_progress_done(tmp_path):
    h = make_cycle(tmp_path)
    original = h.runner.progress.done

    def crash(run_id, stage, artifact_id, **kwargs):
        if stage == "S2":
            raise SystemExit("seat persisted, progress not yet done")
        return original(run_id, stage, artifact_id, **kwargs)

    h.runner.progress.done = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert len(sessions(h, "researcher")) == 1


def test_executor_permission_drift_triggers_kill_and_reconciliation(tmp_path):
    h = make_cycle(tmp_path)
    for step in h.api._agents["executor"]:
        for event in step:
            if event.get("name") == "sim_trade_input_order":
                event["evaluated_permission"] = "allow"
    result = h.runner.run()
    assert result["reason"] == "kill_switch", result
    assert "bypassed ask" in result["detail"]
    assert h.runner.kill_switch.blocks_orders
    assert result["stages"]["S8"]["status"] == "done"
    assert not h.runner.limiter.calls


def test_executor_slot_conflict_stops_seat_output_and_still_reconciles(tmp_path):
    # A second executor session colliding on the write-once artifact slot produces a
    # typed ``seat_output`` stop with the session's details recorded, not a generic
    # abort; the earlier seats are untouched and S8 still reconciles.
    h = make_cycle(tmp_path)
    run = h.runner.seat_runner.run

    def conflict(spec, **kwargs):
        if spec.seat == "executor":
            raise SeatSlotConflict(
                "artifact slot already written",
                seat=spec.seat,
                run_id=h.runner.stamp.run_id,
                artifact_type=spec.artifact_type,
                session_id="sess-conflict",
                transcript_ref="transcripts/executor_2.jsonl",
                transcript_sha256="c" * 64,
                credits=0.5,
                timed_out=False,
                submissions=1,
                notes=("second session for the same run",),
            )
        return run(spec, **kwargs)

    h.runner.seat_runner.run = conflict
    summary = h.runner.run()

    assert (summary["status"], summary["reason"]) == ("stopped", "seat_output"), summary
    assert "not stored" in summary["detail"]
    assert "stop" not in summary  # a deliberate stop carries no failure record
    assert summary["seat_details"]["executor"] == {
        "session_id": "sess-conflict",
        "credits": 0.5,
        "timed_out": False,
        "outcome": "not_stored",
        "submissions": 1,
        "notes": ["second session for the same run"],
    }
    # The earlier seats ran; the colliding executor session never opened one.
    assert summary["seat_health"] == dict.fromkeys(
        ["researcher", "pm", "risk_auditor"], "valid"
    )
    assert len(sessions(h, "researcher")) == len(sessions(h, "pm")) == 1
    assert len(sessions(h, "risk_auditor")) == 1
    assert not sessions(h, "executor")
    # S7 is marked failed with the typed reason; reconciliation still ran clean.
    assert summary["stages"]["S7"] == {
        "status": "failed",
        "artifact_id": None,
        "reason": "seat_output",
    }
    assert summary["stages"]["S8"]["status"] == "done"
    assert payload(h, ArtifactType.RECONCILIATION).clean
    assert h.runtime.frozen.status is StrategyStatus.ACTIVE


def test_wrapper_delegates_cycle_guard_but_keeps_eod_guard(tmp_path):
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    wrapper = (root / "infra" / "bin" / "foundry-job").read_text()
    wrapper = wrapper.replace("cd /opt/foundry", f'cd "{tmp_path}"')
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        "pathlib.Path(os.environ['CALLS']).write_text(' '.join(sys.argv[1:]))\n"
        "sys.exit(3 if 'foundry.ops.schedule' in sys.argv else 0)\n"
    )
    fake_uv.chmod(0o700)
    wrapper = wrapper.replace('UV="$HOME/.local/bin/uv"', f'UV="{fake_uv}"')
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "run_cycle.py").touch()
    (tools / "run_eod.py").touch()
    calls = tmp_path / "calls"
    env = {**os.environ, "CALLS": str(calls)}
    subprocess.run(["bash", "-c", wrapper, "foundry-job", "cycle"], env=env, check=True)
    assert "tools/run_cycle.py --root" in calls.read_text()
    subprocess.run(["bash", "-c", wrapper, "foundry-job", "eod"], env=env, check=True)
    assert calls.read_text() == "run python -m foundry.ops.schedule eod"


def test_execution_prices_are_recorded_and_used_for_every_placement(tmp_path):
    h = make_cycle(tmp_path)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    priced = summary["execution_prices"]
    assert priced["withheld"] == {}
    approved = payload(h, ArtifactType.APPROVED_LIST)
    by_intent = {o.order.intent_id: o.order for o in approved.orders}
    for intent_id, limit in priced["prices"].items():
        order = by_intent[intent_id]
        # Marketable: buys above the planning price, sells below it, within the collar.
        assert (float(limit) > order.reference_price) == (order.side.value == "BUY")
        assert abs(float(limit) / order.reference_price - 1) <= h.runner.config.price_collar
    sent = {
        e["input"]["text"]: e["input"]["price"]
        for s in h.api._sessions.values()
        for e in s.log
        if e.get("type") == "agent.mcp_tool_use" and e.get("name") == "sim_trade_input_order"
    }
    assert sent == priced["prices"]


def test_gapped_quotes_withhold_orders_and_stop_before_any_placement(tmp_path):
    h = make_cycle(tmp_path)
    h.runtime.quote_prices = {"AAPL": 250.0 * 1.05, "MSFT": 500.0 * 0.94}
    summary = h.runner.run()
    assert summary["status"] == "stopped"
    assert summary["reason"] == "price_collar"
    assert set(summary["execution_prices"]["withheld"].values()) == {"price_collar"}
    assert not any(e["result"] == "allow" for e in confirmations(h))


def test_recorded_execution_prices_are_reused_not_recomputed(tmp_path):
    h = make_cycle(tmp_path)
    h.runner.run()
    first = h.runner.summary["execution_prices"]
    h.runtime.quote_prices = {"AAPL": 255.0, "MSFT": 505.0}
    assert h.runner._price_orders().as_json() == first


def test_late_auditor_restriction_is_reproduced_on_resume_from_the_s4_snapshot(tmp_path):
    held = (BrokerPosition(symbol="AAPL", quantity=40.0, market_price=250.0),)
    plan = real_plan(held, vetoes=("AAPL",))
    exit_intent = next(i for i in plan.intents if i.symbol == "AAPL")
    h = make_cycle(
        tmp_path,
        variants={"risk_auditor": "timed_out"},
        vetoes=("AAPL",),
        positions=held,
        plan=plan,
        planner=real_planner(),
        approved=approved_from_plan(restricted(plan, {exit_intent.intent_id})),
    )

    def crash(approved, *args):
        raise SystemExit("crash after the late policy was recorded")

    h.runner._verify_late = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    recorded = h.runner.progress.summary(h.runner.stamp.run_id)["policy"]["late"]
    h.runner = CycleRunner(**h.kwargs)
    result = h.runner.run()
    assert result["status"] == "completed", result
    assert result["policy"]["late"] == recorded
    assert [o.order.symbol for o in payload(h, ArtifactType.APPROVED_LIST).orders] == ["AAPL"]


def test_position_drift_before_the_late_restriction_fails_closed(tmp_path):
    held = (BrokerPosition(symbol="AAPL", quantity=40.0, market_price=250.0),)
    plan = real_plan(held, vetoes=("AAPL",))
    h = make_cycle(
        tmp_path,
        variants={"risk_auditor": "timed_out"},
        vetoes=("AAPL",),
        positions=held,
        plan=plan,
        planner=real_planner(),
    )

    def crash(*args, **kwargs):
        raise SystemExit("stop before S6")

    h.runner.s6 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    h.broker.facts.positions = (BrokerPosition(symbol="AAPL", quantity=30.0, market_price=250.0),)
    h.runner = CycleRunner(**h.kwargs)
    summary = h.runner.run()
    assert summary["reason"] == "data_quality", summary
    assert "broker positions changed" in summary["detail"]


def test_auditor_failure_covers_a_short_vetoed_exit_and_rejects_entries(tmp_path):
    # Short 20 AAPL, vetoed: the planned cover targets zero, inside the zero late bound.
    held = (BrokerPosition(symbol="AAPL", quantity=-20.0, market_price=250.0),)
    plan = real_plan(held, vetoes=("AAPL",))
    cover = next(i for i in plan.intents if i.symbol == "AAPL")
    assert cover.side is OrderSide.BUY and cover.target_qty == 0.0
    h = make_cycle(
        tmp_path,
        variants={"risk_auditor": "timed_out"},
        vetoes=("AAPL",),
        positions=held,
        plan=plan,
        planner=real_planner(),
        approved=approved_from_plan(restricted(plan, {cover.intent_id})),
    )
    result = h.runner.run()
    assert result["status"] == "completed", result
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert [(o.order.symbol, o.order.side, o.order.quantity) for o in approved.orders] == [
        ("AAPL", OrderSide.BUY, 20.0)
    ]
    assert [b.symbol for b in approved.blocked] == ["MSFT"]


@pytest.mark.parametrize("over_cap_scale", [0.0, 0.5])
def test_timed_out_valid_over_cap_research_preserves_both_restrictions(
    tmp_path, monkeypatch, over_cap_scale
):
    held = (BrokerPosition(symbol="AAPL", quantity=40.0, market_price=250.0),)
    plan = real_plan(held, scale=over_cap_scale, entries_frozen=True)
    h = make_cycle(
        tmp_path,
        positions=held,
        planner=real_planner(),
        plan=plan,
        vetoes=SCOPE,
        config=CycleConfig(veto_cap=1, over_cap_max_scale=over_cap_scale, no_executor=True),
    )
    run = h.runner.seat_runner.run

    def timeout_after_valid(spec, **kwargs):
        outcome = run(spec, **kwargs)
        return replace(outcome, timed_out=True) if spec.seat == "researcher" else outcome

    monkeypatch.setattr(h.runner.seat_runner, "run", timeout_after_valid)
    result = h.runner.run()
    assert result["reason"] == "no_executor", result
    research = result["policy"]["research"]
    assert research["reasons"] == ["researcher_timed_out", "veto_over_cap"]
    assert research["raw_vetoes"] == list(SCOPE) and research["vetoes"] == []
    assert research["entries_frozen"] is True
    assert research["gross_scale_ceiling"] == over_cap_scale
    assert result["seat_health"]["pm"] == result["seat_health"]["risk_auditor"] == "valid"
    actual = payload(h, ArtifactType.ORDER_PLAN)
    assert actual.applied.gross_scale == over_cap_scale
    assert [(i.symbol, i.target_qty) for i in actual.intents] == [("AAPL", int(4 * over_cap_scale))]


def test_valid_kill_request_followed_by_auditor_timeout_does_not_activate_the_kill(
    tmp_path, monkeypatch
):
    h = make_cycle(tmp_path)
    h.api._agents["risk_auditor"] = [
        thinking()
        + submit(
            "submit_risk_review",
            {
                "verdicts": [
                    {"intent_id": i.intent_id, "verdict": "approve"} for i in h.plan.intents
                ],
                "activate_kill_switch": True,
                "kill_code": "other",
                "kill_note": "auditor asked for a kill before it timed out",
            },
        )
    ]
    run = h.runner.seat_runner.run

    def timed_out_after_valid(spec, **kwargs):
        outcome = run(spec, **kwargs)
        return replace(outcome, timed_out=True) if spec.seat == "risk_auditor" else outcome

    monkeypatch.setattr(h.runner.seat_runner, "run", timed_out_after_valid)
    result = h.runner.run()
    raw = h.runner.artifacts[ArtifactType.RISK_REVIEW].payload
    assert raw["activate_kill_switch"] is True  # the raw output is kept as written
    assert result["seat_health"]["risk_auditor"] == "timed-out"
    assert result["effective_risk_review"]["activate_kill_switch"] is False
    assert result["policy"]["late"]["kill_requested_by_artifact"] is True
    assert result["policy"]["late"]["kill_requested"] is False
    assert not h.runner.kill_switch.active
    assert result["status"] == "completed", result


# ----------------------------------------------------------------- seat account context


def _seat_message(h, seat):
    (session,) = [s for s in h.api._sessions.values() if s.metadata.get("seat") == seat]
    event = next(e for e in session.log if e["type"] == "user.message")
    return json.loads(event["content"][0]["text"])


def test_pm_and_auditor_receive_code_built_ledger(tmp_path):
    h = make_cycle(tmp_path)
    h.runtime.risk_overrides = {"deployment_phase": True}
    summary = h.runner.run()
    assert summary["status"] == "completed", summary

    assert "ledger" not in _seat_message(h, "researcher")
    pm = _seat_message(h, "pm")["ledger"]
    auditor = _seat_message(h, "risk_auditor")["ledger"]
    for ledger in (pm, auditor):
        assert ledger["strategy_status"] == "ACTIVE"
        assert ledger["kill_switch_active"] is False
        assert ledger["cash"] == round(h.broker.cash(), 2)
        assert ledger["positions"] == {}
        assert ledger["limits"]["max_single_order_notional"] == 10_000.0
        assert ledger["limits"]["min_order_notional"] == 500.0
        assert ledger["data_age_minutes"] >= 0
        assert "reconciliation" in ledger["code_checks"]
    assert "projected" not in pm and "eligibility" not in pm

    projected = auditor["projected"]
    assert projected["portfolio_value"] == 100_000
    assert projected["reconciliation_ok"] is True
    assert projected["orders_submitted_today"] == 0
    assert projected["deployment_phase"] is True
    assert projected["reduce_only_mode"] is False
    assert auditor["eligibility"] == {
        s: {"in_universe": True, "us_listed": True, "market_cap": 3e12} for s in ("AAPL", "MSFT")
    }


def test_auditor_ledger_reports_reduce_only_from_risk_context(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(no_executor=True))
    h.runtime.risk_overrides = {"reduce_only_mode": True, "reconciliation_ok": False}
    h.runner.run()
    projected = _seat_message(h, "risk_auditor")["ledger"]["projected"]
    assert projected["reduce_only_mode"] is True
    assert projected["reconciliation_ok"] is False


def test_executor_message_uses_the_prompt_contract_keys(tmp_path):
    # agents/executor/system.md reads `paper_orders` and `authorized_cancellations`.
    h = make_cycle(tmp_path)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    message = _seat_message(h, "executor")
    assert "orders" not in message
    assert message["authorized_cancellations"] == []
    assert message["account"] == {
        "acc_id": h.runner.account.acc_id,
        "market": 100,
        "verified_paper": True,
    }
    sent = {order["text"] for order in message["paper_orders"]}
    assert sent == set(payload(h, ArtifactType.APPROVED_LIST).intent_ids)


# ----------------------------------------------------------------- mid-build risk context


def after_first_allow(h, action):
    """Run ``action`` once, right after the first placement has been allowed."""

    original = h.api.send_events
    done = []

    def send(session_id, events):
        reply = original(session_id, events)
        if not done and any(
            e["type"] == "user.tool_confirmation" and e["result"] == "allow" for e in events
        ):
            done.append(True)
            action()
        return reply

    h.api.send_events = send


def test_deployment_phase_is_decided_at_s4_and_survives_fills_during_s7(tmp_path):
    # Regression: the phase was re-read from live positions on every confirmation, so the
    # turnover exemption vanished once half the build had filled and the rest was denied.
    h = make_cycle(tmp_path)
    h.runtime.risk_overrides = {"deployment_phase": True, "cycle_turnover": 0.84}

    def half_built():
        h.runtime.risk_overrides["deployment_phase"] = False  # live gross is now above 0.5

    after_first_allow(h, half_built)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    assert [e["result"] for e in confirmations(h)] == ["allow", "allow"]
    assert summary["policy"]["s4"]["deployment_phase"] is True
    # Only S4 asks for the live phase; every later context is given the S4 decision.
    assert [phase for _, phase in h.runtime.risk_calls].count(None) == 1
    assert h.runtime.risk_calls[0][1] is None
    assert all(phase is True for _, phase in h.runtime.risk_calls[1:])


def test_risk_context_is_told_which_intents_are_already_claimed(tmp_path):
    h = make_cycle(tmp_path)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    first, second = (o.order.intent_id for o in payload(h, ArtifactType.APPROVED_LIST).orders)
    claimed = [c for c, _ in h.runtime.risk_calls]
    assert claimed[-2:] == [frozenset(), frozenset({first})]
    assert second not in set().union(*claimed)


def test_resumed_run_reuses_the_persisted_deployment_phase(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(no_executor=True))
    h.runtime.risk_overrides = {"deployment_phase": True, "cycle_turnover": 0.84}
    assert h.runner.run()["reason"] == "no_executor"
    h.runtime.risk_overrides["deployment_phase"] = False
    h.runtime.risk_calls.clear()
    h.clock.advance(7500)
    h.kwargs["config"] = CycleConfig()
    h.runner = CycleRunner(**h.kwargs)
    second = h.runner.run()
    assert second["status"] == "completed", second
    assert h.runtime.risk_calls and all(phase is True for _, phase in h.runtime.risk_calls)


def test_missing_persisted_deployment_phase_fails_closed(tmp_path):
    h = make_cycle(tmp_path, config=CycleConfig(no_executor=True))
    first = h.runner.run()
    stored = h.runner.progress.summary(first["run_id"])
    del stored["policy"]["s4"]["deployment_phase"]
    h.runner.progress.save_summary(first["run_id"], stored)
    h.clock.advance(7500)
    h.kwargs["config"] = CycleConfig()
    h.runner = CycleRunner(**h.kwargs)
    second = h.runner.run()
    assert (second["status"], second["reason"]) == ("stopped", "data_quality"), second
    assert not sessions(h, "executor")


# ----------------------------------------------------------------- per-confirmation checks


def test_confirmations_do_not_reconcile_or_suspend_on_in_flight_fills(tmp_path):
    # Regression: every confirmation ran ledger reconciliation while earlier orders were
    # filling; any transient break suspended the strategy and stopped the build.
    h = make_cycle(tmp_path)
    reconcile = h.runner.reconciler.reconcile
    confirming = []
    seen = []

    def in_flight(**kwargs):
        seen.append((h.runner._stage_name, bool(confirming)))
        if confirming:
            return Reconciliation(positions_match=False, orders_match=True)
        return reconcile(**kwargs)

    h.runner.reconciler.reconcile = in_flight
    confirm, s8 = h.runner._confirm, h.runner.s8

    def confirming_now(event):
        confirming.append(True)
        return confirm(event)

    def settled():
        confirming.clear()
        return s8()

    h.runner._confirm, h.runner.s8 = confirming_now, settled
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    assert [e["result"] for e in confirmations(h)] == ["allow", "allow"]
    assert h.runtime.frozen.status is StrategyStatus.ACTIVE and not h.runtime.transitions
    assert not any(flag for _, flag in seen)
    # Still mandatory: both S7 pre-checks before the Executor session, and S8.
    assert [stage for stage, _ in seen].count("S7") == 2
    assert seen[-1][0] == "S8"
    assert {"guard", "S2", "S4", "S6", "wait_open"} <= {stage for stage, _ in seen}


def _trip(h, check):
    if check == "kill_switch":
        h.runner.kill_switch.activate(actor="test", reason="halt mid-build")
    elif check == "suspended":
        h.runtime.frozen = h.runtime.frozen.with_status(StrategyStatus.SUSPENDED)
    elif check == "strategy_hash":
        h.runtime.frozen = replace(h.runtime.frozen, canonical_signal="changed")
    elif check == "risk_settings":
        h.runner.settings = replace(
            h.runner.settings, risk=replace(h.runner.settings.risk, max_positions=50)
        )
    elif check == "data_quality":
        h.runtime.quality_ok = False
    elif check == "stale_data":
        h.runtime.data_as_of -= timedelta(days=2)
    elif check == "stale_quotes":
        h.runtime.quotes_as_of = h.clock.now_et() - timedelta(minutes=6)
    elif check == "budget":
        h.runtime.budget_ok = False
    elif check == "account":
        h.broker.facts.account = replace(paper_account(), acc_id="other-paper")
    elif check == "window":
        h.clock.advance(29)
        h.runner.seats["executor"] = replace(h.runner.seats["executor"], deadline_s=20.0)
    elif check == "risk_engine":
        h.runtime.risk_overrides["projected_gross_exposure"] = 5.0
    elif check == "position":
        h.broker.facts.positions = (BrokerPosition(symbol="MSFT", quantity=1, market_price=500),)
    else:
        raise AssertionError(check)


@pytest.mark.parametrize(
    ("check", "reason"),
    [
        ("kill_switch", "kill_switch"),
        ("suspended", "suspended"),
        ("strategy_hash", "data_quality"),
        ("risk_settings", "data_quality"),
        ("data_quality", "data_quality"),
        ("stale_data", "stale_data"),
        ("stale_quotes", "stale_data"),
        ("budget", "budget"),
        ("account", "recon_break"),
        ("window", "late_start"),
        ("risk_engine", "risk_block"),
        ("position", "recon_break"),
    ],
)
def test_each_confirmation_still_enforces_every_fail_closed_check(tmp_path, check, reason):
    h = make_cycle(tmp_path)
    reconcile = h.runner.reconciler.reconcile
    in_s7 = []

    def counted(**kwargs):
        if h.runner.confirm_gate is not None and h.runner._stage_name == "S7":
            in_s7.append(True)
        return reconcile(**kwargs)

    h.runner.reconciler.reconcile = counted
    after_first_allow(h, lambda: _trip(h, check))
    confirm = h.runner._confirm
    denials = []

    def recorded(event):
        allowed, message = confirm(event)
        if not allowed:
            denials.append((message, h.runner.summary.get("confirmation_stop")))
        return allowed, message

    h.runner._confirm = recorded
    h.runner.run()
    # The check itself denied the second placement, without any reconciliation.
    assert denials == [(reason, reason)]
    assert [e["result"] for e in confirmations(h)] == ["allow", "deny"]
    assert len(h.runner.limiter.calls) == 1
    assert not in_s7
    if check == "position":
        # A position change on a symbol this run has not claimed is a real break.
        assert h.runtime.frozen.status is StrategyStatus.SUSPENDED


def test_cached_reader_confirmations_read_no_order_history_and_reconcile_one_snapshot(tmp_path):
    from foundry.ops.runtime import BrokerSnapshot, CachedBrokerReader

    h = make_cycle(tmp_path)
    reader = CachedBrokerReader(h.broker, monotonic=h.clock.monotonic)
    h.runner.broker = reader
    reconcile = h.runner.reconciler.reconcile
    reconciled = []

    def pinned(*, run, broker):
        reconciled.append(broker)
        # A reconciler reads all four facts; none may trigger a new broker read.
        before = len(h.broker.calls)
        broker.account(), broker.positions(), broker.orders(run.cycle_date), broker.cash()
        assert len(h.broker.calls) == before
        return reconcile(run=run, broker=broker)

    h.runner.reconciler.reconcile = pinned
    confirm = h.runner._confirm
    costs = []

    def costed(event):
        if not costs:
            h.clock.advance(16)  # past the read TTL: this confirmation pays for a refresh
        start = len(h.broker.calls)
        result = confirm(event)
        costs.append(h.broker.calls[start:])
        return result

    h.runner._confirm = costed
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    assert costs == [["account", "positions", "cash"], []]
    assert reconciled and all(isinstance(b, BrokerSnapshot) for b in reconciled)
    # S8 records the orders of the same fresh observation it reconciles.
    results = payload(h, ArtifactType.BROKER_RESULTS).results
    assert results == reconciled[-1].orders(CYCLE) and len(results) == 2


# ----------------------------------------------------------------- execution-price risk


def big_book(quantity=39):
    """AAPL sized just under the $10,000 single-order maximum at the planning price."""

    targets = signal_book().targets
    return replace(signal_book(), targets=(replace(targets[0], target_qty=quantity), targets[1]))


def executor_script(h, orders, *, quotes, withheld=()):
    """Place ``orders`` at the limits the cycle will compute from ``quotes``."""

    approved = replace(approved_from_plan(h.plan), orders=tuple(orders))
    now = datetime(2026, 11, 18, 9, 35, tzinfo=ET)
    priced = marketable_limits(
        approved,
        {s: fake_quote(s, p, now) for s, p in quotes.items()},
        now=now,
        buffer_bps=CycleConfig().limit_buffer_bps,
        collar=CycleConfig().price_collar,
        max_quote_age=timedelta(minutes=5),
    )
    assert not priced.withheld
    steps = [
        thinking() + mcp_call("sim_trade_input_order", i.as_arguments(), None, permission="ask")
        for i in build_instructions(approved, paper_account(), limit_prices=priced.prices).instructions
    ]
    results = [
        {
            "intent_id": o.order.intent_id,
            "status": "submitted",
            "broker_order_id": f"{BROKER_ORDER_PREFIX}{n:06d}",
        }
        for n, o in enumerate(orders, start=1)
    ]
    results += [{"intent_id": i, "status": "not_submitted"} for i in withheld]
    steps.append(thinking() + submit("submit_execution_report", {"results": results}))
    h.api._agents["executor"] = steps
    return priced


def test_order_over_the_single_order_limit_at_its_execution_price_is_withheld(tmp_path):
    # Regression: 39 AAPL is $9,750 at the prior close but over $10,000 at a +2.6% open.
    # That one order used to stop the whole cycle with risk_block before any placement.
    h = make_cycle(tmp_path, book=big_book())
    h.runtime.risk_overrides = {"portfolio_value": 1_000_000}
    h.runtime.quote_prices = {"AAPL": 256.0, "MSFT": 500.0}
    aapl, msft = approved_from_plan(h.plan).orders
    executor_script(h, [msft], quotes={"MSFT": 500.0}, withheld=[aapl.order.intent_id])
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    priced = summary["execution_prices"]
    # The hard per-order ceiling fires before the engine, with its own durable reason.
    assert priced["withheld"] == {aapl.order.intent_id: "order_notional_cap"}
    assert set(priced["prices"]) == {msft.order.intent_id}
    assert summary["execution_risk_withheld"][aapl.order.intent_id] == (
        "order_notional_cap: 10000"
    )
    message = _seat_message(h, "executor")
    assert message["withheld"] == {aapl.order.intent_id: "order_notional_cap"}
    assert [o["text"] for o in message["paper_orders"]] == [msft.order.intent_id]
    assert [e["result"] for e in confirmations(h)] == ["allow"]
    assert [r.intent_id for r in payload(h, ArtifactType.BROKER_RESULTS).results] == [
        msft.order.intent_id
    ]
    # The withhold is durable: a rebuilt gate has the same single instruction.
    assert h.runner._price_orders().as_json() == priced
    h.runner = CycleRunner(**h.kwargs)
    again = h.runner.run()
    assert again["execution_prices"] == priced
    assert [o["text"] for o in h.runner._gate().broker_ready_arguments()] == [msft.order.intent_id]


def test_every_order_withheld_for_risk_stops_before_any_placement(tmp_path):
    book = replace(signal_book(), targets=signal_book().targets[:1], scope=("AAPL",))
    h = make_cycle(tmp_path, book=replace(book, targets=(replace(book.targets[0], target_qty=39),)))
    h.runtime.risk_overrides = {"portfolio_value": 1_000_000}
    h.runtime.quote_prices = {"AAPL": 256.0}
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("stopped", "risk_block"), summary
    assert set(summary["execution_prices"]["withheld"].values()) == {"order_notional_cap"}
    assert next(iter(summary["execution_risk_withheld"].values())) == (
        "order_notional_cap: 10000"
    )
    assert not sessions(h, "executor") and not confirmations(h)


def test_hard_notional_cap_withholds_order_settings_cannot_widen(tmp_path):
    # The $10,000 ceiling is independent of the frozen policy: with the strategy's own
    # single-order limit raised to $20,000 the engine allows ~$10,019, but the hard
    # cap still withholds the whole order while its sibling submits.
    loose = replace(
        Settings(), risk=replace(Settings().risk, max_single_order_notional=20_000.0)
    )
    h = make_cycle(tmp_path, book=big_book(), settings=loose)
    policy = RiskPolicy.from_settings(loose)
    h.runtime.frozen = replace(
        h.runtime.frozen,
        risk_policy_id=policy.policy_id,
        risk_policy_spec=policy.spec,
    )
    h.runtime.risk_overrides = {"portfolio_value": 1_000_000}
    h.runtime.quote_prices = {"AAPL": 256.0, "MSFT": 500.0}
    # The policy change rehashes the strategy: replan and re-script under the new hash.
    stamp = RunStamp(
        run_id="cap-inputs",
        cycle_date=CYCLE,
        strategy_id=h.runtime.frozen.strategy_id,
        strategy_hash=h.runtime.frozen.strategy_hash,
        data_cutoff=CUTOFF,
    )
    h.plan = FakeOrderPlanner().plan(
        book=big_book(),
        pm=PmDecision(veto_rulings=(), gross_scale=1.0),
        run=stamp,
    )
    h.api._agents["risk_auditor"] = seat_agents(plan=h.plan)["risk_auditor"]
    aapl, msft = approved_from_plan(h.plan).orders
    executor_script(h, [msft], quotes={"MSFT": 500.0}, withheld=[aapl.order.intent_id])
    summary = h.runner.run()

    assert summary["status"] == "completed", summary
    # The engine's settings-derived limit would allow ~$10,019; the hard cap does not.
    assert summary["execution_prices"]["withheld"] == {
        aapl.order.intent_id: "order_notional_cap"
    }
    assert summary["execution_risk_withheld"] == {
        aapl.order.intent_id: "order_notional_cap: 10000"
    }
    assert [o["text"] for o in _seat_message(h, "executor")["paper_orders"]] == [
        msft.order.intent_id
    ]
    assert [e["result"] for e in confirmations(h)] == ["allow"]


def test_book_level_risk_failure_at_execution_prices_stops_the_whole_cycle(tmp_path):
    h = make_cycle(tmp_path, book=big_book())
    h.runtime.risk_overrides = {"portfolio_value": 1_000_000}
    h.runtime.quote_prices = {"AAPL": 256.0, "MSFT": 500.0}
    quotes = h.runtime.quotes

    def book_breaks(symbols):
        # The book-level failure appears with the order-specific one: never just withhold.
        h.runtime.risk_overrides["projected_gross_exposure"] = 5.0
        return quotes(symbols)

    h.runtime.quotes = book_breaks
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("stopped", "risk_block"), summary
    assert "gross_exposure" in summary["detail"]
    assert "execution_prices" not in summary
    assert not sessions(h, "executor") and not confirmations(h)


def test_execution_check_evaluates_the_shrunk_approved_quantity(tmp_path):
    # Regression: the Auditor shrank 39 AAPL to 20, but execution re-checked the planned
    # 39 at the limit price and stopped the cycle for an order that is really about $5,130.
    h = make_cycle(tmp_path, book=big_book())
    h.runtime.risk_overrides = {"portfolio_value": 1_000_000}
    h.runtime.quote_prices = {"AAPL": 256.0, "MSFT": 500.0}
    aapl, msft = approved_from_plan(h.plan).orders
    h.api._agents["risk_auditor"] = [
        thinking()
        + submit(
            "submit_risk_review",
            {
                "verdicts": [
                    {
                        "intent_id": aapl.order.intent_id,
                        "verdict": "shrink",
                        "shrink_qty": 20,
                        "audit_codes": ["single_order_notional"],
                    },
                    {"intent_id": msft.order.intent_id, "verdict": "approve"},
                ],
                "summary": "Shrank the largest order.",
            },
        )
    ]
    shrunk = replace(aapl, order=replace(aapl.order, quantity=20.0, reference_price=256.0))
    executor_script(h, [shrunk, msft], quotes={"AAPL": 256.0, "MSFT": 500.0})
    summary = h.runner.run()
    assert summary["status"] == "completed", summary
    approved = payload(h, ArtifactType.APPROVED_LIST)
    assert [(o.order.quantity, o.planned_qty) for o in approved.orders] == [
        (20.0, 39.0),
        (2.0, 2.0),
    ]
    assert summary["execution_prices"]["withheld"] == {}
    assert [e["result"] for e in confirmations(h)] == ["allow", "allow"]
    sent = {
        e["input"]["text"]: e["input"]["qty"]
        for s in h.api._sessions.values()
        for e in s.log
        if e.get("name") == "sim_trade_input_order"
    }
    assert float(sent[aapl.order.intent_id]) == 20.0


# --------------------------------------------------------- contract preflight (WP2)


def _bad_approved_order(symbol: str, intent_id: str = "intent_bad") -> ApprovedOrder:
    """An auditor+engine approved order whose paper contract cannot be built."""

    return ApprovedOrder(
        order=PaperOrder(
            intent_id=intent_id,
            strategy_id="cycle-test",
            symbol=symbol,
            side=OrderSide.BUY,
            quantity=1.0,
            reference_price=10.0,
            remark=intent_id,
        ),
        planned_qty=1.0,
        auditor_verdict="approve",
        engine=RiskDecision(
            intent_id=intent_id, allowed=True, checks=(), blocked_reason=None
        ),
    )


def _merge_with(order: ApprovedOrder, *, keep_planned: bool = True):
    """Wrap the real merge gate so a malformed order still reaches the approved list."""

    from foundry.artifacts.gate import merge_gate as real_merge_gate

    def tampered(plan, review, decisions, **kw):
        approved = real_merge_gate(plan, review, decisions, **kw)
        orders = (*approved.orders, order) if keep_planned else (order,)
        return replace(approved, orders=orders)

    return tampered


def test_one_malformed_order_is_withheld_not_the_batch(tmp_path, monkeypatch):
    """2026-11-20 regression shape: one bad order must not abort the healthy ones."""

    h = make_cycle(tmp_path)
    bad = _bad_approved_order("A.B.C")  # multi-suffix: fails canonical normalisation
    monkeypatch.setattr("foundry.ops.cycle.merge_gate", _merge_with(bad))
    planned = approved_from_plan(h.plan)
    executor_script(
        h,
        list(planned.orders),
        quotes={"AAPL": 250.0, "MSFT": 500.0},
        withheld=[bad.order.intent_id],
    )
    summary = h.runner.run()
    assert summary["status"] == "completed", summary

    # The malformed order is withheld durably with its exact contract code.
    assert summary["execution_contract_withheld"] == {bad.order.intent_id: "bad_symbol"}
    withheld = summary["execution_prices"]["withheld"]
    assert withheld[bad.order.intent_id] == "contract_invalid:bad_symbol"
    # Both healthy orders became instructions, passed the gate and were submitted.
    assert len(h.runner.confirm_gate.instructions) == 2
    assert [e["result"] for e in confirmations(h)] == ["allow", "allow"]
    message = _seat_message(h, "executor")
    assert message["withheld"][bad.order.intent_id] == "contract_invalid:bad_symbol"
    assert [o["text"] for o in message["paper_orders"]] == [
        o.order.intent_id for o in planned.orders
    ]
    # The report covers every approved intent; the withheld one is not_submitted.
    report = h.runner._load(ArtifactType.EXECUTION_REPORT)
    results = {r.intent_id: r.status for r in report.results}
    assert results[bad.order.intent_id].value == "not_submitted"
    # A rebuilt gate produces the same contract (restarts are contract-bound).
    h.runner.confirm_gate = None
    assert len(h.runner._gate().instructions) == 2


def test_every_order_contract_invalid_stops_s7_and_still_recovers(tmp_path, monkeypatch):
    """The incident shape: all approved orders malformed -> precise stop, not recon_break."""

    h = make_cycle(tmp_path)
    bad = _bad_approved_order("BF.B.C", intent_id="intent_bad")
    monkeypatch.setattr(
        "foundry.ops.cycle.merge_gate", _merge_with(bad, keep_planned=False)
    )
    summary = h.runner.run()

    assert (summary["status"], summary["reason"]) == ("stopped", "contract_invalid"), summary
    # The two-dimensional record: S7 stage x CONTRACT_VALIDATION class.
    assert summary["stop"] == {
        "stage": "S7",
        "failure": "CONTRACT_VALIDATION",
        "code": "S7::CONTRACT_VALIDATION",
    }
    assert summary["execution_contract_withheld"] == {bad.order.intent_id: "bad_symbol"}
    # Recovery still observed the broker book and reconciled cleanly; the strategy
    # was not suspended for a problem reconciliation never saw.
    assert summary["stages"]["S8"]["status"] == "done"
    assert payload(h, ArtifactType.RECONCILIATION).clean
    assert h.runtime.frozen.status is StrategyStatus.ACTIVE
    assert not sessions(h, "executor") and not confirmations(h)
    # A restart replays the durable verdict; nothing re-prices or re-seats.
    h.runner = CycleRunner(**h.kwargs)
    resumed = h.runner.run()
    assert (resumed["status"], resumed["reason"]) == ("stopped", "contract_invalid")
    assert resumed["stop"] == summary["stop"]


def test_held_class_share_exit_submits_us_dot_wire_form(tmp_path):
    """A held BF.B position is exitable: the contract formats US.BF.B for the broker."""

    position = BrokerPosition(symbol="BF.B", quantity=200.0, market_price=30.0)
    intent = OrderIntent(
        intent_id="intent_bfb_exit",
        strategy_id="cycle-test",
        symbol="BF.B",
        side=OrderSide.SELL,
        target_qty=0.0,
        current_qty=200.0,
        delta_qty=-200.0,
        reference_price=30.0,
        decision_timestamp=datetime(2026, 11, 18, 7, 30, tzinfo=ET),
        planned_execution_date=CYCLE,
        reason="exit held class share",
    )
    plan = OrderPlan(
        intents=(intent,),
        applied=PlanApplied(
            gross_scale=1.0, pause=False, accepted_vetoes=(), net_rebalance_scale=1.0
        ),
    )

    class FixedPlanner:
        def plan(self, **kw):
            return plan

    h = make_cycle(
        tmp_path,
        plan=plan,
        planner=FixedPlanner(),
        positions=(position,),
        approved=approved_from_plan(plan),
    )
    # Held shares stay in the universe so the exit can pass the engine; a planned
    # class-share entry would still fail symbol_in_universe (see test_runtime).
    h.runtime.risk_overrides = {
        "universe": frozenset({"AAPL", "MSFT", "BF.B"}),
        "us_listed_symbols": frozenset({"AAPL", "MSFT", "BF.B"}),
        "market_caps": {"AAPL": 3e12, "MSFT": 3e12, "BF.B": 5e9},
    }
    h.runtime.quote_prices = {"BF.B": 30.0}
    executor_script(h, list(approved_from_plan(plan).orders), quotes={"BF.B": 30.0})
    summary = h.runner.run()
    assert summary["status"] == "completed", summary

    (instruction,) = h.runner.confirm_gate.instructions
    wire = instruction.as_arguments()
    assert wire["symbol"] == "US.BF.B"
    assert wire["order_side"] == 2  # numeric sell side
    assert [e["result"] for e in confirmations(h)] == ["allow"]
    report = h.runner._load(ArtifactType.EXECUTION_REPORT)
    assert report.results[0].status.value == "submitted"


# ------------------------------------------------------- stop taxonomy / S8 (WP4)


def test_s8_reads_the_broker_book_before_rebuilding_the_gate(tmp_path):
    """Recovery is broker-first: claims come from execution.sqlite, and the gate is
    rebuilt only to attach reconciled IDs after a durable clean verdict."""

    h = make_cycle(tmp_path)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary

    events: list[str] = []
    original_orders = h.broker.orders
    h.broker.orders = lambda session: (
        events.append("broker_read"),
        original_orders(session),
    )[1]
    original_gate = h.runner._build_gate
    h.runner._build_gate = lambda: (events.append("gate_build"), original_gate())[1]
    h.runner.confirm_gate = None
    h.runner._stage_name = "S8"
    h.runner.s8()

    assert "gate_build" in events
    assert events.index("broker_read") < events.index("gate_build")


def test_s8_gate_rebuild_failure_is_gate_build_not_recon_break(tmp_path):
    h = make_cycle(tmp_path)
    summary = h.runner.run()
    assert summary["status"] == "completed", summary

    # Corrupt the recorded prices: a rebuilt gate now produces a different
    # contract, which the durable execution store refuses (binding mismatch).
    h.runner.confirm_gate = None
    h.runner._stage_name = "S8"
    prices = h.runner.summary["execution_prices"]["prices"]
    prices[next(iter(prices))] = "999999.0"
    try:
        h.runner.s8()
    except GateBuildError as exc:
        assert h.runner._stop(exc).code == "S8::GATE_BUILD"
    else:
        pytest.fail("expected GateBuildError")


def test_s8_broker_read_failure_is_broker_io(tmp_path):
    h = make_cycle(tmp_path)
    h.runner.run()
    h.runner._stage_name = "S8"

    def unreachable(session):
        raise BrokerReadError("broker session unreachable")

    h.broker.orders = unreachable
    try:
        h.runner.s8()
    except BrokerReadError as exc:
        assert h.runner._stop(exc).code == "S8::BROKER_IO"
    else:
        pytest.fail("expected BrokerReadError")


def test_failure_classification_is_closed_and_stage_bound():
    assert failure_class(GateBuildError("x")) is FailureClass.GATE_BUILD
    assert failure_class(BrokerReadError("x")) is FailureClass.BROKER_IO
    assert failure_class(ValueError("x")) is FailureClass.INTERNAL
    assert StopStage.of("s7") is StopStage.S7
    with pytest.raises(ValueError):
        StopStage.of("bogus")


# ----------------------------------------------------------------- hold days


def test_hold_day_completes_with_reconciliation_and_no_auditor_or_executor(tmp_path):
    # Regression: an empty plan (most days of a monthly rebalance) was recorded as a
    # stopped cycle and S8 never ran.
    h = make_cycle(tmp_path, variants={"researcher": "timed_out"})
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("completed", "no_orders"), summary
    assert payload(h, ArtifactType.ORDER_PLAN).intents == ()
    assert summary["stages"]["S8"]["status"] == "done"
    assert not {"S5", "S6", "wait_open", "S7"} & set(summary["stages"])
    assert not sessions(h, "risk_auditor") and not sessions(h, "executor")
    assert set(h.runner.artifacts) == {
        ArtifactType.SIGNAL_BOOK,
        ArtifactType.RESEARCHER_REVIEW,
        ArtifactType.PM_DECISION,
        ArtifactType.ORDER_PLAN,
        ArtifactType.BROKER_RESULTS,
        ArtifactType.RECONCILIATION,
    }
    assert payload(h, ArtifactType.RECONCILIATION).clean
    assert h.store.verify_all() == 6
    assert not (tmp_path / "execution.sqlite").exists()


def test_completed_hold_day_restart_returns_the_stored_summary(tmp_path):
    h = make_cycle(tmp_path, variants={"researcher": "timed_out"})
    first = h.runner.run()
    assert first["status"] == "completed", first
    count = len(h.api._sessions)
    reconciled = len(h.runner.reconciler.runs)
    # Neither a late restart nor a later halt may rewrite a completed hold day.
    h.clock.advance(6 * 3600)
    h.runner.kill_switch.activate(actor="test", reason="halt after the hold day")
    h.runner = CycleRunner(**h.kwargs)
    second = h.runner.run()
    assert second == first
    assert len(h.api._sessions) == count
    assert len(h.runner.reconciler.runs) == reconciled
    assert h.runner.progress.summary(first["run_id"]) == first


def test_hold_day_crash_during_s8_reconciles_on_restart(tmp_path):
    h = make_cycle(tmp_path, variants={"researcher": "timed_out"})

    def crash():
        raise SystemExit("crashed during the hold-day reconciliation")

    h.runner.s8 = crash
    with pytest.raises(SystemExit):
        h.runner.run()
    count = len(h.api._sessions)
    h.runner = CycleRunner(**h.kwargs)
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("completed", "no_orders"), summary
    assert summary["stages"]["S8"]["status"] == "done"
    assert len(h.api._sessions) == count


def test_hold_day_reconciliation_break_is_not_a_completed_cycle(tmp_path):
    h = make_cycle(tmp_path, variants={"researcher": "timed_out"})
    s8 = h.runner.s8

    def broken():
        h.runner.reconciler.result = Reconciliation(positions_match=False, orders_match=True)
        return s8()

    h.runner.s8 = broken
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("stopped", "recon_break"), summary
    assert h.runtime.frozen.status is StrategyStatus.SUSPENDED


def test_hold_day_broker_order_is_unmatched_and_kills(tmp_path):
    h = make_cycle(tmp_path, variants={"researcher": "timed_out"})
    h.broker.order_source = None
    s8 = h.runner.s8

    def foreign():
        h.broker.facts.orders = (
            BrokerOrderResult(
                intent_id="foreign-intent",
                status=BrokerOrderStatus.ACCEPTED,
                broker_order_id="foreign-broker-order",
                received_at=h.clock.now_et(),
            ),
        )
        return s8()

    h.runner.s8 = foreign
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("stopped", "recon_break"), summary
    assert h.runner.kill_switch.blocks_orders


def test_pm_pause_with_an_empty_plan_stays_stopped(tmp_path):
    h = make_cycle(tmp_path)
    h.api._agents["pm"] = [
        thinking()
        + submit(
            "submit_pm_decision",
            {
                "veto_rulings": [],
                "gross_scale": 0.0,
                "pause": True,
                "pause_code": "market_event",
                "rationale": "Pausing for a dated market event; no orders this cycle.",
                "summary": "Paused.",
            },
        )
    ]
    summary = h.runner.run()
    assert (summary["status"], summary["reason"]) == ("stopped", "pm_pause"), summary
    assert "S8" not in summary["stages"]
    assert not sessions(h, "risk_auditor") and not sessions(h, "executor")
