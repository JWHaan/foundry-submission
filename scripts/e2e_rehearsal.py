"""End-to-end offline S1-S8 rehearsal of the hardened paper-trading pipeline.

Drives one real ``CycleRunner`` through S1-S8 against deterministic in-memory
fakes on the production seams (the same dependency-injection points
``tools/run_cycle.build_runner`` and ``tests/ops/test_cycle.py`` use): real
``ArtifactStore``, ``LedgerStore`` + ``LedgerSync`` + ``LedgerReconciler``,
``OrderConfirmGate`` + ``ExecutionStore`` claims, ``SeatRunner`` over
``FakeQoder``. No network, tokens, MCP/Qoder calls, sessions or broker orders.

Three injected faults, mirroring the hardening lanes under test:

1. A contract-invalid order reaches the approved list. ``BF.B`` is a valid
   class-share symbol under the canonical grammar (``US.BF.B`` wire form), so
   the defect is a malformed ``intent_id`` — ``intent_BF.B`` embeds the raw
   dotted symbol and fails ``intent_text`` — which per-order contract
   preflight must withhold as ``contract_invalid:bad_intent_id`` without
   aborting the batch or emitting an instruction for it.
2. A two-generation fill: the AAPL order is first observed partially filled
   (S8) and later with a larger cumulative fill (a further observation, exactly
   what the EOD job runs). Each generation carries a broker fee the ledger
   absorbs as a *distinct* fee event via ``infer_fee`` + ``FeeCover``
   watermarks; cash reconciles exactly, with no ``CASH_MISMATCH`` and no
   suspension.
3. A broker rejection: the MSFT order is rejected at the broker, recorded and
   reconciled as rejected, without contaminating the healthy order.

Usage::

    uv run python scripts/e2e_rehearsal.py [--root DIR]

``--root`` must name an empty or absent directory; omitted, a fresh one is
created under ``/tmp``. Exit 0 iff every VERIFY invariant holds.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from foundry.artifacts.contracts import ExecutionReport
from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.pack import ContextPackIndex, EvidenceItem
from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    OrderPlan,
    PlanApplied,
    SignalBook,
    SignalTarget,
    record_from_json,
)
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType
from foundry.broker.fills import LedgerSync, bootstrap_ledger
from foundry.broker.reconcile import LedgerReconciler
from foundry.cloud.execution_contract import (
    PLACE_TOOL,
    PaperAccountContext,
    build_instructions,
)
from foundry.cloud.execution_store import ExecutionStore
from foundry.cloud.fake import FakeQoder, mcp_call, submit, thinking
from foundry.cloud.runner import SeatRunner
from foundry.cloud.seats import SeatSpec
from foundry.core.config import Settings
from foundry.core.enums import BrokerOrderStatus, OrderSide, StrategyStatus
from foundry.core.ids import content_hash
from foundry.domain.order import (
    BrokerOrderResult,
    BrokerPosition,
    OrderIntent,
    PaperOrder,
    deterministic_intent_id,
)
from foundry.domain.reconciliation import ReconBreakType
from foundry.domain.risk import RiskContext, RiskDecision
from foundry.domain.strategy import FrozenStrategy
from foundry.domain.symbol import CanonicalSymbol
from foundry.ledger import LedgerStore
from foundry.ops.cycle import CycleRunner
from foundry.ops.interfaces import CycleChecks, CycleConfig
from foundry.ops.limiter import SqliteSubmissionLimiter
from foundry.ops.pricing import Quote, marketable_limits
from foundry.ops.schedule import ET
from foundry.risk.kill_switch import KillSwitch
from foundry.risk.kill_switch_store import SqliteKillSwitchStore
from foundry.risk.policy import RiskPolicy

# --------------------------------------------------------------------- scenario

#: A regular competition session (not Thanksgiving or the early close).
CYCLE = date(2026, 11, 18)
CUTOFF = date(2026, 11, 17)
ACCOUNT = PaperAccountContext(acc_id="paper-001", market=100, verified_paper=True)
BASE_CASH = 10_000.0
STRATEGY_ID = "cycle-test"

#: The malformed order: symbol ``BF.B`` (a parseable class share) carried on an
#: intent id that illegally embeds the dotted symbol — fails ``intent_text``.
BAD_INTENT_ID = "intent_BF.B"
BAD_SYMBOL = "BF.B"
BAD_QTY = 20.0
BAD_PRICE = 30.0

AAPL_FILL_PARTIAL = 2.0
AAPL_FILL_FULL = 4.0
FEE_PER_FILL = 0.99

SEATS = ("researcher", "pm", "risk_auditor", "executor")


def _quote(symbol: str, price: float, as_of: datetime) -> Quote:
    return Quote(
        symbol=symbol,
        bid=round(price * 0.999, 2),
        ask=round(price * 1.001, 2),
        as_of=as_of,
    )


# ----------------------------------------------------------------------- fakes


class RehearsalClock:
    """Sleeping advances both ET wall time and the monotonic counter, without blocking."""

    def __init__(self, start: datetime) -> None:
        self._now = start
        self._monotonic = 0.0

    def now_et(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def sleep(self, seconds: float) -> None:
        self._monotonic += seconds
        self._now += timedelta(seconds=seconds)

    def advance(self, seconds: float) -> None:
        self.sleep(seconds)


class FixedBookBuilder:
    """S1 always returns the rehearsal book."""

    def __init__(self, book: SignalBook) -> None:
        self.book = book

    def build(self, *, run: RunStamp, positions: tuple, cash: float) -> SignalBook:
        return self.book


class RehearsalPlanner:
    """S4 returns the fixed plan bound to the frozen strategy's real stamp fields."""

    def __init__(self, strategy: FrozenStrategy) -> None:
        stamp = datetime.combine(CYCLE, time(13, 30), tzinfo=UTC)

        def intent(symbol: str, target: float, price: float, reason: str) -> OrderIntent:
            return OrderIntent(
                intent_id=deterministic_intent_id(
                    strategy_id=strategy.strategy_id,
                    strategy_hash=strategy.strategy_hash,
                    symbol=symbol,
                    planned_execution_date=CYCLE,
                    target_qty=target,
                    current_qty=0.0,
                ),
                strategy_id=strategy.strategy_id,
                symbol=symbol,
                side=OrderSide.BUY,
                target_qty=target,
                current_qty=0.0,
                delta_qty=target,
                reference_price=price,
                decision_timestamp=stamp,
                planned_execution_date=CYCLE,
                reason=reason,
            )

        self.fixed = OrderPlan(
            intents=(
                intent("AAPL", 4.0, 250.0, "rebalance entry"),
                intent("MSFT", 2.0, 500.0, "rebalance entry"),
                OrderIntent(
                    intent_id=BAD_INTENT_ID,
                    strategy_id=strategy.strategy_id,
                    symbol=BAD_SYMBOL,
                    side=OrderSide.BUY,
                    target_qty=BAD_QTY,
                    current_qty=0.0,
                    delta_qty=BAD_QTY,
                    reference_price=BAD_PRICE,
                    decision_timestamp=stamp,
                    planned_execution_date=CYCLE,
                    reason="rebalance entry (upstream defect: raw symbol leaked into intent id)",
                ),
            ),
            applied=PlanApplied(
                gross_scale=1.0, pause=False, accepted_vetoes=(), net_rebalance_scale=1.0
            ),
        )

    def plan(self, *, book: SignalBook, pm: Any, run: RunStamp, positions=(), entries_frozen=False):
        return self.fixed


