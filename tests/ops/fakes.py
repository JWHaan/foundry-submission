"""Offline adapters and scripted FakeQoder seats; no network or broker calls."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.pack import ContextPackIndex, EvidenceItem
from foundry.artifacts.records import (
    ApprovedList,
    ApprovedOrder,
    OrderPlan,
    PlanApplied,
    SignalBook,
    SignalTarget,
)
from foundry.artifacts.types import ArtifactType, Decision, Ruling, Verdict
from foundry.cloud.execution_contract import PaperAccountContext, build_instructions
from foundry.cloud.fake import Step, mcp_call, message, submit, thinking
from foundry.cloud.seats import SeatSpec
from foundry.core.enums import OrderSide
from foundry.core.ids import content_hash
from foundry.domain.order import (
    BrokerOrderResult,
    BrokerPosition,
    OrderIntent,
    PaperOrder,
    deterministic_intent_id,
)
from foundry.domain.reconciliation import Reconciliation
from foundry.domain.risk import RiskDecision
from foundry.ops.interfaces import CycleConfig
from foundry.ops.pricing import ExecutionPrices, Quote, marketable_limits
from foundry.risk.kill_switch import InMemoryKillSwitchStore, KillSwitch

CYCLE = date(2026, 11, 18)
CUTOFF = date(2026, 11, 17)
STRATEGY_ID = "fake-ls-v1"
STRATEGY_HASH = "b" * 64
ACC_ID = "paper-001"
BROKER_ORDER_PREFIX = "B"

ET = ZoneInfo("America/New_York")

#: agent_id used for every scripted seat; ``seat_specs`` pins the same value.
RESEARCHER = "researcher"
PM = "pm"
RISK_AUDITOR = "risk_auditor"
EXECUTOR = "executor"
SEATS = (RESEARCHER, PM, RISK_AUDITOR, EXECUTOR)

VARIANTS = ("valid", "retried", "defaulted", "timed_out", "over_veto_cap")

Variant = str


# ------------------------------------------------------------------ fixtures


def run_stamp() -> RunStamp:
    return RunStamp(
        run_id="run-fake-1",
        cycle_date=CYCLE,
        strategy_id=STRATEGY_ID,
        strategy_hash=STRATEGY_HASH,
        data_cutoff=CUTOFF,
    )


def signal_book() -> SignalBook:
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
        ),
        scope=("AAPL", "MSFT"),
        rebalance_due=True,
    )


def broker_positions() -> tuple[BrokerPosition, ...]:
    """A flat starting book; both targets open from zero."""

    return ()


def paper_account() -> PaperAccountContext:
    return PaperAccountContext(acc_id=ACC_ID, market=100, verified_paper=True)


def fake_pack(symbols: tuple[str, ...] = ("AAPL", "MSFT")) -> ContextPackIndex:
    """One pack evidence item per symbol: ``ev-<sym>-news``."""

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
    body = [e.model_dump(mode="json") for e in evidence]
    return ContextPackIndex(
        pack_sha256=content_hash(body),
        # Built before the 07:30 ET cycle start (12:30 UTC) and well inside the data limit.
        built_at=datetime(2026, 11, 18, 12, 0, tzinfo=UTC),
        evidence=evidence,
    )


def kill_switch() -> KillSwitch:
    return KillSwitch(InMemoryKillSwitchStore())


# ------------------------------------------------------------------- fakes


class FakeClock:
    """Sleeping advances both ET wall time and the monotonic counter without blocking."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 11, 18, 7, 30, tzinfo=ET)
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


@dataclass(frozen=True, slots=True)
class BuilderCall:
    run: RunStamp
    positions: tuple[BrokerPosition, ...]
    cash: float


class FakeSignalBookBuilder:
    """Configurable S1; records every call."""

    def __init__(self, book: SignalBook | None = None) -> None:
        self.book = book if book is not None else signal_book()
        self.calls: list[BuilderCall] = []

    def build(
        self, *, run: RunStamp, positions: tuple[BrokerPosition, ...], cash: float
    ) -> SignalBook:
        self.calls.append(BuilderCall(run=run, positions=tuple(positions), cash=cash))
        return self.book


