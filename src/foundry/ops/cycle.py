"""Durable S1-S8 orchestration; only deterministic checks authorize execution."""

from __future__ import annotations

import hashlib
import json
import math
import time as wall_time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from foundry.artifacts.contracts import AGENT_CONTRACTS, PmDecision, ResearcherReview, RiskReview
from foundry.artifacts.defaults import reduce_only_risk_review
from foundry.artifacts.envelope import RunStamp, StoredArtifact, ref_to
from foundry.artifacts.gate import apply_kill_request, merge_gate
from foundry.artifacts.ingest import AgentMeta, ingest_agent_output
from foundry.artifacts.pack import ContextPackIndex
from foundry.artifacts.records import (
    ApprovedList,
    BrokerResults,
    OrderPlan,
    SignalBook,
    record_from_json,
    record_to_json,
)
from foundry.artifacts.store import ArtifactIntegrityError, ArtifactStore
from foundry.artifacts.types import ARTIFACT_SPEC, ArtifactType, Outcome, Ruling
from foundry.artifacts.validate import ValidationContext
from foundry.cloud.execution_contract import (
    CANCEL_TOOL,
    PLACE_TOOL,
    PaperAccountContext,
    validate_contract_order,
)
from foundry.cloud.execution_store import ExecutionStore
from foundry.cloud.gate_confirm import OrderConfirmGate, SubmissionLimiter, UnlimitedLimiter
from foundry.cloud.runner import SeatRunner, SeatSlotConflict
from foundry.cloud.seats import SeatSpec
from foundry.core.config import Settings
from foundry.core.enums import OrderSide, RiskCheckCode, StrategyStatus
from foundry.core.ids import content_hash
from foundry.domain.order import OrderIntent
from foundry.domain.reconciliation import ReconBreak, ReconBreakType, Reconciliation
from foundry.domain.risk import RiskContext
from foundry.domain.strategy import StrategyStateMachine
from foundry.ops.interfaces import (
    BrokerReader,
    Clock,
    CycleConfig,
    OrderPlanner,
    PlanReporting,
    Reconciler,
    RuntimeControls,
    SignalBookBuilder,
    SnapshotBrokerReader,
)
from foundry.ops.market_facts import REGIME_SYMBOLS, book_facts, market_regime
from foundry.ops.policy import (
    SEAT_DEGRADED,
    ResearchPolicy,
    capped_reduction_ok,
    effective_pm,
    late_eligible,
    position_bounds,
    research_policy,
    within_bound,
)
from foundry.ops.pricing import ExecutionPrices, marketable_limits
from foundry.ops.progress import ProgressStore
from foundry.ops.schedule import ET, Job, execution_window, should_run
from foundry.ops.stop import (
    FailureClass,
    GateBuildError,
    StopReason,
    StopStage,
    failure_class,
)
from foundry.risk.engine import RiskEngine
from foundry.risk.kill_switch import KillSwitch
from foundry.risk.policy import RiskPolicy

_SEAT_TYPES = {
    "researcher": ArtifactType.RESEARCHER_REVIEW,
    "pm": ArtifactType.PM_DECISION,
    "risk_auditor": ArtifactType.RISK_REVIEW,
    "executor": ArtifactType.EXECUTION_REPORT,
}
_STAGE_TYPES = {
    stage.value: artifact_type
    for artifact_type, (stage, _) in ARTIFACT_SPEC.items()
    if stage.value != "S8"
}
_STAGE_TYPES["S8"] = ArtifactType.RECONCILIATION
#: Seat health that reached the harness without a usable artifact.
_HEALTH = frozenset({"valid", "retried", "defaulted", "timed-out", "stale"})


#: Confirmation callbacks are synchronous, so rate-limit pacing is deliberately bounded
#: to a sub-second budget. A slot that is still unavailable is denied and timeout-logged;
#: longer pacing must happen outside the broker event callback, never by sleeping here.
GATE_MINUTE_WAIT_S = 0.2


#: RiskEngine failures that concern one order at its execution price alone. An order that
#: fails only these is withheld for the session; any other failure stops the cycle.
_ORDER_PRICE_CHECKS = frozenset({RiskCheckCode.SINGLE_ORDER_NOTIONAL, RiskCheckCode.MIN_PRICE})

#: Hard per-order notional ceiling at the sent price, independent of the settings-driven
#: ``SINGLE_ORDER_NOTIONAL`` limit. Above it the whole order is withheld for the session;
#: it is never shrunk, and the rest of the batch still submits.
MAX_ORDER_NOTIONAL = 10_000


#: What code has verified before a seat runs, so seats need not ask for it.
_CODE_CHECKS = (
    "Before this stage code verified: kill switch clear, strategy active or watch, frozen "
    "strategy hash, data quality and freshness, budget, the bound paper account, and a clean "
    "broker reconciliation. Code re-checks all of these and runs the RiskEngine before S6 "
    "and again at execution."
)