class RehearsalRuntime:
    """RuntimeControls: an ACTIVE frozen strategy, fresh checks, and a risk context
    in which all three names are eligible — the malformed intent must be engine-
    and auditor-approved so that contract preflight is what isolates it."""

    def __init__(self, clock: RehearsalClock) -> None:
        self.clock = clock
        policy = RiskPolicy.from_settings(Settings())
        self.frozen = FrozenStrategy(
            strategy_id=STRATEGY_ID,
            version=1,
            source_candidate_id="e2e-rehearsal",
            signal_dsl={"signal": "e2e"},
            canonical_signal="e2e",
            universe_spec={},
            portfolio_spec={},
            rebalance_spec={},
            execution_spec={},
            cost_spec={},
            risk_policy_id=policy.policy_id,
            risk_policy_spec=policy.spec,
            data_cutoff=CUTOFF,
            approved_by="e2e-rehearsal",
            approved_at=clock.now_et(),
            frozen_at=clock.now_et(),
            status=StrategyStatus.ACTIVE,
        )
        self.data_as_of = datetime(2026, 11, 17, 16, 0, tzinfo=ET)
        self.quote_prices = {"AAPL": 250.0, "MSFT": 500.0}
        self.placed_count = lambda: 0

    def strategy(self) -> FrozenStrategy:
        return self.frozen

    def save_strategy(self, strategy: FrozenStrategy, transition: Any) -> None:
        self.frozen = strategy

    def checks(self) -> CycleChecks:
        return CycleChecks(
            data_as_of=self.data_as_of,
            quotes_as_of=self.clock.now_et(),
            data_quality_ok=True,
            budget_ok=True,
        )

    def quotes(self, symbols: tuple[str, ...]) -> dict[str, Quote]:
        now = self.clock.now_et()
        return {
            s: _quote(s, p, now) for s, p in self.quote_prices.items() if s in symbols
        }

    def risk_context(
        self,
        plan: OrderPlan,
        *,
        claimed: frozenset[str] = frozenset(),
        deployment_phase: bool | None = None,
    ) -> RiskContext:
        notionals = {i.symbol: i.target_qty * i.reference_price for i in plan.intents}
        context = RiskContext(
            strategy_status=self.frozen.status,
            is_paper_environment=True,
            data_is_fresh=True,
            market_session_valid=True,
            universe=frozenset({"AAPL", "MSFT", "BF.B"}),
            portfolio_value=100_000,
            projected_position_notionals=notionals,
            projected_gross_exposure=sum(abs(n) for n in notionals.values()) / 100_000,
            projected_net_exposure=sum(notionals.values()) / 100_000,
            cycle_turnover=sum(i.quantity * i.reference_price for i in plan.intents) / 100_000,
            available_buying_power=10_000,
            projected_buy_notional=2000,
            projected_position_count=len(plan.intents),
            orders_submitted_today=self.placed_count(),
            market_caps={"AAPL": 3e12, "MSFT": 3e12, "BF.B": 5e9},
            us_listed_symbols=frozenset({"AAPL", "MSFT", "BF.B"}),
            available_short_buying_power=10_000,
        )
        if deployment_phase is not None:
            context = replace(context, deployment_phase=deployment_phase)
        return context


