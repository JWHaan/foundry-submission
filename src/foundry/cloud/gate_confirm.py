"""Only exact paper instructions may pass; durable claims precede confirmation."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from foundry.artifacts.records import ApprovedList
from foundry.cloud.api import AGENT_MCP_TOOL_USE, AGENT_TOOL_USE, Event
from foundry.cloud.execution_contract import (
    CANCEL_TOOL,
    PLACE_TOOL,
    PaperAccountContext,
    PaperInstruction,
    build_instructions,
    identifier,
    intent_text,
    positive_decimal,
    us_symbol,
)
from foundry.cloud.execution_store import ExecutionStore
from foundry.core.errors import PersistenceError

TOOL_CONFIRMATION = "user.tool_confirmation"
#: The limiter's per-minute refusal reason (``foundry.ops.limiter.RATE_LIMIT_MINUTE``).
RATE_LIMIT_MINUTE = "rate_limit_minute"
LEDGER_SEAT = "risk_gate"
ACTION_ALLOW = "order_confirm_allow"
ACTION_DENY = "order_confirm_deny"
_HANDLED_EVENT_TYPES = frozenset({AGENT_MCP_TOOL_USE, AGENT_TOOL_USE})
MAX_MINUTE_WAIT_S = 0.25
_RATE_WAIT_SLICE_S = 0.05
_log = logging.getLogger(__name__)


class SubmissionLimiter(Protocol):
    def acquire(self, now: datetime) -> str | None:
        """Consume one submission slot. None means allowed, else a reason."""


class UnlimitedLimiter:
    """Always allows. For tests and dry runs; production must supply a persisted limiter."""

    def __init__(self) -> None:
        self.calls: list[datetime] = []

    def acquire(self, now: datetime) -> str | None:
        self.calls.append(now)
        return None


@dataclass(frozen=True, slots=True, kw_only=True)
class Confirmation:
    allow: bool
    deny_message: str
    intent_id: str | None
    reason: str
    event_id: str
    tool: str


class OrderConfirmGate:
    def __init__(
        self,
        approved: ApprovedList,
        *,
        account: PaperAccountContext,
        run_id: str,
        state_path: Path,
        reduce_only_intents: frozenset[str],
        kill_switch_active: Callable[[], bool],
        limiter: SubmissionLimiter,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        limit_prices: Mapping[str, str] | None = None,
        minute_wait_s: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
        allow_unlimited_limiter: bool = False,
        within_window: Callable[[], bool] | None = None,
    ) -> None:
        # Execution-time limits are part of the contract hash below, so a restart must
        # rebuild the gate from the same recorded prices or the durable store refuses it.
        batch = build_instructions(approved, account, limit_prices=limit_prices)
        self._instructions = batch.instructions
        # Per-order contract rejects surface alongside the instructions; they are
        # withheld, not fatal — one bad approved order never aborts the batch.
        self.rejected = batch.rejected
        self._by_intent = {order.text: order for order in self._instructions}
        self._reduce_only = frozenset(reduce_only_intents)
        if not self._reduce_only <= self._by_intent.keys():
            raise ValueError("reduce-only authorization must be a subset of approved intents")
        self._account = account
        self._approved_halt = approved.kill_switch_active
        self._kill_switch_active = kill_switch_active
        self._limiter = limiter
        self._now = now
        # A per-minute refusal is a pacing signal, not a verdict on the order: wait up to
        # this long for the next slot before denying. Session caps still deny at once.
        if (
            isinstance(minute_wait_s, bool)
            or not isinstance(minute_wait_s, int | float)
            or not math.isfinite(minute_wait_s)
            or minute_wait_s < 0
            or minute_wait_s > MAX_MINUTE_WAIT_S
        ):
            raise ValueError(f"minute_wait_s must be between 0 and {MAX_MINUTE_WAIT_S:.2f} seconds")
        if isinstance(limiter, UnlimitedLimiter) and not allow_unlimited_limiter:
            raise ValueError("UnlimitedLimiter requires an explicit non-production opt-in")
        self._minute_wait_s = float(minute_wait_s)
        self._sleep = sleep
        # A minute-rate wait can outlive the execution window or a halt raised
        # while waiting; both are re-checked after the wait, before allow.
        self._within_window = within_window
        contract = {
            "orders": [o.as_arguments() for o in sorted(self._instructions, key=lambda o: o.text)],
            "reduce_only": sorted(self._reduce_only),
            "halt": self._approved_halt,
        }
        digest = hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()
        self._store = ExecutionStore(
            state_path, run_id=run_id, account=account, contract_hash=digest
        )
        self._authorized_cancellations: set[str] = set()
        self.decisions: list[Confirmation] = []

    @property
    def instructions(self) -> tuple[PaperInstruction, ...]:
        return self._instructions

    def broker_ready_arguments(self) -> list[dict[str, Any]]:
        """Detached placement inputs for the runner's harness-authored message."""
        return [order.as_arguments() for order in self._instructions]

    def register_broker_order(self, intent_id: str, broker_order_id: str) -> None:
        """Harness-only: persist an independently reconciled ID for a claimed intent."""
        if intent_id not in self._by_intent:
            raise ValueError(f"{intent_id} is not in the approved list")
        self._store.register_broker_order(intent_id, broker_order_id)

    def authorize_cancellation(self, broker_order_id: str) -> dict[str, Any]:
        """Harness-only authorization; restart revokes it but cannot release a durable claim."""
        identifier(broker_order_id, "broker_order_id")
        if self._store.broker_intent(broker_order_id) not in self._by_intent:
            raise ValueError("cancellation requires a registered order in this run/account")
        self._authorized_cancellations.add(broker_order_id)
        return {
            "acc_id": self._account.acc_id,
            "market": self._account.market,
            "order_id": broker_order_id,
        }

    @property
    def submitted_intents(self) -> frozenset[str]:
        return self._store.submitted_intents() & frozenset(self._by_intent)

    def decide(self, event: Event) -> Confirmation:
        decision = self._decide(event)
        try:
            self._store.record_confirmation(asdict(decision), now=self._now())
        except sqlite3.Error:
            decision = replace(
                decision,
                allow=False,
                reason="storage_error",
                deny_message="confirmation audit unavailable; reconcile before retrying",
            )
        self.decisions.append(decision)
        return decision

    def confirm(self, event: Event) -> tuple[bool, str]:
        """Runner-callback shape: ``(allow, deny_message)``."""
        c = self.decide(event)
        return c.allow, c.deny_message

    def _decide(self, event: Event) -> Confirmation:
        event_id = str(event.get("id", ""))
        tool = str(event.get("name", ""))

        def deny(reason: str, message: str, intent_id: str | None = None) -> Confirmation:
            return Confirmation(
                allow=False,
                deny_message=message,
                intent_id=intent_id,
                reason=reason,
                event_id=event_id,
                tool=tool,
            )

        def allow(reason: str, intent_id: str | None = None) -> Confirmation:
            return Confirmation(
                allow=True,
                deny_message="",
                intent_id=intent_id,
                reason=reason,
                event_id=event_id,
                tool=tool,
            )

        if event.get("type") not in _HANDLED_EVENT_TYPES:
            return deny("malformed_input", "unsupported event type")
        if event.get("mcp_server_name") != "moomoo":
            return deny("wrong_server", "only the moomoo server is allowed")
        try:
            if tool == CANCEL_TOOL:
                return self._decide_cancel(event.get("input"), deny, allow)
            if tool == PLACE_TOOL:
                return self._decide_place(event.get("input"), deny, allow)
        except (sqlite3.Error, PersistenceError, RuntimeError):
            # A failed/uncertain commit must never turn into an allow or a replay.
            return deny("storage_error", "execution state unavailable; reconcile before retrying")
        return deny("unknown_tool", f"tool {tool!r} is not permitted")

    def _decide_place(
        self, raw: Any, deny: Callable[..., Confirmation], allow: Callable[..., Confirmation]
    ) -> Confirmation:
        if not isinstance(raw, Mapping):
            return deny("malformed_input", "order input must be an object")
        try:
            # The frozen type validates the closed schema, including strict integer
            # enums (bool and floats are not integers) and decimal-string quantities.
            args = PaperInstruction(**raw)
        except (TypeError, ValueError) as exc:
            return deny("malformed_input", str(exc))
        iid = intent_text(args.text)
        expected = self._by_intent.get(iid)
        if expected is None:
            return deny("no_matching_order", "text matches no approved intent")
        actual_fields = args.as_arguments()
        for field, wanted in expected.as_arguments().items():
            actual = actual_fields[field]
            if field == "symbol":
                matches = us_symbol(actual) == us_symbol(wanted)
            elif field in {"qty", "price"}:
                # Decimal equality, never float tolerance or a price-deviation band.
                matches = positive_decimal(actual, field) == positive_decimal(wanted, field)
            else:
                matches = actual == wanted
            if not matches:
                return deny(f"{field}_mismatch", f"{field} does not match approved {iid}", iid)
        halted = self._approved_halt or self._kill_switch_active()
        if halted and iid not in self._reduce_only:
            return deny(
                "kill_switch", f"kill switch is active: only reduce-only orders, not {iid}", iid
            )
        limit_message = None

        def acquire() -> str | None:
            nonlocal limit_message
            limit_message = self._limiter.acquire(self._now())
            return limit_message

        reason = self._store.claim(iid, acquire, self._now())
        waited = 0.0
        while (
            reason == "rate_limited"
            and limit_message == RATE_LIMIT_MINUTE
            and waited < self._minute_wait_s
        ):
            step = min(_RATE_WAIT_SLICE_S, self._minute_wait_s - waited)
            self._sleep(step)
            waited += step
            reason = self._store.claim(iid, acquire, self._now())
        if reason == "already_submitted":
            return deny(reason, f"{iid} has already been submitted", iid)
        if reason == "rate_limited":
            if self._minute_wait_s > 0 and limit_message == RATE_LIMIT_MINUTE:
                _log.warning(
                    "order confirmation for %s still rate limited after %.3f seconds; denying",
                    iid,
                    waited,
                )
            return deny(reason, f"rate limited: {limit_message}", iid)
        # The wait may have crossed the deadline or a halt raised while pacing;
        # a durable claim after the cutoff must never turn into an allow.
        if self._within_window is not None and not self._within_window():
            return deny("late_start", "execution window closed during rate-limit wait", iid)
        halted = self._approved_halt or self._kill_switch_active()
        if halted and iid not in self._reduce_only:
            return deny(
                "kill_switch", f"kill switch is active: only reduce-only orders, not {iid}", iid
            )
        return allow("matched", iid)

    def _decide_cancel(
        self, raw: Any, deny: Callable[..., Confirmation], allow: Callable[..., Confirmation]
    ) -> Confirmation:
        if not isinstance(raw, Mapping) or set(raw) != {"acc_id", "market", "order_id"}:
            return deny("malformed_input", "cancel requires exactly acc_id, market and order_id")
        try:
            identifier(raw["acc_id"], "acc_id")
            identifier(raw["order_id"], "order_id")
        except ValueError as exc:
            return deny("malformed_input", str(exc))
        if type(raw["market"]) is not int:
            return deny("malformed_input", "market must be an integer")
        if raw["acc_id"] != self._account.acc_id or raw["market"] != self._account.market:
            return deny("account_mismatch", "cancel account/market does not match this run")
        order_id = raw["order_id"]
        iid = self._store.broker_intent(order_id)
        if iid not in self._by_intent:
            return deny("cancel_unknown_order", "order ID is not registered in this run/account")
        if order_id not in self._authorized_cancellations:
            return deny(
                "cancel_not_authorized", "harness has not authorized this cancellation", iid
            )
        if not self._store.claim_cancel(order_id):
            return deny("cancel_already_claimed", "cancellation already attempted; reconcile", iid)
        return allow("matched", iid)

    @staticmethod
    def as_confirmation_event(c: Confirmation) -> dict[str, Any]:
        body: dict[str, Any] = {
            "type": TOOL_CONFIRMATION,
            "tool_use_id": c.event_id,
            "result": "allow" if c.allow else "deny",
        }
        if not c.allow:
            body["deny_message"] = c.deny_message
        return body

    def ledger_rows(self) -> list[dict[str, Any]]:
        return [
            {
                "seat": LEDGER_SEAT,
                "subject": c.intent_id or c.event_id,
                "action": ACTION_ALLOW if c.allow else ACTION_DENY,
                "codes": [c.reason],
                "note": c.deny_message or "",
            }
            for c in self.decisions
        ]


__all__ = ["Confirmation", "OrderConfirmGate", "SubmissionLimiter", "UnlimitedLimiter"]