class FakeOrderPlanner:
    """Integer-scaled fixture targets with deterministic intent IDs.

    Honours ``entries_frozen`` by opening no flat symbol, as the real planner does.
    ``ignore_freeze=True`` simulates a planner that disregards the freeze, so the
    harness's independent S4 audit can be shown to catch it.
    """

    def __init__(self, *, ignore_freeze: bool = False) -> None:
        self.pm_decisions: list[Any] = []
        self.entries_frozen_calls: list[bool] = []
        self.ignore_freeze = ignore_freeze

    def plan(
        self,
        *,
        book: SignalBook,
        pm: Any,
        run: RunStamp,
        positions: tuple[BrokerPosition, ...] = (),
        entries_frozen: bool = False,
    ) -> OrderPlan:
        self.pm_decisions.append(pm)
        self.entries_frozen_calls.append(entries_frozen)
        accepted = tuple(r.symbol for r in pm.veto_rulings if r.ruling is Ruling.ACCEPT)
        applied = PlanApplied(
            gross_scale=float(pm.gross_scale),
            pause=bool(pm.pause),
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
            target = float(int(t.target_qty * pm.gross_scale))
            delta = target - t.current_qty
            if delta == 0:
                continue
            if entries_frozen and not self.ignore_freeze and t.current_qty == 0:
                continue
            intents.append(
                OrderIntent(
                    intent_id=deterministic_intent_id(
                        strategy_id=run.strategy_id,
                        strategy_hash=run.strategy_hash,
                        symbol=t.symbol,
                        planned_execution_date=run.cycle_date,
                        target_qty=target,
                        current_qty=float(t.current_qty),
                    ),
                    strategy_id=run.strategy_id,
                    symbol=t.symbol,
                    side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
                    target_qty=target,
                    current_qty=float(t.current_qty),
                    delta_qty=delta,
                    reference_price=t.reference_price,
                    decision_timestamp=stamp,
                    planned_execution_date=run.cycle_date,
                    reason="fake signal rebalance",
                )
            )
        return OrderPlan(intents=tuple(intents), applied=applied)


@dataclass
class BrokerFacts:
    positions: tuple[BrokerPosition, ...] = ()
    orders: tuple[BrokerOrderResult, ...] = ()
    cash: float = 10_000.0
    account: PaperAccountContext | None = None


class FakeBrokerReader:
    """Configurable S8 facts plus a call history, keyed by method name."""

    def __init__(self, facts: BrokerFacts | None = None) -> None:
        self.facts = facts or BrokerFacts(account=paper_account())
        self.calls: list[str] = []
        self.order_source: Callable[[date], tuple[BrokerOrderResult, ...]] | None = None

    def positions(self) -> tuple[BrokerPosition, ...]:
        self.calls.append("positions")
        return self.facts.positions

    def orders(self, session: date) -> tuple[BrokerOrderResult, ...]:
        self.calls.append(f"orders:{session.isoformat()}")
        observed = self.order_source(session) if self.order_source is not None else ()
        return self.facts.orders + observed

    def cash(self) -> float:
        self.calls.append("cash")
        return self.facts.cash

    def account(self) -> PaperAccountContext:
        self.calls.append("account")
        if self.facts.account is None:
            raise AssertionError("FakeBrokerReader has no paper account configured")
        return self.facts.account


class FakeReconciler:
    """Configurable S8b result; records the runs it reconciled."""

    def __init__(self, result: Reconciliation | None = None) -> None:
        self.result = result or Reconciliation(positions_match=True, orders_match=True)
        self.runs: list[RunStamp] = []

    def reconcile(self, *, run: RunStamp, broker: Any) -> Reconciliation:
        self.runs.append(run)
        return self.result


# ---------------------------------------------------------- seat specs


def seat_specs(
    variants: Mapping[str, Variant] | None = None, *, deadline_s: float = 30.0
) -> dict[str, SeatSpec]:
    """Timed-out variants use a zero deadline to exercise the real runner's timeout."""

    variants = dict(variants or {})
    specs: dict[str, SeatSpec] = {}
    for seat, artifact in (
        (RESEARCHER, ArtifactType.RESEARCHER_REVIEW),
        (PM, ArtifactType.PM_DECISION),
        (RISK_AUDITOR, ArtifactType.RISK_REVIEW),
        (EXECUTOR, ArtifactType.EXECUTION_REPORT),
    ):
        variant = variants.get(seat, "valid")
        specs[seat] = SeatSpec(
            seat=seat,
            artifact_type=artifact,
            agent_id=seat,
            agent_version=1,
            environment_id="env-fake",
            vault_ids=("moomoo-trade",) if seat == EXECUTOR else ("moomoo-read",),
            prompt_version="fake-v1",
            model="fake",
            deadline_s=0.0 if variant == "timed_out" else deadline_s,
        )
    return specs


# ------------------------------------------------------- scripted seats


def _evidence_for(symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "decision": Decision.VETO.value,
        "veto_codes": ["earnings_event"],
        "confidence": "high",
        "evidence_refs": [f"ev-{symbol.lower()}-news"],
        "note": f"Event risk on {symbol} before the next rebalance.",
        "rationale": (
            f"The overnight feed (ev-{symbol.lower()}-news) carries a dated, symbol-specific "
            f"event for {symbol}. The signal cannot see it, so the name sits out this cycle "
            "only and re-enters next rebalance if it still ranks."
        ),
    }


def researcher(
    scope: tuple[str, ...], *, vetoes: tuple[str, ...] = (), variant: Variant = "valid"
) -> tuple[str, list[Step]]:
    """Researcher script. ``over_veto_cap`` vetoes every symbol in scope."""

    if variant == "over_veto_cap":
        vetoes = tuple(scope)
    decisions: list[dict[str, Any]] = []
    for symbol in scope:
        if symbol in vetoes:
            decisions.append(_evidence_for(symbol))
        else:
            decisions.append({"symbol": symbol, "decision": Decision.KEEP.value})
    payload = {
        "decisions": decisions,
        "summary": f"Reviewed {len(scope)} names against overnight news; {len(vetoes)} vetoed.",
    }
    if variant == "retried":
        return RESEARCHER, [
            thinking() + submit("submit_researcher_review", {"decisions": "all good"}),
            thinking() + submit("submit_researcher_review", payload),
        ]
    if variant in ("defaulted", "timed_out"):
        return RESEARCHER, [thinking() + message("still reading the overnight feed")]
    return RESEARCHER, [
        thinking() + message("reviewed the pack") + submit("submit_researcher_review", payload)
    ]


def pm(vetoes: tuple[str, ...] = (), *, variant: Variant = "valid") -> tuple[str, list[Step]]:
    """PM script: accepts every given veto at full scale, no pause."""

    payload = {
        "veto_rulings": [
            {
                "symbol": s,
                "ruling": Ruling.ACCEPT.value,
                "rationale": "The veto cites a dated, symbol-specific event; accepting is cheap.",
            }
            for s in vetoes
        ],
        "gross_scale": 1.0,
        "pause": False,
        "rationale": "No drawdown, data or execution issue in the ledger; full scale.",
        "summary": "Ruled on every veto; book kept at full scale.",
    }
    if variant == "retried":
        return PM, [
            thinking() + submit("submit_pm_decision", {"gross_scale": 2.0}),
            thinking() + submit("submit_pm_decision", payload),
        ]
    if variant in ("defaulted", "timed_out"):
        return PM, [thinking() + message("waiting on the risk ledger")]
    return PM, [thinking() + submit("submit_pm_decision", payload)]


def auditor(plan: OrderPlan, *, variant: Variant = "valid") -> tuple[str, list[Step]]:
    """Auditor script: approves every planned intent."""

    payload = {
        "verdicts": [
            {"intent_id": i.intent_id, "verdict": Verdict.APPROVE.value} for i in plan.intents
        ],
        "summary": f"Reviewed {len(plan.intents)} planned orders against the risk pack.",
    }
    if variant == "retried":
        return RISK_AUDITOR, [
            thinking() + submit("submit_risk_review", {"verdicts": []}),
            thinking() + submit("submit_risk_review", payload),
        ]
    if variant in ("defaulted", "timed_out"):
        return RISK_AUDITOR, [thinking() + message("pulling the risk pack")]
    return RISK_AUDITOR, [thinking() + submit("submit_risk_review", payload)]


def fake_quote(symbol: str, price: float, as_of: datetime) -> Quote:
    """The quote FakeRuntime serves: one tick either side of the planning price."""

    return Quote(
        symbol=symbol, bid=round(price * 0.999, 2), ask=round(price * 1.001, 2), as_of=as_of
    )


def fake_limit_prices(approved: ApprovedList) -> ExecutionPrices:
    """The execution prices the cycle will compute from FakeRuntime's quotes."""

    as_of = datetime(2026, 11, 18, 9, 35, tzinfo=ET)
    quotes = {
        o.order.symbol: fake_quote(o.order.symbol, o.order.reference_price, as_of)
        for o in approved.orders
    }
    config = CycleConfig()
    return marketable_limits(
        approved,
        quotes,
        now=as_of,
        buffer_bps=config.limit_buffer_bps,
        collar=config.price_collar,
        max_quote_age=timedelta(minutes=5),
    )


def executor(
    approved: ApprovedList,
    account: PaperAccountContext,
    *,
    variant: Variant = "valid",
) -> tuple[str, list[Step]]:
    """Ask-gated scripted placement events exercise OrderConfirmGate without a broker."""

    if variant in ("defaulted", "timed_out"):
        return EXECUTOR, [thinking() + message("execution seat unavailable")]
    if not approved.orders:
        return EXECUTOR, [thinking() + message("nothing approved to place")]
    instructions = build_instructions(
        approved, account, limit_prices=fake_limit_prices(approved).prices
    ).instructions
    by_intent = {o.order.intent_id: o for o in approved.orders}
    steps: list[Step] = []
    for instruction in instructions:
        steps.append(
            thinking()
            + mcp_call("sim_trade_input_order", instruction.as_arguments(), None, permission="ask")
        )
    if variant == "retried":
        steps.insert(0, thinking() + submit("submit_execution_report", {"results": "placed all"}))
    report = {
        "results": [
            {
                "intent_id": intent_id,
                "status": "submitted",
                "broker_order_id": f"{BROKER_ORDER_PREFIX}{n:06d}",
            }
            for n, intent_id in enumerate(by_intent, start=1)
        ],
        "summary": f"Placed {len(by_intent)} approved orders through the confirmation gate.",
    }
    steps.append(thinking() + submit("submit_execution_report", report))
    return EXECUTOR, steps


# ------------------------------------------------------- script assembly


def approved_from_plan(plan: OrderPlan) -> ApprovedList:
    """All planned intents approved (auditor + engine both allow)."""

    orders = tuple(
        ApprovedOrder(
            order=PaperOrder.from_intent(i),
            planned_qty=abs(i.quantity),
            auditor_verdict=Verdict.APPROVE.value,
            engine=RiskDecision(
                intent_id=i.intent_id, allowed=True, checks=(), blocked_reason=None
            ),
        )
        for i in plan.intents
    )
    return ApprovedList(orders=orders)


def seat_agents(
    *,
    scope: tuple[str, ...] = ("AAPL", "MSFT"),
    vetoes: tuple[str, ...] = (),
    pm_vetoes: tuple[str, ...] | None = None,
    plan: OrderPlan | None = None,
    approved: ApprovedList | None = None,
    account: PaperAccountContext | None = None,
    variants: Mapping[str, Variant] | None = None,
) -> dict[str, list[Step]]:
    """Variants must match the corresponding seat_specs mapping.

    ``vetoes`` is what the Researcher reports; ``pm_vetoes`` is what the PM rules on
    (defaults to ``vetoes``). They differ when the harness withholds the vetoes.
    """

    variants = dict(variants or {})
    if plan is None:
        plan = FakeOrderPlanner().plan(
            book=signal_book(), pm=_pm_for_vetoes(vetoes), run=run_stamp()
        )
    if approved is None:
        approved = approved_from_plan(plan)
    agents: dict[str, list[Step]] = {}
    agents[RESEARCHER] = researcher(
        scope, vetoes=vetoes, variant=variants.get(RESEARCHER, "valid")
    )[1]
    agents[PM] = pm(vetoes if pm_vetoes is None else pm_vetoes, variant=variants.get(PM, "valid"))[
        1
    ]
    agents[RISK_AUDITOR] = auditor(plan, variant=variants.get(RISK_AUDITOR, "valid"))[1]
    agents[EXECUTOR] = executor(
        approved, account or paper_account(), variant=variants.get(EXECUTOR, "valid")
    )[1]
    return agents


def _pm_for_vetoes(vetoes: tuple[str, ...]) -> Any:
    from foundry.artifacts.contracts import PmDecision, VetoRuling

    return PmDecision(
        veto_rulings=tuple(VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in vetoes),
        gross_scale=1.0,
    )


__all__ = [
    "ACC_ID",
    "BROKER_ORDER_PREFIX",
    "CUTOFF",
    "CYCLE",
    "ET",
    "EXECUTOR",
    "PM",
    "RESEARCHER",
    "RISK_AUDITOR",
    "SEATS",
    "STRATEGY_HASH",
    "STRATEGY_ID",
    "VARIANTS",
    "BrokerFacts",
    "BuilderCall",
    "FakeBrokerReader",
    "FakeClock",
    "FakeOrderPlanner",
    "FakeReconciler",
    "FakeSignalBookBuilder",
    "approved_from_plan",
    "auditor",
    "broker_positions",
    "executor",
    "fake_pack",
    "kill_switch",
    "paper_account",
    "pm",
    "researcher",
    "run_stamp",
    "seat_agents",
    "seat_specs",
    "signal_book",
]