class RehearsalBroker:
    """Deterministic paper broker.

    Orders, positions and cash are all derived from the durable gate decisions
    (``user.tool_confirmation`` allows) visible in the scripted executor
    sessions — exactly the ``order_source`` pattern used by the ops tests. The
    ``phase`` flag moves AAPL from its partial fill to its grown cumulative
    fill; ``cash_adjust`` simulates an extra unexplained broker cash drop for
    the negative fee-inference probe.
    """

    def __init__(
        self,
        api: FakeQoder,
        clock: RehearsalClock,
        account: PaperAccountContext,
        *,
        base_cash: float,
        outcomes: dict[str, dict[str, Any]],
    ) -> None:
        self.api = api
        self.clock = clock
        self._account = account
        self.base_cash = base_cash
        self.outcomes = outcomes
        self.phase = "partial"
        self.cash_adjust = 0.0

    def placed(self) -> list[dict[str, Any]]:
        """``sim_trade_input_order`` events the gate allowed, in script order."""
        events: list[dict[str, Any]] = []
        for session in self.api._sessions.values():
            allowed = {
                e["tool_use_id"]
                for e in session.sent_events
                if e["type"] == "user.tool_confirmation" and e["result"] == "allow"
            }
            for event in session.log:
                if event.get("name") == PLACE_TOOL and event.get("id") in allowed:
                    events.append(event)
        return events

    def _fill_qty(self, intent_id: str) -> float:
        outcome = self.outcomes.get(intent_id)
        if outcome is None or outcome["kind"] != "fill":
            return 0.0
        return outcome["partial"] if self.phase == "partial" else outcome["full"]

    def positions(self) -> tuple[BrokerPosition, ...]:
        seen: dict[str, tuple[float, float]] = {}
        for event in self.placed():
            args = event["input"]
            qty = self._fill_qty(args["text"])
            if qty > 0:
                symbol = CanonicalSymbol.parse(args["symbol"]).bare
                seen[symbol] = (qty, float(args["price"]))
        return tuple(
            BrokerPosition(symbol=s, quantity=q, market_price=p)
            for s, (q, p) in seen.items()
        )

    def orders(self, session: date) -> tuple[BrokerOrderResult, ...]:
        results = []
        for n, event in enumerate(self.placed(), start=1):
            args = event["input"]
            intent_id = args["text"]
            symbol = CanonicalSymbol.parse(args["symbol"]).bare
            side = "BUY" if int(args["order_side"]) == 1 else "SELL"
            quantity = float(args["qty"])
            meta = {
                "intent_id": intent_id,
                "symbol": symbol,
                "side": side,
                "order_quantity": quantity,
            }
            outcome = self.outcomes.get(intent_id)
            if outcome is None or outcome["kind"] == "reject":
                results.append(
                    BrokerOrderResult(
                        intent_id=intent_id,
                        status=BrokerOrderStatus.REJECTED,
                        broker_order_id=f"B{n:05d}",
                        raw_metadata={**meta, "order_state": "rejected", "status_code": 0},
                        received_at=self.clock.now_et(),
                    )
                )
                continue
            if self.phase == "partial":
                state, status, code = "working", BrokerOrderStatus.ACCEPTED, 2
            else:
                state, status, code = "filled", BrokerOrderStatus.FILLED, 4
            results.append(
                BrokerOrderResult(
                    intent_id=intent_id,
                    status=status,
                    broker_order_id=f"B{n:05d}",
                    filled_quantity=self._fill_qty(intent_id),
                    average_fill_price=float(args["price"]),
                    raw_metadata={**meta, "order_state": state, "status_code": code},
                    received_at=self.clock.now_et(),
                )
            )
        return tuple(results)

    def cash(self) -> float:
        total = self.base_cash + self.cash_adjust
        for event in self.placed():
            args = event["input"]
            outcome = self.outcomes.get(args["text"])
            if outcome is None or outcome["kind"] != "fill":
                continue
            qty = self._fill_qty(args["text"])
            if qty > 0:
                fees = FEE_PER_FILL * (1 if self.phase == "partial" else 2)
                total -= qty * float(args["price"]) + fees
        return total

    def account(self) -> PaperAccountContext:
        return self._account