class CycleStop(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason


#: ``CycleStop`` reasons that are failures (not deliberate policy stops), mapped to the
#: failure class they report in the two-dimensional ``StopReason`` record. Deliberate
#: stops (kill_switch, suspended, budget, late_start, pm_pause, no_executor, ...) carry
#: no failure class; ``risk_block`` is reported by name in ``execution_risk_withheld``.
_CYCLE_STOP_CLASS: dict[str, FailureClass] = {
    "data_quality": FailureClass.DATA_QUALITY,
    "stale_data": FailureClass.DATA_QUALITY,
    "recon_break": FailureClass.RECON_DISCREPANCY,
    "contract_invalid": FailureClass.CONTRACT_VALIDATION,
    "other": FailureClass.INTERNAL,
}


def _plan_hash(plan: OrderPlan) -> str:
    return content_hash(record_to_json(plan, ArtifactType.ORDER_PLAN))


@dataclass(frozen=True, slots=True, kw_only=True)
class _LateRestriction:
    """The Auditor-failure fallback for one cycle: what S6 may approve, and why."""

    scale: float
    eligible: frozenset[str]
    review: RiskReview
    bounds: Mapping[str, int]
    current: Mapping[str, float]
    prices: Mapping[str, float]
    maximum: float


#: Only this many of the most recent prior execution reports feed the Risk Auditor's
#: broker history (context only).
BROKER_HISTORY_REPORTS = 10


def broker_rejections(
    store: ArtifactStore, *, symbols: set[str], exclude_run: str
) -> dict[str, list[dict[str, Any]]]:
    """Recent ``rejected_by_broker`` results per symbol, from our own execution reports.

    11-24: the broker rejected every REIT short (BXP, CPT, ESS, FRT) although
    ``sim_trade_max_buy_sell`` reported short capacity, and nothing showed the Auditor
    that history. Each entry is ``{"session", "side", "broker_message"}``.
    """

    rows = store.rows()
    reports = [
        r
        for r in rows
        if r["artifact_type"] == ArtifactType.EXECUTION_REPORT.value and r["run_id"] != exclude_run
    ][-BROKER_HISTORY_REPORTS:]
    plans = {
        r["run_id"]: r["artifact_id"]
        for r in rows
        if r["artifact_type"] == ArtifactType.ORDER_PLAN.value
    }
    out: dict[str, list[dict[str, Any]]] = {}
    for report in reports:
        try:
            results = store.get(report["artifact_id"]).payload.get("results") or []
            plan_id = plans.get(report["run_id"])
            intents = (store.get(plan_id).payload.get("intents") or []) if plan_id else []
        except Exception:
            continue
        by_id = {i.get("intent_id"): i for i in intents if isinstance(i, dict)}
        for result in results:
            if not isinstance(result, dict) or result.get("status") != "rejected_by_broker":
                continue
            intent = by_id.get(result.get("intent_id")) or {}
            symbol = intent.get("symbol")
            if symbol in symbols:
                out.setdefault(symbol, []).append(
                    {
                        "session": report.get("cycle_date"),
                        "side": intent.get("side"),
                        "broker_message": result.get("broker_message"),
                    }
                )
    return out


class CycleRunner:
    def __init__(
        self,
        *,
        store: ArtifactStore,
        builder: SignalBookBuilder,
        planner: OrderPlanner,
        broker: BrokerReader,
        reconciler: Reconciler,
        runtime: RuntimeControls,
        clock: Clock,
        kill_switch: KillSwitch,
        account: PaperAccountContext,
        limiter: SubmissionLimiter,
        seat_runner: SeatRunner,
        seats: Mapping[str, SeatSpec],
        pack: ContextPackIndex,
        data_cutoff: date,
        settings: Settings,
        config: CycleConfig,
        retry_grant: Any = None,
        sleep: Callable[[float], None] = wall_time.sleep,
    ) -> None:
        if isinstance(limiter, UnlimitedLimiter) and not config.dry_run:
            raise ValueError("UnlimitedLimiter requires --dry-run")
        if seat_runner.store.root.resolve() != store.root.resolve():
            raise ValueError("all seats must write to the cycle artifact store")
        for seat, artifact_type in _SEAT_TYPES.items():
            if seat not in seats or seats[seat].artifact_type != artifact_type:
                raise ValueError(f"missing or mismatched seat: {seat}")
        self.store = store
        self.progress = ProgressStore(store.root / "cycle.sqlite")
        self.builder, self.planner = builder, planner
        self.broker, self.reconciler = broker, reconciler
        self.runtime, self.clock = runtime, clock
        self.kill_switch, self.account = kill_switch, account
        self.limiter, self.seat_runner = limiter, seat_runner
        self.seats, self.pack = dict(seats), pack
        self.data_cutoff, self.settings = data_cutoff, settings
        self.config, self.sleep = config, sleep
        # A verified RetryGrant (or None). Presence means run() must open a new
        # attempt via authorize_retry, never mutate the sealed parent run.
        self.retry_grant = retry_grant
        self.stamp: RunStamp
        self.summary: dict[str, Any] = {}
        self.artifacts: dict[ArtifactType, StoredArtifact] = {}
        self.confirm_gate: OrderConfirmGate | None = None
        self._stage_name = "guard"

    def _now(self) -> datetime:
        now = self.clock.now_et()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware ET time")
        return now.astimezone(ET)

    def run(self) -> dict[str, Any]:
        with self.progress.exclusive():
            strategy = self.runtime.strategy()
            if self.retry_grant is not None:
                grant = self.retry_grant
                self.stamp = self.progress.authorize_retry(
                    session=grant.session,
                    attempt=self.progress.latest_attempt(grant.session) + 1,
                    parent_run_id=grant.parent_run_id,
                    account_id=grant.account_id,
                    token_hash=grant.token_hash,
                    expires_at=grant.expires_at,
                    nonce=grant.nonce,
                    payload=grant.payload,
                    signature=grant.signature,
                    now=self._now(),
                    strategy_id=strategy.strategy_id,
                    strategy_hash=strategy.strategy_hash,
                    data_cutoff=self.data_cutoff,
                )
            else:
                self.stamp = self.progress.get_or_create_run(
                    session=self._now().date(),
                    strategy_id=strategy.strategy_id,
                    strategy_hash=strategy.strategy_hash,
                    data_cutoff=self.data_cutoff,
                )
            binding = content_hash(
                {
                    "account": asdict(self.account),
                    "config": {k: v for k, v in asdict(self.config).items() if k != "no_executor"},
                    "settings": asdict(self.settings),
                    "seats": {k: asdict(v) for k, v in self.seats.items()},
                }
            )
            previous = self.progress.summary(self.stamp.run_id)
            self.summary = previous or {
                "run_id": self.stamp.run_id,
                "session": self.stamp.cycle_date.isoformat(),
                "binding": binding,
                "account": asdict(self.account),
                "seat_health": {},
                "seat_details": {},
                "status": "running",
                "reason": None,
            }
            if previous is None:
                self.progress.save_summary(self.stamp.run_id, self.summary)
            state = self.progress.state(self.stamp.run_id)
            try:
                self.artifacts = {
                    a.envelope.artifact_type: a for a in self.store.list_run(self.stamp.run_id)
                }
                # Recovery precedes all run-window and trading guards; it can only read.
                if "S7" in state:
                    self._account_check()
                    if "S8" in state and state["S8"].status == "done":
                        self._load(ArtifactType.RECONCILIATION)
                        if previous and previous["status"] != "running":
                            return self.summary
                    else:
                        self._stage("S8", self.s8)
                    if state["S7"].status != "done":
                        return self._finish("stopped", "s7_recovery")
                    return self._finish("completed")
                if previous and previous["status"] == "completed":
                    # Only a hold day completes without S7: nothing is left to run.
                    self._load(ArtifactType.RECONCILIATION)
                    return self.summary
                if previous and previous["binding"] != binding:
                    raise CycleStop("data_quality", "cycle configuration changed on resume")
                if (
                    previous
                    and previous["status"] == "stopped"
                    and previous["reason"] != "no_executor"
                ):
                    return self.summary
                self._stage_name = "guard"
                self.guard()
                for stage, method in (
                    ("S1", self.s1),
                    ("S2", self.s2),
                    ("S3", self.s3),
                    ("S4", self.s4),
                    ("S5", self.s5),
                    ("S6", self.s6),
                ):
                    self._stage(stage, method)
                    if stage == "S4" and not self._load(ArtifactType.ORDER_PLAN).intents:
                        if self._effective_pm().pause:
                            raise CycleStop("pm_pause")
                        # A hold day is a normal cycle: no order needs a seat, only S8.
                        self._stage("S8", self.s8)
                        return self._finish("completed", "no_orders")
                    if stage == "S6" and self.kill_switch.blocks_orders:
                        raise CycleStop("kill_switch")
                if self.config.no_executor:
                    return self._finish("stopped", "no_executor")
                approved = self._load(ArtifactType.APPROVED_LIST)
                if approved.orders:
                    self._stage("wait_open", self.wait_for_open)
                    self._stage("S7", self.s7)
                else:
                    self._stage("S7", lambda: None)
                self._stage("S8", self.s8)
                return self._finish("completed")
            except Exception as exc:
                stop = self._stop(exc)
                reason = exc.reason if isinstance(exc, CycleStop) else stop.code
                self.summary["detail"] = str(exc)
                if stop is not None:
                    self.summary["stop"] = stop.as_json()
                state = self.progress.state(self.stamp.run_id)
                if "S7" in state and self._stage_name != "S8":
                    try:
                        self._stage("S8", self.s8)
                    except Exception as recon_exc:
                        recon_stop = self._stop(recon_exc)
                        reason = (
                            recon_exc.reason
                            if isinstance(recon_exc, CycleStop)
                            else recon_stop.code
                        )
                        if recon_stop is not None:
                            self.summary["stop"] = recon_stop.as_json()
                        self.summary["reconciliation_error"] = str(recon_exc)
                return self._finish("stopped", reason)

    def _stop(self, exc: BaseException) -> StopReason | None:
        """The classified stage x failure record for an exception, or None for a
        deliberate policy stop (kill switch, suspend, budget, late start, pause)."""

        if isinstance(exc, CycleStop):
            failure = _CYCLE_STOP_CLASS.get(exc.reason)
            if failure is None:
                return None
            return StopReason(stage=StopStage.of(self._stage_name), failure=failure)
        return StopReason(stage=StopStage.of(self._stage_name), failure=failure_class(exc))

    def _finish(self, status: str, reason: str | None = None) -> dict[str, Any]:
        if reason is None and self.summary.get("confirmation_stop"):
            status, reason = "stopped", self.summary["confirmation_stop"]
        self.summary.update(status=status, reason=reason, updated_at=self._now().isoformat())
        self.summary["stages"] = {
            k: {"status": v.status, "artifact_id": v.artifact_id, "reason": v.reason}
            for k, v in self.progress.state(self.stamp.run_id).items()
        }
        self.summary["artifacts"] = {
            k.value: v.envelope.artifact_id for k, v in self.artifacts.items()
        }
        self.progress.save_summary(self.stamp.run_id, self.summary)
        return self.summary

    def _stage(self, stage: str, work: Callable[[], StoredArtifact | None]) -> None:
        self._stage_name = stage
        state = self.progress.state(self.stamp.run_id).get(stage)
        artifact_type = _STAGE_TYPES.get(stage)
        if state and state.status == "done":
            if state.artifact_id:
                artifact = self.store.get(state.artifact_id)
                if (
                    artifact_type != artifact.envelope.artifact_type
                    or artifact.envelope.run_id != self.stamp.run_id
                    or artifact.envelope.artifact_id
                    != self.artifacts[artifact_type].envelope.artifact_id
                ):
                    raise ArtifactIntegrityError(f"{stage} points to the wrong artifact")
                self._load(artifact_type)
                if stage == "S4":
                    self._verify_planner_report()
            elif artifact_type is not None and not (
                stage == "S7" and not self._load(ArtifactType.APPROVED_LIST).orders
            ):
                raise ArtifactIntegrityError(f"{stage} is done without its artifact")
            return
        if not state:
            if not self.progress.started(self.stamp.run_id, stage, now=self._now()):
                raise CycleStop("stage_incomplete", f"{stage} already claimed")
        elif stage in {"S2", "S3", "S5", "S7"}:
            seat = next(k for k, v in _SEAT_TYPES.items() if v == artifact_type)
            if stage == "S7" or artifact_type not in self.artifacts:
                raise CycleStop(
                    "stage_incomplete", f"unfinished {stage}; refusing to replay a seat"
                )
            self._health(seat)
        try:
            existing = self.artifacts.get(artifact_type)
            artifact = existing if existing is not None and stage != "S8" else work()
            if artifact:
                self.artifacts[artifact.envelope.artifact_type] = artifact
                self._load(artifact.envelope.artifact_type)
            if stage == "S4":
                self._verify_planner_report()
            self.progress.done(
                self.stamp.run_id,
                stage,
                artifact.envelope.artifact_id if artifact else None,
                now=self._now(),
            )
        except Exception as exc:
            # The durable stage reason is the CycleStop code or the classified
            # stage x failure string; stage names are already this stop's stage.
            stop = self._stop(exc)
            reason = (
                exc.reason
                if isinstance(exc, CycleStop)
                else (stop.code if stop is not None else "internal_error")
            )
            self.progress.failed(self.stamp.run_id, stage, reason, now=self._now())
            raise

    def _load(self, artifact_type: ArtifactType) -> Any:
        artifact = self.store.get(self.artifacts[artifact_type].envelope.artifact_id)
        env = artifact.envelope
        if (env.run_id, env.strategy_id, env.strategy_hash, env.cycle_date, env.data_cutoff) != (
            self.stamp.run_id,
            self.stamp.strategy_id,
            self.stamp.strategy_hash,
            self.stamp.cycle_date,
            self.stamp.data_cutoff,
        ):
            raise ArtifactIntegrityError("artifact does not belong to this frozen run")
        if artifact_type.value in AGENT_CONTRACTS:
            return AGENT_CONTRACTS[artifact_type.value].model_validate(artifact.payload)
        return record_from_json(artifact.payload, artifact_type)

    def _inputs(self, *types: ArtifactType) -> tuple:
        for artifact_type in types:
            self._load(artifact_type)
        return tuple(ref_to(self.artifacts[t]) for t in types)

    def _record(self, artifact_type: ArtifactType, record: Any, *inputs: ArtifactType):
        return self.store.put_record(
            artifact_type,
            record,
            run=self.stamp,
            inputs=self._inputs(*inputs),
        )

    def _suspend(self, reason: str) -> None:
        strategy = self.runtime.strategy()
        if strategy.status in {StrategyStatus.ACTIVE, StrategyStatus.WATCH}:
            updated, transition = StrategyStateMachine.transition(
                strategy,
                StrategyStatus.SUSPENDED,
                actor="monitor",
                reason=reason,
                occurred_at=self._now(),
            )
            self.runtime.save_strategy(updated, transition)

    def _account_check(self) -> None:
        if self.summary.get("account") != asdict(self.account):
            raise CycleStop("recon_break", "paper account changed from the durable cycle pin")
        if self.broker.account() != self.account:
            raise CycleStop(
                "recon_break", "broker account/market does not match pinned paper account"
            )

    def _check_reconciliation(self, recon: Reconciliation) -> None:
        if recon.requires_kill_switch:
            self.kill_switch.activate(actor="reconciler", reason="unmatched broker order")
        if not recon.clean or recon.requires_kill_switch:
            self._suspend("recon_break")
            raise CycleStop("recon_break")

    def _broker_view(self, *, orders: bool = True, fresh: bool = False) -> BrokerReader:
        """One coherent broker observation when the reader can pin one, else the reader."""

        if isinstance(self.broker, SnapshotBrokerReader):
            return self.broker.snapshot(self.stamp.cycle_date, orders=orders, fresh=fresh)
        return self.broker

    def _safety(
        self, *, quotes: bool = False, allow_kill: bool = False, reconcile: bool = True
    ) -> None:
        if self.kill_switch.blocks_orders and not allow_kill:
            raise CycleStop("kill_switch")
        strategy = self.runtime.strategy()
        if strategy.status not in {StrategyStatus.ACTIVE, StrategyStatus.WATCH}:
            raise CycleStop("suspended")
        if not strategy.hash_is_valid() or strategy.strategy_hash != self.stamp.strategy_hash:
            raise CycleStop("data_quality", "frozen strategy hash mismatch")
        policy = RiskPolicy.from_strategy(strategy)
        expected = RiskPolicy.from_settings(self.settings, policy_id=strategy.risk_policy_id)
        if policy.config_hash != expected.config_hash:
            raise CycleStop("data_quality", "risk settings differ from frozen policy")
        checks = self.runtime.checks()
        if not checks.data_quality_ok:
            raise CycleStop("data_quality")
        now = self._now()
        ages = [(checks.data_as_of, self.settings.risk.data_staleness_minutes)]
        if quotes:
            ages.append((checks.quotes_as_of, policy.quote_max_age_minutes))
        if any(not 0 <= (now - stamp).total_seconds() <= limit * 60 for stamp, limit in ages):
            self._suspend("stale_data")
            raise CycleStop("stale_data")
        if not checks.budget_ok:
            raise CycleStop("budget")
        self._account_check()
        if reconcile:
            self._check_reconciliation(
                self.reconciler.reconcile(run=self.stamp, broker=self._broker_view())
            )

    def guard(self) -> None:
        state = self.progress.state(self.stamp.run_id)
        self.progress.started(self.stamp.run_id, "guard", now=self._now())
        try:
            if (
                self.retry_grant is None
                and not (state.get("S6") and state["S6"].status == "done")
                and not should_run(Job.CYCLE, self._now()).run
            ):
                raise CycleStop("late_start")
            self._safety()
            self.progress.done(self.stamp.run_id, "guard", None, now=self._now())
        except Exception as exc:
            if not state.get("guard") or state["guard"].status != "done":
                self.progress.failed(
                    self.stamp.run_id,
                    "guard",
                    exc.reason if isinstance(exc, CycleStop) else "stage_error",
                    now=self._now(),
                )
            raise

    def s1(self) -> StoredArtifact:
        self._account_check()
        broker = self._broker_view(orders=False)
        book = self.builder.build(
            run=self.stamp,
            positions=broker.positions(),
            cash=broker.cash(),
        )
        return self._record(ArtifactType.SIGNAL_BOOK, book)

    def _seat(
        self,
        seat: str,
        ctx: ValidationContext,
        inputs: tuple,
        *,
        artifact_payloads: Mapping[str, Any] | None = None,
        **extra: Any,
    ):
        message = {
            "run_id": self.stamp.run_id,
            "seat_health": self.summary["seat_health"],
            **extra,
        }
        if seat != "executor":
            message["artifacts"] = {
                ref.artifact_type.value: self.store.get(ref.artifact_id).payload for ref in inputs
            }
            # The seat sees the effective input; the stored artifact stays as the seat wrote it.
            message["artifacts"].update(artifact_payloads or {})
        outcome = self.seat_runner.run(
            self.seats[seat],
            message=json.dumps(message, sort_keys=True),
            ctx=ctx,
            run=self.stamp,
            inputs=inputs,
            pack=self.pack if seat == "researcher" else None,
            confirm=self._confirm if seat == "executor" else None,
        )
        health = (
            "timed-out"
            if outcome.timed_out
            else {
                Outcome.VALID: "valid",
                Outcome.VALID_AFTER_RETRY: "retried",
                Outcome.DEFAULTED: "defaulted",
            }[outcome.result.outcome]
        )
        self.summary["seat_health"][seat] = health
        self.summary["seat_details"][seat] = {
            "session_id": outcome.session_id,
            "credits": outcome.credits,
            "timed_out": outcome.timed_out,
            "outcome": outcome.result.outcome.value,
            "notes": list(outcome.notes),
        }
        self.progress.save_summary(self.stamp.run_id, self.summary)
        artifact = outcome.result.artifact
        self.artifacts[artifact.envelope.artifact_type] = artifact
        if seat == "executor":
            self._check_execution_transcript(artifact)
        return artifact

    def _check_execution_transcript(self, artifact: StoredArtifact) -> None:
        call = artifact.envelope.agent_call
        assert call is not None and call.transcript_ref is not None
        raw = (self.store.root / call.transcript_ref).read_bytes()
        if hashlib.sha256(raw).hexdigest() != call.transcript_sha256:
            raise ArtifactIntegrityError("Executor transcript hash mismatch")
        for line in raw.splitlines():
            event = json.loads(line)
            if (
                event.get("type") == "agent.mcp_tool_use"
                and event.get("name") in {PLACE_TOOL, CANCEL_TOOL}
                and event.get("evaluated_permission") not in {"ask", "deny"}
            ):
                # Post-hoc detection cannot replace verified cloud permissions before deployment.
                self.kill_switch.activate(actor="executor", reason="order permission drift")
                self._suspend("order permission drift")
                raise CycleStop("kill_switch", "order call bypassed ask permission")

    def s2(self) -> StoredArtifact:
        self._safety()
        book: SignalBook = self._load(ArtifactType.SIGNAL_BOOK)
        if self._research_freshness()["stale"]:
            artifact = self._stale_research(book)
        else:
            artifact = self._seat(
                "researcher",
                ValidationContext(scope=book.scope, pack=self.pack),
                self._inputs(ArtifactType.SIGNAL_BOOK),
                veto_cap=self.config.veto_cap,
                market_facts=self._book_facts(book.scope),
            )
        self._research()  # persist the policy while the review is the one just stored
        return artifact

    def _stale_research(self, book: SignalBook) -> StoredArtifact:
        """A pack older than the data limit is not sent to the Researcher at all.

        The stored review is the seat's safe default (keep every name), recorded with
        health ``stale``. The default is subtractive, so it can only reduce exposure.
        """

        spec = self.seats["researcher"]
        self.summary["seat_health"]["researcher"] = "stale"
        self.summary["seat_details"]["researcher"] = {
            "session_id": None,
            "credits": None,
            "timed_out": False,
            "outcome": "not_invoked",
            "notes": ["context pack older than the data limit; researcher not invoked"],
        }
        self.progress.save_summary(self.stamp.run_id, self.summary)
        result = ingest_agent_output(
            self.store,
            ArtifactType.RESEARCHER_REVIEW,
            None,
            ctx=ValidationContext(scope=book.scope, pack=self.pack),
            run=self.stamp,
            meta=AgentMeta(
                agent_id=spec.agent_id,
                prompt_version=spec.prompt_version,
                model=spec.model,
                session_id="not-invoked:stale-research-pack",
                context_pack_sha256=self.pack.pack_sha256,
            ),
            inputs=self._inputs(ArtifactType.SIGNAL_BOOK),
        )
        self.artifacts[ArtifactType.RESEARCHER_REVIEW] = result.artifact
        return result.artifact

    def _health(self, seat: str) -> str:
        health = self.summary["seat_health"].get(seat)
        if health not in _HEALTH:
            raise CycleStop("stage_incomplete", f"missing durable health for {seat}")
        return health

    def _record_policy(self, **parts: Any) -> None:
        self.summary.setdefault("policy", {}).update(parts)
        self.progress.save_summary(self.stamp.run_id, self.summary)

    def _research_freshness(self) -> dict[str, Any]:
        """Pack age at the S2 start, judged once and persisted; resume reuses the verdict."""

        stored = self.summary.get("research_freshness")
        if stored is not None:
            if (
                stored.get("pack_sha256") != self.pack.pack_sha256
                or stored.get("built_at") != self.pack.built_at.isoformat()
            ):
                raise CycleStop("data_quality", "context pack changed on resume")
            return stored
        stage = self.progress.state(self.stamp.run_id).get("S2")
        if stage is None or stage.status != "started":
            raise CycleStop("data_quality", "missing original S2 freshness evaluation")
        now = stage.updated_at
        age = (now - self.pack.built_at).total_seconds() / 60.0
        if age < 0:
            raise CycleStop("data_quality", "context pack is timestamped after the research start")
        limit = self.settings.risk.data_staleness_minutes
        verdict = {
            "pack_sha256": self.pack.pack_sha256,
            "built_at": self.pack.built_at.isoformat(),
            "evaluated_at": now.isoformat(),
            "age_minutes": age,
            "limit_minutes": limit,
            "stale": age > limit,
        }
        self.summary["research_freshness"] = verdict
        self.progress.save_summary(self.stamp.run_id, self.summary)
        return verdict

    def _research(self) -> ResearchPolicy:
        """The Researcher-side policy, derived from durable inputs and recorded once."""

        self._research_freshness()
        review: ResearcherReview = self._load(ArtifactType.RESEARCHER_REVIEW)
        book: SignalBook = self._load(ArtifactType.SIGNAL_BOOK)
        policy = research_policy(
            health=self._health("researcher"),
            review=review,
            raw_artifact_id=self.artifacts[ArtifactType.RESEARCHER_REVIEW].envelope.artifact_id,
            pack_sha256=self.pack.pack_sha256,
            scope=book.scope,
            veto_cap=self.config.veto_cap,
            config=self.config,
        )
        recorded = self.summary.get("policy", {}).get("research")
        if recorded is None:
            self._record_policy(research=policy.to_json())
        elif recorded != policy.to_json():
            raise CycleStop("data_quality", "researcher policy changed on resume")
        return policy

    def _reference_prices(self, book: SignalBook, positions: Any) -> dict[str, float]:
        marks = {p.symbol: p.market_price for p in positions if p.quantity != 0}
        return {**marks, **{t.symbol: t.reference_price for t in book.targets}}

    def s3(self) -> StoredArtifact:
        research = self._research()
        derived = research.derived_review
        return self._seat(
            "pm",
            ValidationContext(researcher_vetoes=research.vetoes),
            self._inputs(ArtifactType.SIGNAL_BOOK, ArtifactType.RESEARCHER_REVIEW),
            artifact_payloads=(
                {ArtifactType.RESEARCHER_REVIEW.value: derived} if derived is not None else None
            ),
            coverage_missing=research.degraded,
            gross_scale_cap=research.gross_scale_ceiling,
            entries_frozen=research.entries_frozen,
            harness_reasons=list(research.reasons),
            veto_cap=self.config.veto_cap,
            ledger=self._ledger(),
            market_regime=self._market_regime(),
        )

    def _effective_pm(self) -> PmDecision:
        research = self._research()
        pm_health = self._health("pm")
        stored = None if pm_health in SEAT_DEGRADED else self._load(ArtifactType.PM_DECISION)
        return effective_pm(pm_health=pm_health, pm=stored, research=research)

    def s4(self) -> StoredArtifact:
        self._safety()
        research = self._research()
        pm = self._effective_pm()
        book: SignalBook = self._load(ArtifactType.SIGNAL_BOOK)
        positions = self.broker.positions()
        plan = self.planner.plan(
            book=book,
            pm=pm,
            run=self.stamp,
            positions=positions,
            entries_frozen=research.entries_frozen,
        )
        current = {p.symbol: p.quantity for p in positions}
        prices = self._reference_prices(book, positions)
        maximum = self.settings.risk.max_single_order_notional
        vetoes = frozenset(r.symbol for r in pm.veto_rulings if r.ruling is Ruling.ACCEPT)
        bounds = position_bounds(
            ((t.symbol, t.target_qty) for t in book.targets), vetoes, pm.gross_scale
        )
        forced = (
            self.stamp.cycle_date.isoformat() in self.settings.execution.forced_reduce_only_sessions
        )
        if len({i.symbol for i in plan.intents}) != len(plan.intents):
            raise CycleStop("data_quality", "planner repeated a symbol")
        for intent in plan.intents:
            held = current.get(intent.symbol, 0.0)
            bound = bounds.get(intent.symbol, 0)
            if research.entries_frozen and held == 0:
                raise CycleStop("data_quality", "entries frozen: planner opened a flat symbol")
            if forced and not intent.is_reduce_only:
                raise CycleStop("data_quality", "configured reduce-only session: entry planned")
            if (
                not intent.delta_is_consistent
                or intent.delta_qty == 0
                or intent.side is not (OrderSide.BUY if intent.delta_qty > 0 else OrderSide.SELL)
                or not math.isfinite(intent.reference_price)
                or intent.reference_price <= 0
                or intent.reference_price != prices.get(intent.symbol)
            ):
                raise CycleStop("data_quality", "planner supplied inconsistent quantity/side/price")
            in_bound = within_bound(intent.target_qty, bound)
            capped = not in_bound and capped_reduction_ok(
                intent,
                current=held,
                bound=bound,
                price=prices.get(intent.symbol),
                maximum=maximum,
            )
            if (
                not (in_bound or capped)
                or intent.notional > maximum
                or intent.current_qty != held
                or (not book.rebalance_due and not intent.is_reduce_only)
            ):
                raise CycleStop("data_quality", "planner exceeded the book/scale/position boundary")
        if (
            not math.isfinite(plan.applied.gross_scale)
            or plan.applied.gross_scale > pm.gross_scale
            or plan.applied.gross_scale > research.gross_scale_ceiling
            or plan.applied.pause != pm.pause
            or (pm.pause and plan.intents)
        ):
            raise CycleStop("data_quality", "planner did not apply the deterministic PM policy")
        if any(
            i.strategy_id != self.stamp.strategy_id
            or i.planned_execution_date != self.stamp.cycle_date
            for i in plan.intents
        ):
            raise CycleStop("data_quality", "intent belongs to a different strategy/session")
        self.summary["effective_pm"] = pm.model_dump(mode="json")
        # The S4 snapshot is what S6 later reads back: a resumed S6 must not re-price the plan.
        self._record_policy(
            s4={
                "plan_hash": _plan_hash(plan),
                "applied_scale": plan.applied.gross_scale,
                "pm_scale": pm.gross_scale,
                "scale_ceiling": research.gross_scale_ceiling,
                "order_scope": "entries_frozen" if research.entries_frozen else "normal",
                "positions": {sym: qty for sym, qty in sorted(current.items()) if qty != 0},
                "reference_prices": dict(sorted(prices.items())),
                "maximum_notional": maximum,
                # Decided once from the positions at planning time: fills during S7 must
                # not move the run out of the deployment phase half-way through a build.
                "deployment_phase": bool(plan.intents)
                and self.runtime.risk_context(plan).deployment_phase,
            },
            effective_pm=pm.model_dump(mode="json"),
        )
        if isinstance(self.planner, PlanReporting):
            # Persist the report before the plan artifact, so a published plan is always explained.
            report = self.planner.last_report()
            if (
                not isinstance(report, dict)
                or report.get("run_id") != self.stamp.run_id
                or report.get("plan_hash") != _plan_hash(plan)
                or report.get("entries_frozen") is not research.entries_frozen
            ):
                raise CycleStop("data_quality", "planner report does not match the plan")
            self.summary["planner_report"] = report
            self.progress.save_summary(self.stamp.run_id, self.summary)
        return self._record(
            ArtifactType.ORDER_PLAN,
            plan,
            ArtifactType.SIGNAL_BOOK,
            ArtifactType.RESEARCHER_REVIEW,
            ArtifactType.PM_DECISION,
        )

    def _verify_planner_report(self) -> None:
        """A resumed S4 must still be explained by the durable report for its plan."""

        if not isinstance(self.planner, PlanReporting):
            return
        plan: OrderPlan = self._load(ArtifactType.ORDER_PLAN)
        report = self.summary.get("planner_report")
        if (
            not isinstance(report, dict)
            or report.get("run_id") != self.stamp.run_id
            or report.get("plan_hash") != _plan_hash(plan)
        ):
            raise CycleStop("data_quality", "durable planner report is missing or mismatched")

    def s5(self) -> StoredArtifact:
        plan: OrderPlan = self._load(ArtifactType.ORDER_PLAN)
        return self._seat(
            "risk_auditor",
            ValidationContext(planned_qty={i.intent_id: i.quantity for i in plan.intents}),
            self._inputs(ArtifactType.ORDER_PLAN),
            ledger=self._ledger(plan),
            market_facts=self._book_facts(
                tuple(sorted({i.symbol for i in plan.intents})),
                reference_prices={i.symbol: i.reference_price for i in plan.intents},
            ),
            broker_history=broker_rejections(
                self.store, symbols={i.symbol for i in plan.intents}, exclude_run=self.stamp.run_id
            ),
        )

    # ------------------------------------------------------- seat market context

    def _market_rows(
        self, symbols: tuple[str, ...], extra: tuple[str, ...] = ()
    ) -> list[dict[str, Any]] | str:
        """Snapshot rows for seat context, or the reason they are unavailable.

        Context only: a failed snapshot never stops the cycle; the seat is told the
        facts are unavailable and every deterministic gate still applies.
        """

        fetch = getattr(self.runtime, "market_snapshot", None)
        if fetch is None:
            return "market snapshot not supported by this runtime"
        try:
            return list(fetch(tuple(symbols), extra_codes=tuple(extra)))
        except Exception as exc:
            return f"market snapshot failed: {type(exc).__name__}: {exc}"[:200]

    def _book_facts(
        self, scope: tuple[str, ...], reference_prices: Mapping[str, float] | None = None
    ) -> dict[str, Any]:
        rows = self._market_rows(scope)
        if isinstance(rows, str):
            return {"unavailable": rows}
        return book_facts(rows, scope, reference_prices=reference_prices)

    def _market_regime(self) -> dict[str, Any]:
        book: SignalBook = self._load(ArtifactType.SIGNAL_BOOK)
        rows = self._market_rows(book.scope, REGIME_SYMBOLS)
        if isinstance(rows, str):
            return {"unavailable": rows}
        return market_regime(rows, book_facts(rows, book.scope))

    def _ledger(self, plan: OrderPlan | None = None) -> dict[str, Any]:
        """Account facts read by code for the PM (S3) and Risk Auditor (S5).

        Context only: the RiskEngine, confirmation gate and safety checks still enforce
        every limit. With a plan it adds the same projected RiskContext the S6 gate uses.
        """

        strategy = self.runtime.strategy()
        checks = self.runtime.checks()
        broker = self._broker_view(orders=False)
        ledger: dict[str, Any] = {
            "code_checks": _CODE_CHECKS,
            "strategy_status": strategy.status.value,
            "kill_switch_active": self.kill_switch.active,
            "data_as_of": checks.data_as_of.isoformat(),
            "data_age_minutes": round((self._now() - checks.data_as_of).total_seconds() / 60, 1),
            "cash": float(round(float(broker.cash()), 2)),
            "positions": {
                p.symbol: float(p.quantity)
                for p in sorted(broker.positions(), key=lambda p: p.symbol)
                if p.quantity != 0
            },
            "limits": {
                **asdict(RiskPolicy.from_strategy(strategy).limits),
                "min_order_notional": self.settings.execution.min_order_notional,
            },
        }
        if plan is None:
            return ledger
        c = self._risk_context(plan)
        symbols = sorted({i.symbol for i in plan.intents})
        ledger["projected"] = {
            "portfolio_value": round(c.portfolio_value, 2),
            "gross_exposure": round(c.projected_gross_exposure, 4),
            "net_exposure": round(c.projected_net_exposure, 4),
            "cycle_turnover": round(c.cycle_turnover, 4),
            "position_count": c.projected_position_count,
            "available_buying_power": round(c.available_buying_power, 2),
            "projected_buy_notional": round(c.projected_buy_notional, 2),
            "available_short_buying_power": round(c.available_short_buying_power, 2),
            "projected_short_notional": round(c.projected_short_notional, 2),
            "orders_submitted_today": c.orders_submitted_today,
            "reconciliation_ok": c.reconciliation_ok,
            "data_is_fresh": c.data_is_fresh,
            "paper_environment": c.is_paper_environment,
            "deployment_phase": c.deployment_phase,
            "reduce_only_mode": c.reduce_only_mode
            or self.stamp.cycle_date.isoformat()
            in self.settings.execution.forced_reduce_only_sessions,
        }
        ledger["eligibility"] = {
            s: {
                "in_universe": s in c.universe,
                "us_listed": s in c.us_listed_symbols,
                "market_cap": c.market_caps.get(s),
            }
            for s in symbols
        }
        return ledger

    def _late_restriction(self, plan: OrderPlan) -> _LateRestriction:
        """Auditor-failure fallback: eligible original reductions only, at the tighter bound.

        Computed from the S4 snapshot, not live marks, so a resumed S6 gets the same
        answer. The S4 plan is immutable here: each original intent is approved as
        planned or rejected; nothing is shrunk, enlarged or reissued.
        """

        s4 = self.summary.get("policy", {}).get("s4")
        if not isinstance(s4, dict) or s4.get("plan_hash") != _plan_hash(plan):
            raise CycleStop("data_quality", "S4 snapshot is missing or does not match the plan")
        live = {p.symbol: p.quantity for p in self.broker.positions() if p.quantity != 0}
        if live != s4["positions"]:
            raise CycleStop("data_quality", "broker positions changed since planning")
        current = {sym: float(qty) for sym, qty in s4["positions"].items()}
        prices = {sym: float(price) for sym, price in s4["reference_prices"].items()}
        maximum = float(s4["maximum_notional"])
        for intent in plan.intents:
            if intent.current_qty != current.get(intent.symbol, 0.0):
                raise CycleStop("data_quality", "planned position disagrees with the S4 snapshot")
        book: SignalBook = self._load(ArtifactType.SIGNAL_BOOK)
        pm = self._effective_pm()
        scale = min(float(s4["applied_scale"]), self.config.degraded_auditor_max_scale)
        vetoes = frozenset(r.symbol for r in pm.veto_rulings if r.ruling is Ruling.ACCEPT)
        bounds = position_bounds(((t.symbol, t.target_qty) for t in book.targets), vetoes, scale)
        eligible = frozenset(
            i.intent_id
            for i in plan.intents
            if late_eligible(
                i,
                current=current.get(i.symbol, 0.0),
                bound=bounds.get(i.symbol, 0),
                price=prices.get(i.symbol),
                maximum=maximum,
            )
        )
        non_reductions = frozenset(i.intent_id for i in plan.intents if not i.is_reduce_only)
        review = reduce_only_risk_review(
            tuple(i.intent_id for i in plan.intents),
            eligible,
            non_reductions=non_reductions,
        )
        late = {
            "auditor_health": self._health("risk_auditor"),
            "s4_applied_scale": float(s4["applied_scale"]),
            "late_scale_ceiling": self.config.degraded_auditor_max_scale,
            "effective_scale": scale,
            "eligible": sorted(eligible),
            "rejected": sorted(i.intent_id for i in plan.intents if i.intent_id not in eligible),
            "kill_requested": False,
            "kill_requested_by_artifact": self._load(ArtifactType.RISK_REVIEW).activate_kill_switch,
            "limitation": (
                "half-scale is an eligibility bound, not an execution guarantee: missing, "
                "capped, unfilled or otherwise gated orders can leave residual exposure"
            ),
        }
        recorded = self.summary.get("policy", {}).get("late")
        if recorded is not None and recorded != late:
            raise CycleStop("data_quality", "late Auditor policy changed on resume")
        self._record_policy(late=late)
        return _LateRestriction(
            scale=scale,
            eligible=eligible,
            review=review,
            bounds=bounds,
            current=current,
            prices=prices,
            maximum=maximum,
        )

    def _verify_late(self, restriction: _LateRestriction, plan: OrderPlan, approved) -> None:
        """Re-derive each approved quantity's final target and check it against the bound."""

        by_id = {i.intent_id: i for i in plan.intents}
        for order in approved.orders:
            intent = by_id.get(order.order.intent_id)
            if intent is None or order.order.quantity > intent.quantity:
                raise CycleStop("data_quality", "late restriction approved an enlarged order")
            sign = 1.0 if intent.delta_qty > 0 else -1.0
            final_delta = sign * order.order.quantity
            final = replace(
                intent,
                target_qty=intent.current_qty + final_delta,
                delta_qty=final_delta,
            )
            if not late_eligible(
                final,
                current=restriction.current.get(intent.symbol, 0.0),
                bound=restriction.bounds.get(intent.symbol, 0),
                price=restriction.prices.get(intent.symbol),
                maximum=restriction.maximum,
            ):
                raise CycleStop("data_quality", "approved order falls outside the late bound")

    def s6(self) -> StoredArtifact:
        plan: OrderPlan = self._load(ArtifactType.ORDER_PLAN)
        degraded = self._health("risk_auditor") in SEAT_DEGRADED
        if not degraded:
            risk: RiskReview = self._load(ArtifactType.RISK_REVIEW)
            self.summary["effective_risk_review"] = risk.model_dump(mode="json")
            self.progress.save_summary(self.stamp.run_id, self.summary)
            active = apply_kill_request(risk, self.kill_switch)
        self._safety(quotes=True, allow_kill=True)
        restriction = None
        if degraded:
            # A failure never activates the kill switch, and any kill text the seat wrote
            # before timing out is ignored: only the existing durable kill state applies.
            restriction = self._late_restriction(plan)
            risk = restriction.review
            self.summary["effective_risk_review"] = risk.model_dump(mode="json")
            self.progress.save_summary(self.stamp.run_id, self.summary)
            active = self.kill_switch.active
        context = self._risk_context(plan)
        context = replace(
            context,
            strategy_status=self.runtime.strategy().status,
            kill_switch_active=active or context.kill_switch_active,
            reduce_only_mode=context.reduce_only_mode
            or self.stamp.cycle_date.isoformat()
            in self.settings.execution.forced_reduce_only_sessions,
        )
        engine = RiskEngine(RiskPolicy.from_strategy(self.runtime.strategy()).limits)
        decisions = {
            intent.intent_id: engine.evaluate(
                intent,
                replace(context, orders_submitted_today=context.orders_submitted_today + n),
            )
            for n, intent in enumerate(plan.intents)
        }
        approved = merge_gate(
            plan,
            risk,
            decisions,
            kill_switch_active=active,
            min_notional=self.settings.execution.min_order_notional,
        )
        if restriction is not None:
            self._verify_late(restriction, plan, approved)
        return self._record(
            ArtifactType.APPROVED_LIST,
            approved,
            ArtifactType.ORDER_PLAN,
            ArtifactType.RISK_REVIEW,
        )

    def _exec_window(self) -> tuple[datetime, datetime]:
        """The sole S7 placement window: open+delay -> min(close, +deadline)."""
        return execution_window(
            self.stamp.cycle_date,
            open_delay_minutes=self.config.open_delay_minutes,
            execution_seconds=self.seats["executor"].deadline_s,
        )

    def _exec_open(self, now: datetime) -> bool:
        opening, deadline = self._exec_window()
        return now.date() == self.stamp.cycle_date and opening <= now < deadline

    def wait_for_open(self) -> None:
        opening, _ = self._exec_window()
        while self._now() < opening:
            self._safety()
            self.sleep(min(60.0, (opening - self._now()).total_seconds()))
        self._execution_check()

    def _risk_context(self, plan: OrderPlan) -> RiskContext:
        """The RiskContext for this run: the S4 deployment phase, claims left out."""

        phase = self.summary.get("policy", {}).get("s4", {}).get("deployment_phase")
        if type(phase) is not bool:
            raise CycleStop("data_quality", "S4 snapshot has no deployment phase")
        claimed = self.confirm_gate.submitted_intents if self.confirm_gate else frozenset()
        return self.runtime.risk_context(plan, claimed=claimed, deployment_phase=phase)

    @staticmethod
    def _as_sent(intent: OrderIntent, approved: ApprovedList, price: float) -> OrderIntent:
        """The intent at the approved quantity (never above the plan's), at ``price``."""

        orders = [o.order for o in approved.orders if o.order.intent_id == intent.intent_id]
        if (
            len(orders) != 1
            or orders[0].symbol != intent.symbol
            or orders[0].side is not intent.side
            or not 0 < orders[0].quantity <= intent.quantity
        ):
            raise CycleStop("data_quality", "approved order does not match its planned intent")
        delta = orders[0].quantity if intent.delta_qty > 0 else -orders[0].quantity
        return replace(
            intent,
            target_qty=intent.current_qty + delta,
            delta_qty=delta,
            reference_price=price,
        )

    def _execution_check(self, *, reconcile: bool = True) -> None:
        """Everything that must hold before a placement.

        ``reconcile=False`` is the per-confirmation path during S7: earlier orders are
        still filling, so the ledger reconciliation is left to the S7 pre-checks and S8.
        Every other check runs on each confirmation.
        """

        now = self._now()
        session = self.stamp.cycle_date
        opening, deadline = self._exec_window()
        # A restart cannot turn the scheduled execution into an afternoon catch-up.
        if now.date() != session or not opening <= now < deadline:
            raise CycleStop("late_start", "execution outside the scheduled Executor window")
        self._safety(quotes=True, reconcile=reconcile)
        plan = self._load(ArtifactType.ORDER_PLAN)
        context = self._risk_context(plan)
        engine = RiskEngine(RiskPolicy.from_strategy(self.runtime.strategy()).limits)
        approved = self._load(ArtifactType.APPROVED_LIST)
        claimed = self.confirm_gate.submitted_intents if self.confirm_gate else frozenset()
        broker = self._broker_view(orders=False)
        positions = {p.symbol: p.quantity for p in broker.positions()}
        priced = self._stored_prices()
        for intent in plan.intents:
            if intent.intent_id in approved.intent_ids and intent.intent_id not in claimed:
                if priced is not None and intent.intent_id not in priced.prices:
                    continue  # withheld this session: no instruction exists for it
                # This run's own fills move only the symbols of its claimed intents (S4
                # allows one intent per symbol), skipped above; any other change is foreign.
                if positions.get(intent.symbol, 0) != intent.current_qty:
                    self._suspend("recon_break")
                    raise CycleStop("recon_break", "broker position changed since planning")
                # Re-check every limit for the quantity and, once priced, the price
                # actually sent, not the planned quantity at the prior close.
                price = intent.reference_price
                if priced is not None:
                    price = float(priced.prices[intent.intent_id])
                decision = engine.evaluate(self._as_sent(intent, approved, price), context)
                if not decision.allowed:
                    raise CycleStop("risk_block", decision.blocked_reason or "risk context changed")

    def _stored_prices(self) -> ExecutionPrices | None:
        raw = self.summary.get("execution_prices")
        return ExecutionPrices.from_json(raw) if raw is not None else None

    def _contract_preflight(self, approved: ApprovedList) -> dict[str, str]:
        """Per-order contract validation run before any pricing call.

        Every rejection is recorded against its intent with the exact codes
        (``bad_symbol;bad_quantity``); the order is then withheld instead of
        failing the batch — one malformed order can never abort healthy orders
        or the Executor session.
        """

        rejects: dict[str, str] = {}
        for item in approved.orders:
            order = item.order
            rejections = validate_contract_order(
                order, account=self.account, price=order.reference_price
            )
            if rejections:
                rejects[order.intent_id] = ";".join(sorted({r.code.value for r in rejections}))
        return rejects

    def _price_orders(self) -> ExecutionPrices:
        """Price once per session and record it before any placement; reuse on restart."""

        stored = self._stored_prices()
        if stored is not None:
            return stored
        approved: ApprovedList = self._load(ArtifactType.APPROVED_LIST)
        contract_blocked = self._contract_preflight(approved)
        symbols = tuple(
            sorted(
                {
                    o.order.symbol
                    for o in approved.orders
                    if o.order.intent_id not in contract_blocked
                }
            )
        )
        policy = RiskPolicy.from_strategy(self.runtime.strategy())
        priced = marketable_limits(
            approved,
            self.runtime.quotes(symbols),
            now=self._now(),
            buffer_bps=self.config.limit_buffer_bps,
            collar=self.config.price_collar,
            max_quote_age=timedelta(minutes=policy.quote_max_age_minutes),
        )
        for intent_id, codes in contract_blocked.items():
            reason = f"contract_invalid:{codes}"
            if intent_id in priced.prices:
                priced = priced.withhold(intent_id, reason)
            else:
                # Orders without a quote or otherwise unpriced are withheld too;
                # the contract verdict replaces the generic reason.
                priced = replace(priced, withheld={**priced.withheld, intent_id: reason})
        priced, blocked = self._withhold_risk_blocked(priced, approved)
        self.summary["execution_prices"] = priced.as_json()
        self.summary["execution_risk_withheld"] = blocked
        self.summary["execution_contract_withheld"] = contract_blocked
        self.progress.save_summary(self.stamp.run_id, self.summary)
        return priced

    def _withhold_risk_blocked(
        self, priced: ExecutionPrices, approved: ApprovedList
    ) -> tuple[ExecutionPrices, dict[str, str]]:
        """Withhold each order the RiskEngine blocks only for its own execution price.

        Decided once, before the prices are recorded and the gate is built. A failure of
        any other check is about the book or the run, not one order, and stops the cycle.
        """

        plan: OrderPlan = self._load(ArtifactType.ORDER_PLAN)
        context = self._risk_context(plan)
        engine = RiskEngine(RiskPolicy.from_strategy(self.runtime.strategy()).limits)
        blocked: dict[str, str] = {}
        for intent in plan.intents:
            if intent.intent_id not in priced.prices:
                continue
            sent = self._as_sent(intent, approved, float(priced.prices[intent.intent_id]))
            cap_notional = sent.notional
            if sent.side is OrderSide.SELL:
                # A sell fills at its limit or better (higher). The sent limit is
                # bid * (1 - buffer), so bound the real order size at the
                # pre-buffer bid rather than the discounted limit.
                buffer = float(self.config.limit_buffer_bps) / 10_000
                if 0 < buffer < 1:
                    cap_notional = sent.notional / (1 - buffer)
            if cap_notional > MAX_ORDER_NOTIONAL:
                blocked[intent.intent_id] = f"order_notional_cap: {MAX_ORDER_NOTIONAL}"
                priced = priced.withhold(intent.intent_id, "order_notional_cap")
                continue
            decision = engine.evaluate(sent, context)
            if decision.allowed:
                continue
            reason = decision.blocked_reason or "risk context changed"
            if not {c.code for c in decision.checks if not c.passed} <= _ORDER_PRICE_CHECKS:
                raise CycleStop("risk_block", reason)
            blocked[intent.intent_id] = reason
            priced = priced.withhold(intent.intent_id, "risk_block")
        return priced, blocked

    def _build_gate(self) -> OrderConfirmGate:
        """Gate construction is its own failure class, never a reconciliation break."""

        try:
            return self._gate()
        except (CycleStop, GateBuildError):
            raise
        except Exception as exc:
            raise GateBuildError(f"confirm gate construction failed: {exc}") from exc

    def _gate(self) -> OrderConfirmGate:
        plan = self._load(ArtifactType.ORDER_PLAN)
        approved: ApprovedList = self._load(ArtifactType.APPROVED_LIST)
        stored = self._stored_prices()
        priced_ids = frozenset(stored.prices) if stored is not None else None
        return OrderConfirmGate(
            approved,
            account=self.account,
            run_id=self.stamp.run_id,
            state_path=(self.store.root / "execution.sqlite").resolve(),
            reduce_only_intents=frozenset(
                i.intent_id
                for i in plan.intents
                if i.is_reduce_only
                and i.intent_id in approved.intent_ids
                and (priced_ids is None or i.intent_id in priced_ids)
            ),
            kill_switch_active=lambda: self.kill_switch.blocks_orders,
            limiter=self.limiter,
            allow_unlimited_limiter=self.config.dry_run,
            now=self._now,
            limit_prices=priced.prices if (priced := self._stored_prices()) else None,
            minute_wait_s=GATE_MINUTE_WAIT_S,
            sleep=self.sleep,
            within_window=lambda: self._exec_open(self._now()),
        )

    def _confirm(self, event: dict) -> tuple[bool, str]:
        if self.config.dry_run:
            return False, "dry_run: orders are disabled"
        try:
            self._execution_check(reconcile=False)
        except CycleStop as exc:
            self.summary["confirmation_stop"] = exc.reason
            self.progress.save_summary(self.stamp.run_id, self.summary)
            return False, exc.reason
        assert self.confirm_gate is not None
        return self.confirm_gate.confirm(event)

    @staticmethod
    def _withheld_reason(reasons: set[str]) -> str:
        """The session-stop reason when every approved order is withheld."""

        categories = {reason.split(":", 1)[0] for reason in reasons}
        if categories == {"contract_invalid"}:
            return "contract_invalid"
        if categories <= {"risk_block", "order_notional_cap"}:
            return "risk_block"
        if categories <= {"no_quote", "stale_quote", "bad_quote", "price_collar"}:
            return "price_collar"
        # A mixed or unrecognised batch must not be labelled as any single class.
        return "other"

    def s7(self) -> StoredArtifact:
        self._execution_check()
        priced = self._price_orders()
        if not priced.prices:
            raise CycleStop(
                self._withheld_reason(set(priced.withheld.values())),
                "no approved order has a usable execution price",
            )
        self._execution_check()  # again, at the execution prices just recorded
        self.confirm_gate = self._build_gate()
        approved = self._load(ArtifactType.APPROVED_LIST)
        try:
            return self._seat(
                "executor",
                ValidationContext(approved_intent_ids=approved.intent_ids),
                self._inputs(ArtifactType.APPROVED_LIST),
                account=asdict(self.account),
                paper_orders=self.confirm_gate.broker_ready_arguments(),
                authorized_cancellations=[],
                withheld=dict(priced.withheld),
                dry_run=self.config.dry_run,
            )
        except SeatSlotConflict as exc:
            # The colliding session's output was never stored and its transcript is
            # archived. Record what it cost and produced, then stop with the typed
            # seat_output reason instead of a generic unclassified abort.
            self.summary["seat_details"]["executor"] = {
                "session_id": exc.session_id,
                "credits": exc.credits,
                "timed_out": exc.timed_out,
                "outcome": "not_stored",
                "submissions": exc.submissions,
                "notes": list(exc.notes),
            }
            self.progress.save_summary(self.stamp.run_id, self.summary)
            raise CycleStop("seat_output", str(exc)) from exc

    def _claimed_intents(self) -> frozenset[str]:
        """This run's durable submission claims, read without the order contract.

        Claims live in ``execution.sqlite``, not in the gate: reconciliation reads
        them directly so a gate rebuild can never hide a verdict or masquerade as
        a recon break (the 20 Nov 2026 incident).
        """

        path = (self.store.root / "execution.sqlite").resolve()
        if not path.exists():
            return frozenset()
        return frozenset(
            claim.intent_id
            for claim in ExecutionStore.read_claims(path, account=self.account)
            if claim.run_id == self.stamp.run_id
        )

    def _register_broker_orders(self, broker: BrokerResults) -> None:
        """Durably attach reconciled broker order IDs to this run's claimed intents.

        Runs only after reconciliation is durable and clean: attaching IDs needs
        this run's instruction contract, which is the only reason a gate exists
        here at all.
        """

        gate = self.confirm_gate or self._build_gate()
        for result in broker.results:
            if result.broker_order_id:
                gate.register_broker_order(result.intent_id, result.broker_order_id)

    def s8(self) -> StoredArtifact:
        self._account_check()
        inputs = (
            [ArtifactType.APPROVED_LIST] if ArtifactType.APPROVED_LIST in self.artifacts else []
        )
        if ArtifactType.EXECUTION_REPORT in self.artifacts:
            inputs.append(ArtifactType.EXECUTION_REPORT)
        view = self._broker_view(fresh=True)
        broker = BrokerResults(results=view.orders(self.stamp.cycle_date))
        if ArtifactType.BROKER_RESULTS not in self.artifacts:
            self.artifacts[ArtifactType.BROKER_RESULTS] = self._record(
                ArtifactType.BROKER_RESULTS, broker, *inputs
            )
        approved_ids = (
            self._load(ArtifactType.APPROVED_LIST).intent_ids
            if ArtifactType.APPROVED_LIST in self.artifacts
            else frozenset()
        )
        claimed = self._claimed_intents() if approved_ids else frozenset()
        recon = self.reconciler.reconcile(run=self.stamp, broker=view)
        unclaimed = {
            r.broker_order_id or r.intent_id
            for r in broker.results
            if r.intent_id not in approved_ids or r.intent_id not in claimed
        }
        if unclaimed:
            # Broker results the approved list never claimed are unmatched orders:
            # the artifact must say so, not claim a clean reconciliation.
            recon = replace(
                recon,
                orders_match=False,
                unmatched_broker_orders=tuple(
                    sorted(set(recon.unmatched_broker_orders) | unclaimed)
                ),
                breaks=tuple(recon.breaks)
                + tuple(
                    ReconBreak(
                        break_type=ReconBreakType.UNMATCHED_BROKER_ORDER,
                        detail=f"broker order {order_id} has no approved execution claim",
                    )
                    for order_id in sorted(unclaimed)
                ),
            )
        self.summary["recovery_observation"] = {
            "observed_at": self._now().isoformat(),
            "broker_results": record_to_json(broker, ArtifactType.BROKER_RESULTS),
            "reconciliation": record_to_json(recon, ArtifactType.RECONCILIATION),
        }
        self.progress.save_summary(self.stamp.run_id, self.summary)
        artifact = self.artifacts.get(ArtifactType.RECONCILIATION)
        if artifact is None:
            artifact = self._record(
                ArtifactType.RECONCILIATION,
                recon,
                *inputs,
                ArtifactType.BROKER_RESULTS,
            )
            self.artifacts[ArtifactType.RECONCILIATION] = artifact
        self._check_reconciliation(recon)
        self._check_reconciliation(self._load(ArtifactType.RECONCILIATION))
        # Broker order IDs are registered only after a durable, clean verdict:
        # the gate exists here solely to attach them to this run's claims.
        if any(result.broker_order_id for result in broker.results):
            self._register_broker_orders(broker)
        return artifact
