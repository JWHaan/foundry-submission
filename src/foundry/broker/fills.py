"""Post-execution broker observations and gate-only cancellation requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import record_from_json
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType
from foundry.broker.reconcile import (
    BrokerView,
    apply_financing,
    infer_fee,
    reconcile_views,
    record_observation,
)
from foundry.cloud.execution_contract import CANCEL_TOOL, PaperAccountContext
from foundry.cloud.execution_store import ExecutionStore
from foundry.cloud.gate_confirm import OrderConfirmGate
from foundry.core.errors import PersistenceError
from foundry.domain.reconciliation import Reconciliation
from foundry.ledger import LedgerConflictError, LedgerStore, snapshot_digest
from foundry.ops.interfaces import BrokerReader
from foundry.ops.schedule import COMPETITION_SESSIONS, ET
from foundry.risk.kill_switch import KillSwitch


def bootstrap_ledger(
    ledger: LedgerStore,
    *,
    broker: BrokerReader,
    account: PaperAccountContext,
    execution_path: Path,
    run: RunStamp,
    now: datetime,
) -> str:
    if broker.account() != account or ledger.account != account:
        raise ValueError("baseline account does not match expected paper account")
    if ledger.has_baseline:
        view = ledger.view()
        return snapshot_digest(view.positions, view.cash)
    if ExecutionStore.exists(execution_path) and ExecutionStore.read_claims(
        execution_path, account=account
    ):
        raise PersistenceError("baseline must precede all execution claims")
    if broker.orders(run.cycle_date):
        raise PersistenceError("baseline requires an account with no session orders")
    positions, cash = broker.positions(), broker.cash()
    if ExecutionStore.exists(execution_path) and ExecutionStore.read_claims(
        execution_path, account=account
    ):
        raise PersistenceError("execution started during baseline observation")
    return ledger.record_snapshot(
        positions=positions, cash=cash, observed_at=now, run_id=run.run_id
    )


class LedgerSync:
    """Import verified plans and durable gate decisions, never Executor outcomes."""

    def __init__(
        self,
        ledger: LedgerStore,
        artifacts: ArtifactStore,
        *,
        execution_path: Path,
        account: PaperAccountContext,
    ) -> None:
        self.ledger = ledger
        self.artifacts = artifacts
        self.execution_path = execution_path
        self.account = account

    def __call__(self, run: RunStamp) -> None:
        view = self.ledger.view()
        if view.account != self.account:
            raise ValueError("ledger account does not match expected paper account")
        events = self.ledger.events()
        source_seen = any(event["kind"] == "execution_source" for event in events)
        if not ExecutionStore.exists(self.execution_path):
            if view.submissions or source_seen:
                raise PersistenceError(
                    "execution state disappeared; manual reconciliation required"
                )
            claims, confirmations = (), ()
        else:
            claims = ExecutionStore.read_claims(self.execution_path, account=self.account)
            confirmations = ExecutionStore.read_confirmations(
                self.execution_path, account=self.account
            )
            if not source_seen:
                self.ledger.record_event(
                    event_id="execution-source",
                    kind="execution_source",
                    intent_id=None,
                    payload={"path": str(self.execution_path.resolve())},
                    occurred_at=view.snapshot_at,
                )
        current_claims = {claim.intent_id: claim for claim in claims}
        for submission in view.submissions:
            claim = current_claims.get(submission.intent_id)
            if claim is None or (claim.run_id, claim.claimed_at) != (
                submission.run_id,
                submission.claimed_at,
            ):
                raise PersistenceError("execution claim disappeared or changed")
        runs = (
            {run.run_id}
            | {claim.run_id for claim in claims}
            | {item["run_id"] for item in confirmations}
        )
        for run_id in sorted(runs):
            records = {
                artifact.envelope.artifact_type: artifact
                for artifact in self.artifacts.list_run(run_id)
                if artifact.envelope.artifact_type
                in (ArtifactType.ORDER_PLAN, ArtifactType.APPROVED_LIST)
            }
            stamps = []
            for artifact in records.values():
                env = artifact.envelope
                stamp = RunStamp(**{key: getattr(env, key) for key in RunStamp.model_fields})
                if run_id == run.run_id and stamp != run:
                    raise PersistenceError("artifact run stamp differs from the active run")
                stamps.append(stamp)
            if len(stamps) == 2 and stamps[0] != stamps[1]:
                raise PersistenceError("plan and approval have different run stamps")
            plan = records.get(ArtifactType.ORDER_PLAN)
            approval = records.get(ArtifactType.APPROVED_LIST)
            if plan is not None:
                for intent in record_from_json(plan.payload, ArtifactType.ORDER_PLAN).intents:
                    self.ledger.record_intent(intent, run_id=run_id)
            if approval is not None:
                if plan is None:
                    raise PersistenceError("approval has no verified order plan")
                self.ledger.record_approval(
                    record_from_json(approval.payload, ArtifactType.APPROVED_LIST),
                    run_id=run_id,
                    now=approval.envelope.created_at,
                )
        for claim in claims:
            self.ledger.record_submission(
                claim.intent_id, run_id=claim.run_id, claimed_at=claim.claimed_at
            )
        for item in confirmations:
            body = item["body"]
            self.ledger.record_event(
                event_id=f"gate-confirmation:{item['seq']}",
                kind="confirmations",
                intent_id=body["intent_id"],
                payload={"run_id": item["run_id"], **body},
                occurred_at=datetime.fromisoformat(item["decided_at"]),
            )
            if body["tool"] == CANCEL_TOOL:
                self.ledger.record_event(
                    event_id=f"gate-cancel:{item['seq']}",
                    kind="cancels",
                    intent_id=body["intent_id"],
                    payload={"phase": "confirmation", "run_id": item["run_id"], **body},
                    occurred_at=datetime.fromisoformat(item["decided_at"]),
                )


@dataclass(frozen=True, slots=True)
class ExecutionObservation:
    reconciliation: Reconciliation
    suspend: bool
    cancellation_requests: tuple[dict[str, Any], ...] = ()


class PostExecutionService:
    def __init__(
        self,
        ledger: LedgerStore,
        *,
        broker: BrokerReader,
        account: PaperAccountContext,
        execution_path: Path,
        kill_switch: KillSwitch,
        now: Callable[[], datetime],
        sync: Callable[[RunStamp], None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.broker = broker
        self.account = account
        self.execution_path = execution_path
        self.kill_switch = kill_switch
        self.now = now
        self.sync = sync

    def observe(self, *, run: RunStamp, gate: OrderConfirmGate) -> ExecutionObservation:
        if self.broker.account() != self.account:
            raise ValueError("broker account does not match expected paper account")
        if self.sync is not None:
            self.sync(run)
        view = self.ledger.view()
        if view.account != self.account:
            raise ValueError("ledger account does not match expected paper account")
        now = self.now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("observation time must be timezone-aware")
        if now.astimezone(ET).date() != run.cycle_date:
            raise ValueError("post-execution observation must use the current ET session")
        claims = {
            claim.intent_id: claim
            for claim in ExecutionStore.read_claims(self.execution_path, account=self.account)
        }
        for submission in view.submissions:
            claim = claims.get(submission.intent_id)
            if claim is None or (claim.run_id, claim.claimed_at) != (
                submission.run_id,
                submission.claimed_at,
            ):
                raise PersistenceError("ledger submission differs from durable execution claim")
        snapshot = BrokerView(
            account=self.account,
            positions=self.broker.positions(),
            orders=self.broker.orders(run.cycle_date),
            cash=self.broker.cash(),
            observed_at=now,
        )
        recon = reconcile_views(view, snapshot, now, run=run)
        fee = infer_fee(view, snapshot, now, run=run)
        if fee is not None:
            charged = set(fee.broker_order_ids)
            paid = {o.intent_id for o in snapshot.orders if o.broker_order_id in charged}
            already = {o for f in getattr(view, "fees", ()) for o in f.broker_order_ids}
            try:
                self.ledger.record_fee(fee, intent_ids=tuple(sorted(paid)))
            except LedgerConflictError:
                # The ledger keeps one fee event per covered fill: a further fee it
                # still rejects (the same fill re-charged, or a conflicting event)
                # stays a cash break (fail closed). A conflict on an order with no
                # recorded fee is still an error.
                if not charged & already:
                    raise
            else:
                view = self.ledger.view()
                recon = reconcile_views(view, snapshot, now, run=run)
        refreshed = apply_financing(self.ledger, view, snapshot, now, run=run)
        if refreshed is not None:
            view = refreshed
            recon = reconcile_views(view, snapshot, now, run=run)
        if recon.requires_kill_switch:
            self.kill_switch.activate(
                actor="reconciler", reason="unmatched broker order", occurred_at=now
            )
        if recon.orders_match:
            for order in snapshot.orders:
                if claims[order.intent_id].broker_order_id not in (None, order.broker_order_id):
                    raise PersistenceError("broker order differs from durable execution binding")
        record_observation(self.ledger, run, snapshot, recon)
        requests = []
        close = COMPETITION_SESSIONS.get(run.cycle_date)
        cutoff = (
            datetime.combine(run.cycle_date, close, ET) - timedelta(minutes=15)
            if close is not None
            else None
        )
        if recon.orders_match:
            for order in snapshot.orders:
                claim = claims[order.intent_id]
                if claim.broker_order_id not in (None, order.broker_order_id):
                    raise PersistenceError("broker order differs from durable execution binding")
                if claim.run_id == run.run_id:
                    gate.register_broker_order(order.intent_id, order.broker_order_id)
                state = order.raw_metadata["order_state"]
                if (
                    state == "working"
                    and claim.run_id == run.run_id
                    and not claim.cancel_claimed
                    and cutoff is not None
                    and cutoff <= now < datetime.combine(run.cycle_date, close, ET)
                ):
                    arguments = gate.authorize_cancellation(order.broker_order_id)
                    self.ledger.record_event(
                        event_id=f"cancel-authorization:{order.broker_order_id}:{now.isoformat()}",
                        kind="cancels",
                        intent_id=order.intent_id,
                        payload={"phase": "authorized", "arguments": arguments},
                        occurred_at=now,
                    )
                    requests.append(arguments)
        return ExecutionObservation(
            reconciliation=recon,
            suspend=recon.requires_suspend or recon.requires_kill_switch,
            cancellation_requests=tuple(requests),
        )