# ---------------------------------------------------------------------- seats


def seat_specs() -> dict[str, SeatSpec]:
    specs = {}
    for seat, artifact, vault in (
        ("researcher", ArtifactType.RESEARCHER_REVIEW, "moomoo-read"),
        ("pm", ArtifactType.PM_DECISION, "moomoo-read"),
        ("risk_auditor", ArtifactType.RISK_REVIEW, "moomoo-read"),
        ("executor", ArtifactType.EXECUTION_REPORT, "moomoo-trade"),
    ):
        specs[seat] = SeatSpec(
            seat=seat,
            artifact_type=artifact,
            agent_id=seat,
            agent_version=1,
            environment_id="env-e2e",
            vault_ids=(vault,),
            prompt_version="e2e-v1",
            model="fake",
            deadline_s=30.0,
        )
    return specs


def executor_steps(plan: OrderPlan, account: PaperAccountContext) -> list:
    """Ask-gated placements for the priced orders plus the execution report.

    Instructions are rebuilt exactly the way the gate builds them — the same
    ``marketable_limits``/``build_instructions`` production calls — so the gate
    contract check matches field-for-field. The malformed intent is priced out
    (withheld) and reported ``not_submitted``.
    """

    preview = ApprovedList(
        orders=tuple(
            ApprovedOrder(
                order=PaperOrder.from_intent(i),
                planned_qty=i.quantity,
                auditor_verdict="approve",
                engine=RiskDecision(
                    intent_id=i.intent_id, allowed=True, checks=(), blocked_reason=None
                ),
            )
            for i in plan.intents
        )
    )
    priced_now = datetime(2026, 11, 18, 9, 35, tzinfo=ET)
    config = CycleConfig()
    quotes = {s: _quote(s, p, priced_now) for s, p in {"AAPL": 250.0, "MSFT": 500.0}.items()}
    priced = marketable_limits(
        preview,
        quotes,
        now=priced_now,
        buffer_bps=config.limit_buffer_bps,
        collar=config.price_collar,
        max_quote_age=timedelta(minutes=5),
    )
    instructions = build_instructions(preview, account, limit_prices=priced.prices).instructions
    steps = [
        thinking()
        + mcp_call(PLACE_TOOL, i.as_arguments(), None, permission="ask")
        for i in instructions
    ]
    results = [
        {
            "intent_id": instruction.text,
            "status": "submitted",
            "broker_order_id": f"B{n:05d}",
        }
        for n, instruction in enumerate(instructions, start=1)
    ]
    results.append({"intent_id": BAD_INTENT_ID, "status": "not_submitted"})
    steps.append(
        thinking()
        + submit(
            "submit_execution_report",
            {
                "results": results,
                "summary": "Placed the two priced orders; the malformed intent stayed withheld.",
            },
        )
    )
    return steps


def seat_agents(book: SignalBook, plan: OrderPlan, account: PaperAccountContext) -> dict:
    return {
        "researcher": [
            thinking()
            + submit(
                "submit_researcher_review",
                {
                    "decisions": [
                        {"symbol": s, "decision": "keep"} for s in book.scope
                    ],
                    "summary": f"Kept all {len(book.scope)} names; no overnight events.",
                },
            )
        ],
        "pm": [
            thinking()
            + submit(
                "submit_pm_decision",
                {
                    "veto_rulings": [],
                    "gross_scale": 1.0,
                    "pause": False,
                    "summary": "Full scale; no vetoes to rule on.",
                },
            )
        ],
        "risk_auditor": [
            thinking()
            + submit(
                "submit_risk_review",
                {
                    "verdicts": [
                        {"intent_id": i.intent_id, "verdict": "approve"}
                        for i in plan.intents
                    ],
                    "summary": "Approved all planned orders.",
                },
            )
        ],
        "executor": executor_steps(plan, account),
    }


# -------------------------------------------------------------------- harness


def rehearsal_book() -> SignalBook:
    return SignalBook(
        targets=(
            SignalTarget(
                symbol="AAPL",
                side=OrderSide.BUY,
                rank=1,
                signal_value=0.91,
                target_qty=4,
                current_qty=0,
                reference_price=250.0,
            ),
            SignalTarget(
                symbol="MSFT",
                side=OrderSide.BUY,
                rank=2,
                signal_value=0.74,
                target_qty=2,
                current_qty=0,
                reference_price=500.0,
            ),
            SignalTarget(
                symbol=BAD_SYMBOL,
                side=OrderSide.BUY,
                rank=3,
                signal_value=0.33,
                target_qty=BAD_QTY,
                current_qty=0,
                reference_price=BAD_PRICE,
            ),
        ),
        scope=("AAPL", "MSFT", BAD_SYMBOL),
        rebalance_due=True,
    )


def rehearsal_pack(symbols: tuple[str, ...]) -> ContextPackIndex:
    evidence = tuple(
        EvidenceItem(
            ref=f"ev-{s.lower()}-news",
            kind="news",
            symbol=s,
            source="moomoo-news-search",
            as_of=datetime(2026, 11, 18, 11, 5, tzinfo=UTC),
        )
        for s in symbols
    )
    return ContextPackIndex(
        pack_sha256=content_hash([e.model_dump(mode="json") for e in evidence]),
        built_at=datetime(2026, 11, 18, 12, 0, tzinfo=UTC),
        evidence=evidence,
    )


def build(root: Path) -> SimpleNamespace:
    """Wire the rehearsal: real stores/ledger/reconciler/gate, fake seats/broker."""
    (root / "artifacts").mkdir(parents=True, exist_ok=True)
    clock = RehearsalClock(datetime(2026, 11, 18, 7, 30, tzinfo=ET))
    runtime = RehearsalRuntime(clock)
    planner = RehearsalPlanner(runtime.frozen)
    book = rehearsal_book()
    api = FakeQoder(
        seat_agents(book, planner.fixed, ACCOUNT),
        now=clock.now_et,
    )
    aapl_id = planner.fixed.intents[0].intent_id
    msft_id = planner.fixed.intents[1].intent_id
    broker = RehearsalBroker(
        api,
        clock,
        ACCOUNT,
        base_cash=BASE_CASH,
        outcomes={
            aapl_id: {"kind": "fill", "partial": AAPL_FILL_PARTIAL, "full": AAPL_FILL_FULL},
            msft_id: {"kind": "reject"},
        },
    )
    runtime.placed_count = lambda: len(broker.placed())
    store = ArtifactStore(root / "artifacts")
    ledger = LedgerStore(root / "ledger.sqlite", account=ACCOUNT)
    execution_path = store.root / "execution.sqlite"
    baseline_run = RunStamp(
        run_id="ledger-baseline",
        cycle_date=CYCLE,
        strategy_id=runtime.frozen.strategy_id,
        strategy_hash=runtime.frozen.strategy_hash,
        data_cutoff=CUTOFF,
    )
    bootstrap_ledger(
        ledger,
        broker=broker,
        account=ACCOUNT,
        execution_path=execution_path,
        run=baseline_run,
        now=clock.now_et(),
    )
    # Each observation must land at a distinct instant: record_snapshot keys on
    # (run_id, observed_at), and a frozen-step clock would collide the last
    # wait_for_open safety reconcile with S8's. Production's wall clock moves on
    # its own; the scripted clock needs the nudge (the integration tests do the
    # same via their observation_time wrapper).
    def observation_time() -> datetime:
        clock.advance(0.001)
        return clock.now_et()

    reconciler = LedgerReconciler(
        ledger,
        account=ACCOUNT,
        now=observation_time,
        sync=LedgerSync(ledger, store, execution_path=execution_path, account=ACCOUNT),
    )
    runner = CycleRunner(
        store=store,
        builder=FixedBookBuilder(book),
        planner=planner,
        broker=broker,
        reconciler=reconciler,
        runtime=runtime,
        clock=clock,
        kill_switch=KillSwitch(SqliteKillSwitchStore.create(root / "kill.sqlite")),
        account=ACCOUNT,
        limiter=SqliteSubmissionLimiter(root / "limiter.sqlite"),
        seat_runner=SeatRunner(
            api,
            store,
            clock=clock.monotonic,
            now=clock.now_et,
            sleep=clock.sleep,
            watchdog=False,
        ),
        seats=seat_specs(),
        pack=rehearsal_pack(book.scope),
        data_cutoff=CUTOFF,
        settings=Settings(),
        config=CycleConfig(),
        sleep=clock.sleep,
    )
    return SimpleNamespace(
        runner=runner,
        api=api,
        clock=clock,
        runtime=runtime,
        broker=broker,
        store=store,
        ledger=ledger,
        reconciler=reconciler,
        plan=planner.fixed,
        execution_path=execution_path,
    )


# ------------------------------------------------------------------ reporting


def _log(stage: str, message: str) -> None:
    print(f"[{stage:<7}] {message}")


def _placed_events(h: SimpleNamespace) -> list[dict[str, Any]]:
    return h.broker.placed()


def _confirmations(h: SimpleNamespace) -> list[dict[str, Any]]:
    return [
        e
        for s in h.api._sessions.values()
        for e in s.sent_events
        if e["type"] == "user.tool_confirmation"
    ]


def _executor_message(h: SimpleNamespace) -> dict[str, Any]:
    for s in h.api._sessions.values():
        if s.agent_id == "executor":
            return json.loads(s.sent_events[0]["content"][0]["text"])
    return {}


def _payload(h: SimpleNamespace, artifact_type: ArtifactType) -> Any:
    return record_from_json(h.runner.artifacts[artifact_type].payload, artifact_type)


def _claims(h: SimpleNamespace) -> dict[str, Any]:
    if not ExecutionStore.exists(h.execution_path):
        return {}
    return {
        c.intent_id: c
        for c in ExecutionStore.read_claims(h.execution_path, account=ACCOUNT)
    }


def _projected_cash(h: SimpleNamespace) -> float:
    view = h.ledger.view()
    approved = {o.intent_id: o for o in view.approved_orders}
    fill_cash = 0.0
    for fill in view.fills:
        order = approved.get(fill.intent_id)
        if order is None:
            continue
        sign = -1.0 if order.side is OrderSide.BUY else 1.0
        fill_cash += sign * fill.cumulative_notional
    return view.cash - sum(fee.amount for fee in view.fees) + fill_cash


# ------------------------------------------------------------------- verify


def _describe_broker(order: BrokerOrderResult) -> str:
    state = order.raw_metadata.get("order_state", "?")
    if order.filled_quantity is not None:
        qty = order.filled_quantity
        price = order.average_fill_price
        return f"{order.broker_order_id} {state} {qty:g}@{price:g}"
    return f"{order.broker_order_id} {state}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="rehearsal root (must be empty/new); default: fresh dir under /tmp",
    )
    args = parser.parse_args(argv)

    if args.root is None:
        root = Path(tempfile.mkdtemp(prefix="foundry-e2e-", dir="/tmp"))
    else:
        root = args.root
        if root.exists() and any(root.iterdir()):
            print(
                f"ERROR: --root {root} is not empty; refusing to touch existing data",
                file=sys.stderr,
            )
            return 2
        root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()

    _log("setup", f"root={root} session={CYCLE} account={ACCOUNT.acc_id} strategy={STRATEGY_ID}")
    h = build(root)
    aapl_id, msft_id, bad_id = (i.intent_id for i in h.plan.intents)
    _log("plan", f"intents=3 aapl={aapl_id} msft={msft_id} malformed={bad_id}({BAD_SYMBOL})")
    _log(
        "faults",
        "malformed-intent-id(contract_invalid) | partial-then-grown fill | rejected order",
    )
    _log("run", f"clock={h.clock.now_et().isoformat()} (waits for the 09:35 ET open)")

    summary = h.runner.run()

    for stage in ("guard", "S1", "S2", "S3", "S4", "S5", "S6", "wait_open", "S7", "S8"):
        row = summary.get("stages", {}).get(stage, {})
        detail = f"status={row.get('status')}"
        if row.get("artifact_id"):
            detail += f" artifact={row['artifact_id'][:12]}…"
        _log(stage, detail)
    _log(
        "run",
        f"status={summary['status']} reason={summary['reason']} "
        f"health={summary['seat_health']}",
    )
    withheld = summary.get("execution_contract_withheld", {})
    prices = summary.get("execution_prices", {})
    _log(
        "S7",
        f"contract_preflight withheld={withheld} prices={list(prices.get('prices', {}))}",
    )
    confirmations = _confirmations(h)
    placed_texts = [e["input"]["text"] for e in _placed_events(h)]
    _log(
        "exec",
        f"gate confirmations={[c['result'] for c in confirmations]} placed={len(placed_texts)}",
    )
    broker_results = _payload(h, ArtifactType.BROKER_RESULTS).results
    _log("S8", "broker_results=" + ", ".join(_describe_broker(o) for o in broker_results))
    s8_recon_json = summary["recovery_observation"]["reconciliation"]
    s8_clean = (
        s8_recon_json["positions_match"]
        and s8_recon_json["orders_match"]
        and not s8_recon_json["breaks"]
    )
    view = h.ledger.view()
    _log("S8", f"fees={[f.amount for f in view.fees]} recon_clean={s8_clean}")

    # --- the second broker observation: the grown cumulative fill (the EOD leg).
    h.broker.phase = "grown"
    h.clock.advance(60)
    _log("S8b", f"grown fill observed at {h.clock.now_et().isoformat()} (EOD-style re-observation)")
    recon_grown = h.reconciler.reconcile(run=h.runner.stamp, broker=h.broker)
    fees_after_grown = h.ledger.view().fees
    _log("S8b", f"recon_clean={recon_grown.clean} fees={[f.amount for f in fees_after_grown]}")

    # --- idempotent replay: identical broker truth must not add a third fee.
    h.clock.advance(60)
    recon_replay = h.reconciler.reconcile(run=h.runner.stamp, broker=h.broker)

    # --- negative probe: an unexplained extra cash drop must still break.
    h.broker.cash_adjust = -1.0
    h.clock.advance(60)
    recon_probe = h.reconciler.reconcile(run=h.runner.stamp, broker=h.broker)
    _log("probe", f"extra $1.00 shortfall -> {[b.break_type.value for b in recon_probe.breaks]}")

    # ------------------------------------------------------------------ verify
    report = ExecutionReport.model_validate(
        h.runner.artifacts[ArtifactType.EXECUTION_REPORT].payload
    )
    report_status = {r.intent_id: r.status.value for r in report.results}
    message = _executor_message(h)
    claims = _claims(h)
    view = h.ledger.view()
    fees = list(view.fees)
    fills = {f.broker_order_id: f for f in view.fills}
    broker_cash = h.broker.cash() - h.broker.cash_adjust  # exclude the probe offset
    projected = _projected_cash(h)
    cash_diff = projected - broker_cash
    stage_statuses = {k: v["status"] for k, v in summary.get("stages", {}).items()}
    expected_stages = {"guard", "S1", "S2", "S3", "S4", "S5", "S6", "wait_open", "S7", "S8"}

    checks: list[tuple[str, str, bool, str]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append((name, "PASS" if ok else "FAIL", ok, detail))

    check(
        "cycle_completed",
        summary["status"] == "completed" and summary["reason"] is None,
        f"status={summary['status']} reason={summary['reason']}",
    )
    check(
        "stages_done",
        expected_stages <= set(stage_statuses)
        and all(stage_statuses.get(s) == "done" for s in expected_stages),
        f"stages={stage_statuses}",
    )
    check(
        "seat_health_valid",
        summary["seat_health"] == dict.fromkeys(SEATS, "valid"),
        f"seat_health={summary['seat_health']}",
    )
    verified = h.store.verify_all()
    check("artifacts_verified", verified == 9, f"verified_artifacts={verified}")
    check(
        "malformed_withheld",
        withheld == {BAD_INTENT_ID: "bad_intent_id"},
        f"execution_contract_withheld={withheld}",
    )
    check(
        "withheld_reason",
        prices.get("withheld", {}).get(BAD_INTENT_ID) == "contract_invalid:bad_intent_id",
        f"execution_prices.withheld={prices.get('withheld')}",
    )
    executor_withheld = message.get("withheld", {})
    check(
        "executor_saw_withhold",
        executor_withheld.get(BAD_INTENT_ID) == "contract_invalid:bad_intent_id"
        and report_status.get(BAD_INTENT_ID) == "not_submitted",
        f"executor withheld={executor_withheld} "
        f"report[{BAD_INTENT_ID}]={report_status.get(BAD_INTENT_ID)}",
    )
    check(
        "malformed_never_sent",
        BAD_INTENT_ID not in placed_texts
        and BAD_INTENT_ID not in claims
        and all(o.intent_id != BAD_INTENT_ID for o in broker_results)
        and all(r.intent_id != BAD_INTENT_ID for r in view.broker_orders),
        f"placed_texts={placed_texts} claims={sorted(claims)}",
    )
    allowed = [e for e in confirmations if e["result"] == "allow"]
    check(
        "healthy_orders_placed",
        len(allowed) == 2
        and sorted(placed_texts) == sorted([aapl_id, msft_id])
        and len(h.runner.confirm_gate.instructions) == 2,
        f"allowed={len(allowed)} instructions={len(h.runner.confirm_gate.instructions)}",
    )
    s8_orders = {o.intent_id: o for o in broker_results}
    check(
        "s8_partial_observed",
        s8_orders.get(aapl_id) is not None
        and s8_orders[aapl_id].filled_quantity == AAPL_FILL_PARTIAL
        and s8_orders[aapl_id].status is BrokerOrderStatus.ACCEPTED
        and s8_orders[aapl_id].raw_metadata["order_state"] == "working",
        f"aapl_at_s8={_describe_broker(s8_orders[aapl_id]) if aapl_id in s8_orders else 'missing'}",
    )
    check(
        "rejection_recorded",
        s8_orders.get(msft_id) is not None
        and s8_orders[msft_id].status is BrokerOrderStatus.REJECTED
        and s8_orders[msft_id].raw_metadata["order_state"] == "rejected"
        and s8_orders[msft_id].filled_quantity is None
        and any(
            r.intent_id == msft_id and r.status is BrokerOrderStatus.REJECTED
            for r in view.broker_orders
        ),
        f"msft_at_s8="
        f"{_describe_broker(s8_orders[msft_id]) if msft_id in s8_orders else 'missing'}",
    )
    check(
        "s8_reconciliation_clean",
        s8_clean and not s8_recon_json["unmatched_broker_orders"],
        f"positions_match={s8_recon_json['positions_match']} "
        f"orders_match={s8_recon_json['orders_match']} "
        f"unmatched={s8_recon_json['unmatched_broker_orders']}",
    )
    fill_qty = fills["B00001"].cumulative_quantity if "B00001" in fills else None
    check(
        "grown_fill_reconciles",
        recon_grown.clean and fill_qty == AAPL_FILL_FULL,
        f"recon_grown.clean={recon_grown.clean} fill={fill_qty}",
    )
    check(
        "two_fee_events",
        [f.amount for f in fees] == [FEE_PER_FILL, FEE_PER_FILL]
        and len({f.event_id for f in fees}) == 2
        and [c.cumulative_quantity for f in fees for c in f.covers]
        == [AAPL_FILL_PARTIAL, AAPL_FILL_FULL],
        f"fees={[(f.amount, [c.cumulative_quantity for c in f.covers]) for f in fees]}",
    )
    check(
        "exact_cash_match",
        abs(cash_diff) < 0.01,
        f"projected={projected:.6f} broker={broker_cash:.6f} diff={cash_diff:.6f}",
    )
    check(
        "replay_idempotent",
        recon_replay.clean and len(fees) == 2,
        f"recon_replay.clean={recon_replay.clean} fee_count={len(fees)}",
    )
    check(
        "no_cash_mismatch_no_suspend",
        not recon_grown.requires_suspend
        and not any(b.break_type is ReconBreakType.CASH_MISMATCH for b in recon_grown.breaks)
        and h.runtime.frozen.status is StrategyStatus.ACTIVE
        and not h.runner.kill_switch.active,
        f"strategy={h.runtime.frozen.status.value} kill={h.runner.kill_switch.active}",
    )
    check(
        "unexplained_cash_breaks",
        any(b.break_type is ReconBreakType.CASH_MISMATCH for b in recon_probe.breaks)
        and recon_probe.requires_suspend,
        f"probe_breaks={[b.break_type.value for b in recon_probe.breaks]} "
        f"requires_suspend={recon_probe.requires_suspend}",
    )
    broker_ids = {c.intent_id: c.broker_order_id for c in claims.values()}
    check(
        "broker_ids_registered",
        broker_ids.get(aapl_id) == "B00001" and broker_ids.get(msft_id) == "B00002",
        f"claim_broker_ids={broker_ids}",
    )

    print("\nVERIFY")
    for name, verdict, _ok, detail in checks:
        print(f"  {verdict} {name:<30} {detail}")
    ok = all(ok for _n, _v, ok, _d in checks)
    passed = sum(1 for _n, _v, okc, _d in checks if okc)
    print(f"  {'PASS' if ok else 'FAIL'} overall {passed}/{len(checks)} checks")

    final = {
        "ok": ok,
        "root": str(root),
        "run_id": summary.get("run_id"),
        "status": summary.get("status"),
        "reason": summary.get("reason"),
        "stages": stage_statuses,
        "seat_health": summary.get("seat_health"),
        "execution_contract_withheld": withheld,
        "execution_prices_withheld": prices.get("withheld"),
        "confirmations": [e["result"] for e in confirmations],
        "placed_intents": placed_texts,
        "broker_results_at_s8": [_describe_broker(o) for o in broker_results],
        "s8_reconciliation_clean": s8_clean,
        "recon_grown_clean": recon_grown.clean,
        "recon_replay_clean": recon_replay.clean,
        "probe_breaks": [b.break_type.value for b in recon_probe.breaks],
        "fees": [f.amount for f in fees],
        "fills": {k: (v.cumulative_quantity, v.cumulative_notional) for k, v in fills.items()},
        "broker_cash": broker_cash,
        "projected_cash": projected,
        "cash_diff": cash_diff,
        "strategy_status": h.runtime.frozen.status.value,
        "kill_switch": h.runner.kill_switch.active,
        "verified_artifacts": verified,
        "checks": [{"name": n, "result": v, "detail": d} for n, v, _o, d in checks],
        "checks_passed": sum(1 for _n, _v, okc, _d in checks if okc),
        "checks_total": len(checks),
    }
    print("\nSUMMARY")
    print(json.dumps(final, indent=2, sort_keys=True, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
