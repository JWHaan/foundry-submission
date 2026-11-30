"""Read-only telemetry publisher: runtime SQLite sources to one sanitized JSON snapshot.

Usage::

    python -m foundry.telemetry.publisher --root <runtime> [--db <ledger>]
        [--export-path <dir>/snapshot.json] [--dry-run]

Without ``--export-path`` the sanitized snapshot is printed. With it, the snapshot
is published atomically into that directory: ``snapshot.<sha256>.json`` (immutable),
``snapshot.json`` (mutable copy), then ``manifest.json`` last. ``--dry-run`` checks
the destination without touching the filesystem.

Projection is explicit: every public field is computed from named source columns.
Nothing is copied from free text, broker payloads, transcripts or artifact files.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import functools
import hashlib
import math
import os
import statistics
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, get_args
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from foundry.telemetry import operations as ops_reader
from foundry.telemetry import pnl, reader
from foundry.telemetry.decisions import build_decisions
from foundry.telemetry.models import (
    Cycle,
    DataPreparation,
    EndOfDayReport,
    EquityPoint,
    Governance,
    IntentStatus,
    JobRun,
    Manifest,
    Operations,
    Performance,
    Portfolio,
    Position,
    RunHistory,
    SeatName,
    SeatStatus,
    Source,
    Sources,
    StageStatus,
    StrategyTransitionEvent,
    Summary,
    TargetAllocation,
    TelemetrySnapshot,
    Trade,
    VetoEvent,
    VetoReason,
)
from foundry.telemetry.reader import SourceUnavailable
from foundry.telemetry.run_history import build_run_history

SCHEMA_VERSION = "1"
PERFORMANCE_HISTORY_LIMIT = 5000
CYCLE_LIMIT = 30
#: Newest broker orders shown in the trade ledger (the contract allows 2000).
TRADE_LIMIT = 2000
#: Run IDs of the Spike verification scripts; their fills are labelled, not hidden.
VERIFICATION_RUN_PREFIXES = ("spike",)
_ET = ZoneInfo("America/New_York")
VETO_EVENT_LIMIT = 500
SHARPE_MIN_RETURNS = 20
TRADING_DAYS = 252
_SEATS: tuple[SeatName, ...] = ("researcher", "pm", "risk_auditor", "executor")
_STAGE_ORDER = ("guard", "S1", "S2", "S3", "S4", "S5", "S6", "wait_open", "S7", "S8")
_VETO_REASONS = frozenset(get_args(VetoReason))
_HEALTH_FROM_SUMMARY = {
    "valid": "valid",
    "retried": "valid_after_retry",
    "defaulted": "defaulted",
    "timed-out": "timed-out",
    "stale": "stale",
}
_HEALTH_FROM_OUTCOME = {
    "valid": "valid",
    "valid_after_retry": "valid_after_retry",
    "defaulted": "defaulted",
}
_CYCLE_STATUS = frozenset({"running", "completed", "stopped"})
_STOP_REASONS = frozenset(get_args(get_args(Cycle.model_fields["stop_reason"].annotation)[0]))

#: What a ``STAGE::CLASS`` stop code publishes as: the failure class in the closed
#: ``StopReason`` vocabulary. Unknown classes become ``other``; the full record
#: stays in ``summary["stop"]``.
_STOP_CODE_CLASS = {
    "CONTRACT_VALIDATION": "contract_invalid",
    "DATA_QUALITY": "data_quality",
    "SEAT_OUTPUT": "seat_output",
    "BROKER_IO": "broker_io",
    "LIMITER": "limiter",
    "GATE_BUILD": "gate_build",
    "RECON_DISCREPANCY": "recon_break",
    "INTERNAL": "internal",
}


def _stop_code_reason(reason: Any) -> str:
    if isinstance(reason, str) and "::" in reason:
        return _STOP_CODE_CLASS.get(reason.split("::", 1)[1], "other")
    return "other"
_STATIC_LIMITATIONS = (
    "benchmark_unavailable",
    "latency_unavailable",
)


class PublishError(Exception):
    """Publication refused. The message is a closed, generic category; no paths or raw errors."""


# ------------------------------------------------------------------ identifiers


def public_id(raw: str) -> str:
    """Opaque public identifier: ``pub_`` plus 24 hex characters of SHA-256(raw)."""

    return "pub_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _utc(value: datetime | None) -> datetime:
    current = value if value is not None else datetime.now(UTC)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("publication time must be timezone-aware")
    return current.astimezone(UTC)


def _finite_or_none(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _number(value: object) -> float | None:
    """A finite real number from summary JSON; booleans are not numbers here."""

    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return _finite_or_none(float(value))
    except OverflowError:
        return None


# ---------------------------------------------------------------- NAV metrics


@dataclass(frozen=True, slots=True)
class NavMetrics:
    history: tuple[EquityPoint, ...]
    return_pct: float | None
    max_drawdown: float | None
    sharpe: float | None
    sharpe_sample_sufficient: bool


def _pct_change(current: float, base: float) -> float | None:
    if base <= 0:
        return None
    return (current / base - 1.0) * 100.0


def nav_metrics(navs: Sequence[reader.NavRow]) -> NavMetrics:
    """NAV-change metrics from the recorded daily series, oldest first.

    Returns are NAV changes, not cash-flow-adjusted. Sharpe uses consecutive recorded
    NAV rows as periods, daily252, zero risk-free rate, sample standard deviation, and
    requires at least ``SHARPE_MIN_RETURNS`` returns.
    """

    if not navs:
        return NavMetrics((), None, None, None, False)
    base = navs[0].nav
    peak = 0.0
    points: list[EquityPoint] = []
    drawdowns: list[float] = []
    for row in navs:
        peak = max(peak, row.nav)
        drawdown = (peak - row.nav) / peak * 100.0 if peak > 0 else None
        if drawdown is not None:
            drawdowns.append(drawdown)
        points.append(
            EquityPoint(
                session=row.session,
                equity=float(row.nav),
                return_pct=_finite_or_none(_pct_change(row.nav, base)),
                benchmark_return_pct=None,
                drawdown_pct=drawdown,
            )
        )
    returns = [cur.nav / prev.nav - 1.0 for prev, cur in pairwise(navs) if prev.nav > 0]
    sharpe: float | None = None
    if len(returns) >= SHARPE_MIN_RETURNS:
        spread = statistics.stdev(returns)
        if spread > 1e-12:
            sharpe = _finite_or_none(statistics.fmean(returns) / spread * math.sqrt(TRADING_DAYS))
    return NavMetrics(
        history=tuple(points[-PERFORMANCE_HISTORY_LIMIT:]),
        return_pct=_finite_or_none(_pct_change(navs[-1].nav, base)),
        max_drawdown=max(drawdowns) if drawdowns else None,
        sharpe=sharpe,
        sharpe_sample_sufficient=len(returns) >= SHARPE_MIN_RETURNS,
    )


# ------------------------------------------------------------- intent facts


def _slippage_bps(side: str, average: float, reference: float) -> float | None:
    """Positive means adverse to the order: paid above reference on a buy, below on a sell."""

    if not (math.isfinite(average) and average > 0 and reference > 0):
        return None
    move = average - reference if side == "buy" else reference - average
    adverse = move / reference
    return adverse * 1e4


class _LedgerFacts:
    """Per-intent facts keyed by intent ID, built from the ledger's verified rows."""

    def __init__(self, ledger: reader.LedgerData | None) -> None:
        self.intents: dict[str, reader.IntentRow] = {}
        self.approvals: dict[str, reader.ApprovalRow] = {}
        self.submitted: frozenset[str] = frozenset()
        self.broker: dict[str, reader.BrokerRow] = {}
        self.fills: dict[str, tuple[float, float]] = {}
        self.blocked: set[str] = set()
        self.cancelled: set[str] = set()
        self.intents_by_run: dict[str, list[reader.IntentRow]] = {}
        if ledger is None:
            return
        self.intents = {i.intent_id: i for i in ledger.intents}
        self.approvals = {a.intent_id: a for a in ledger.approvals}
        self.submitted = ledger.submitted
        self.broker = {b.intent_id: b for b in ledger.broker_latest}
        for fill in ledger.fills:
            quantity, notional = self.fills.get(fill.intent_id, (0.0, 0.0))
            self.fills[fill.intent_id] = (
                quantity + fill.cumulative_quantity,
                notional + fill.cumulative_notional,
            )
        for event in ledger.events:
            if event.intent_id is None:
                continue
            if event.kind == "blocks":
                self.blocked.add(event.intent_id)
            elif event.kind == "cancels":
                self.cancelled.add(event.intent_id)
        for intent in ledger.intents:
            self.intents_by_run.setdefault(intent.run_id, []).append(intent)


@dataclass(frozen=True, slots=True)
class _IntentView:
    status: IntentStatus
    requested: float
    filled: float | None
    slippage: float | None
    approved: float | None


def _intent_view(facts: _LedgerFacts, intent: reader.IntentRow, cycle_status: str) -> _IntentView:
    approval = facts.approvals.get(intent.intent_id)
    requested = approval.quantity if approval is not None else abs(intent.delta_qty)
    submitted = intent.intent_id in facts.submitted
    fill_totals = facts.fills.get(intent.intent_id)
    filled: float | None = None
    slippage: float | None = None
    if submitted and fill_totals is not None:
        filled = fill_totals[0]
    if fill_totals and fill_totals[0] > 0:
        slippage = _slippage_bps(
            intent.side, fill_totals[1] / fill_totals[0], intent.reference_price
        )
    broker = facts.broker.get(intent.intent_id)
    broker_status = broker.status if broker is not None else None
    status: str
    reason: str | None = None
    if intent.intent_id in facts.blocked or (approval is not None and not approval.engine_allowed):
        status, reason = "blocked", "gate_blocked"
    elif intent.intent_id in facts.cancelled:
        status = "cancelled"
    elif broker_status == "REJECTED":
        status, reason = "rejected", "broker_rejected"
    elif broker_status == "UNCERTAIN":
        status = "uncertain"
    elif approval is None:
        status = "planned"
    elif not submitted:
        status = "approved"
        reason = "not_submitted" if cycle_status in ("completed", "stopped") else None
    elif filled is None or filled <= 0:
        status = "submitted"
    elif filled >= approval.quantity - 1e-9:
        status = "filled"
    else:
        status = "partial"
    model = IntentStatus(
        intent_id=public_id(intent.intent_id),
        symbol=intent.symbol,
        side=intent.side,
        status=status,
        requested_qty=abs(float(requested)),
        filled_qty=filled,
        slippage_bps=_finite_or_none(slippage),
        block_reason=reason,
    )
    return _IntentView(
        status=model,
        requested=float(requested),
        filled=filled,
        slippage=slippage,
        approved=approval.quantity if approval is not None else None,
    )


# ------------------------------------------------------------ portfolio

#: Repository-relative GICS sector table (``symbol,sector``), one row per S&P 500 constituent.
_SECTOR_FILE = Path(__file__).resolve().parents[3] / "configs" / "gics_sectors.csv"
_GICS_SECTORS = frozenset(
    {
        "Communication Services",
        "Consumer Discretionary",
        "Consumer Staples",
        "Energy",
        "Financials",
        "Health Care",
        "Industrials",
        "Information Technology",
        "Materials",
        "Real Estate",
        "Utilities",
    }
)


@functools.lru_cache(maxsize=1)
def _gics_sectors() -> dict[str, str]:
    """Symbol to sector, loaded once. A missing or unreadable file yields no sectors at all."""

    table: dict[str, str] = {}
    try:
        with _SECTOR_FILE.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                symbol = (row.get("symbol") or "").strip().upper()
                sector = (row.get("sector") or "").strip()
                if symbol and sector in _GICS_SECTORS:
                    table[symbol] = sector
    except (OSError, ValueError, csv.Error):
        return {}
    return table


def _sector_key(symbol: str) -> str:
    """Canonical bare form used by the sector table: no ``US.`` prefix, dot for share classes."""

    key = symbol.strip().upper()
    if key.startswith("US."):
        key = key[3:]
    return key.replace("-", ".")


def _sector_for(symbol: str) -> str | None:
    return _gics_sectors().get(_sector_key(symbol))


def _position(book: pnl.CostBook | None, row: reader.PositionRow) -> Position:
    """A snapshot position; cost and P&L only when recorded fills explain the whole holding."""

    avg_price, unrealised = pnl.position_pnl(
        book, row.symbol, float(row.quantity), float(row.market_price)
    )
    avg_price = _finite_or_none(avg_price)
    unrealised = _finite_or_none(unrealised)
    if avg_price is None or avg_price < 0:
        avg_price, unrealised = None, None
    return Position(
        symbol=row.symbol,
        qty=float(row.quantity),
        avg_price=avg_price,
        current_price=float(row.market_price),
        pnl=unrealised,
        sector=_sector_for(row.symbol),
    )


def _portfolio(
    snapshot: reader.SnapshotRow | None,
    book: pnl.CostBook | None = None,
) -> tuple[list[Position], float | None, float | None, float | None]:
    """Positions with market values; exposures use the snapshot's own equity."""

    if snapshot is None:
        return [], None, None, None
    market = {p.symbol: p.quantity * p.market_price for p in snapshot.positions}
    equity = snapshot.cash + sum(market.values())
    positions = [_position(book, p) for p in snapshot.positions]
    if not math.isfinite(equity) or equity <= 0:
        return positions, equity, None, None
    gross = sum(abs(value) for value in market.values()) / equity * 100.0
    net = sum(market.values()) / equity * 100.0
    return positions, equity, _finite_or_none(gross), _finite_or_none(net)


def _targets(
    facts: _LedgerFacts, run_id: str | None, equity: float | None
) -> list[TargetAllocation]:
    """Post-gate targets: approved quantity applied to the intent's recorded current holding."""

    if run_id is None:
        return []
    out: list[TargetAllocation] = []
    for approval in facts.approvals.values():
        intent = facts.intents.get(approval.intent_id)
        if approval.run_id != run_id or intent is None or not approval.engine_allowed:
            continue
        sign = 1.0 if approval.side == "buy" else -1.0
        target = intent.current_qty + sign * approval.quantity
        allocation = None
        if equity is not None and equity > 0 and approval.reference_price > 0:
            allocation = _finite_or_none(target * approval.reference_price / equity * 100.0)
        out.append(
            TargetAllocation(
                symbol=approval.symbol,
                target_qty=float(target),
                allocation_pct=allocation,
                basis="post_gate",
                cycle_id=public_id(run_id),
            )
        )
    out.sort(key=lambda t: (t.symbol, t.cycle_id))
    return out


# ------------------------------------------------------------- cycles


def _cycle(
    run: reader.RunRow,
    facts: _LedgerFacts,
) -> Cycle:
    summary = run.summary or {}
    status = summary.get("status")
    cycle_status = status if status in _CYCLE_STATUS else "unknown"
    stages = [
        StageStatus(
            stage=stage,
            status=state,
            observed_at=observed,
        )
        for stage, state, observed in sorted(run.stages, key=lambda s: _STAGE_ORDER.index(s[0]))
    ]
    observed = max([s.observed_at for s in stages] or [run.created_at])
    views = [
        _intent_view(facts, intent, cycle_status)
        for intent in sorted(
            facts.intents_by_run.get(run.run_id, []), key=lambda i: (i.symbol, i.intent_id)
        )
    ]
    approved_total = sum(v.approved or 0.0 for v in views if v.approved is not None)
    filled_total = sum(v.filled or 0.0 for v in views if v.approved is not None)
    # Filled shares can never exceed approved shares; if they do, the rate is not reported.
    fill_rate = None
    unknown_execution = any(
        v.approved is not None
        and v.filled is None
        and v.status.status in {"submitted", "uncertain", "cancelled", "rejected"}
        for v in views
    )
    if not unknown_execution and approved_total > 0 and filled_total <= approved_total + 1e-9:
        fill_rate = filled_total / approved_total * 100.0
    priced = [v for v in views if v.slippage is not None and v.filled]
    weight = sum(v.filled or 0.0 for v in priced)
    slippage = (
        _finite_or_none(sum((v.filled or 0.0) * (v.slippage or 0.0) for v in priced) / weight)
        if weight > 0
        else None
    )
    reason = summary.get("reason")
    stop_reason = None
    if reason is not None:
        stop_reason = reason if reason in _STOP_REASONS else _stop_code_reason(reason)
    return Cycle(
        cycle_id=public_id(run.run_id),
        session=run.session,
        status=cycle_status,
        stop_reason=stop_reason,
        observed_at=observed,
        stages=stages,
        intents=[v.status for v in views],
        fill_rate_pct=_finite_or_none(fill_rate),
        slippage_bps=slippage,
    )


# ---------------------------------------------------------- trades


def _fee_shares(ledger: reader.LedgerData) -> dict[str, float]:
    """Each recorded fee split across the orders it covers, in proportion to notional."""

    notional = {f.broker_order_id: f.cumulative_notional for f in ledger.fills}
    shares: dict[str, float] = {}
    for fee in ledger.fees:
        covered = [o for o in fee.broker_order_ids if o in notional]
        if not covered:
            continue
        total = sum(abs(notional[o]) for o in covered)
        for order in covered:
            weight = abs(notional[order]) / total if total > 0 else 1 / len(covered)
            shares[order] = shares.get(order, 0.0) + fee.amount * weight
    return shares


def _trades(
    ledger: reader.LedgerData | None,
    facts: _LedgerFacts,
    book: pnl.CostBook | None = None,
) -> tuple[list[Trade], bool]:
    """Trade ledger, newest first. Returns (trades, incomplete)."""

    if ledger is None:
        return [], False
    fees = _fee_shares(ledger)
    incomplete = False
    rows: list[Trade] = []
    for fill in ledger.fills:
        if fill.cumulative_quantity <= 0:
            continue
        intent = facts.intents.get(fill.intent_id)
        if intent is None or fill.observed_at is None:
            incomplete = True  # a fill the ledger cannot attribute is not invented
            continue
        avg = fill.cumulative_notional / fill.cumulative_quantity
        kind = "verification" if intent.run_id.startswith(VERIFICATION_RUN_PREFIXES) else "strategy"
        rows.append(
            Trade(
                trade_id=public_id(f"trade:{fill.intent_id}:{fill.broker_order_id}"),
                cycle_id=public_id(intent.run_id),
                session=fill.observed_at.astimezone(_ET).date().isoformat(),
                observed_at=fill.observed_at,
                kind=kind,
                symbol=intent.symbol,
                side=intent.side,
                qty=fill.cumulative_quantity,
                avg_price=avg,
                notional=abs(fill.cumulative_notional),
                fee=_finite_or_none(fees.get(fill.broker_order_id)),
                slippage_bps=_finite_or_none(
                    _slippage_bps(intent.side, avg, intent.reference_price)
                ),
                realized_pnl=_finite_or_none(
                    book.realized_by_order.get(fill.broker_order_id) if book else None
                ),
            )
        )
    rows.sort(key=lambda t: (t.observed_at, t.trade_id), reverse=True)
    if len(rows) > TRADE_LIMIT:
        rows, incomplete = rows[:TRADE_LIMIT], True
    return rows, incomplete


# ---------------------------------------------------------- operations

#: A job with a start line but no finish is "running" for this long, then "unknown".
JOB_RUNNING_GRACE_SECONDS = 6 * 3600
JOB_LIMIT = 200


def _job_outcome(job: str, code: int | None) -> str:
    if code is None:
        return "unknown"
    if code == 0:
        return "ok"
    if job == "eod" and code == 3:
        return "skipped"
    if (job == "cycle" and code in (3, 4)) or (job == "eod" and code == 2):
        return "stopped"
    return "failed"


def _job_runs(events: Sequence[ops_reader.JobEvent], now: datetime) -> list[JobRun]:
    starts: dict[tuple[str, str], ops_reader.JobEvent] = {}
    finishes: dict[tuple[str, str], ops_reader.JobEvent] = {}
    for event in events:
        key = (event.job, event.run)
        (starts if event.event == "start" else finishes)[key] = event
    runs: list[JobRun] = []
    for key, start in starts.items():
        finish = finishes.get(key)
        if finish is None:
            age = (now - start.at).total_seconds()
            outcome = "running" if 0 <= age < JOB_RUNNING_GRACE_SECONDS else "unknown"
            code = None
        else:
            code = finish.exit_code if finish.exit_code is not None else None
            outcome = _job_outcome(start.job, code)
        runs.append(
            JobRun(
                job=start.job,
                started_at=start.at,
                finished_at=finish.at if finish is not None else None,
                outcome=outcome,
                exit_code=code if code is not None and -1 <= code <= 255 else None,
            )
        )
    runs.sort(key=lambda r: r.started_at, reverse=True)
    return runs[:JOB_LIMIT]


def _operations(data: ops_reader.OperationsData | None, now: datetime) -> Operations:
    if data is None:
        return Operations(
            as_of=None,
            strategy_status=None,
            transitions=[],
            data_preparations=[],
            jobs=[],
            end_of_day=[],
        )
    return Operations(
        as_of=data.observed_at,
        strategy_status=data.strategy_status,
        transitions=[
            StrategyTransitionEvent(
                from_status=t.from_status,
                to_status=t.to_status,
                occurred_at=t.at,
                cause=t.cause,
            )
            for t in sorted(data.transitions, key=lambda t: t.at, reverse=True)[:100]
        ],
        data_preparations=[
            DataPreparation(
                session=p.session,
                prepared_at=p.prepared_at,
                quality_ok=p.quality_ok,
                eligible_count=p.eligible_count,
                total_members=p.total_members,
                excluded_count=p.excluded_count,
                issue=p.issue,
            )
            for p in data.preparations
        ],
        jobs=_job_runs(data.jobs, now),
        end_of_day=[
            EndOfDayReport(
                session=r.session,
                generated_at=r.generated_at,
                nav=r.nav,
                daily_return_pct=_finite_or_none(
                    r.daily_return * 100.0 if r.daily_return is not None else None
                ),
                drawdown_pct=r.drawdown * 100.0,
                strategy_status=r.strategy_status,
                reconciliation=(
                    "unknown"
                    if r.reconciliation_clean is None
                    else ("clean" if r.reconciliation_clean else "break")
                ),
                fills=r.fills,
                fees=r.fees,
            )
            for r in data.reports
        ],
    )


# ---------------------------------------------------------- governance


def _research_policy(summary: dict[str, Any] | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    policy = summary.get("policy")
    research = policy.get("research") if isinstance(policy, dict) else None
    return research if isinstance(research, dict) else None


def _latest_artifact(
    rows: Sequence[reader.ArtifactRow], run_id: str | None, seat: str
) -> reader.ArtifactRow | None:
    matches = [r for r in rows if r.run_id == run_id and r.producer == seat]
    return max(matches, key=lambda r: r.created_at) if matches else None


def _governance(
    *,
    run: reader.RunRow | None,
    run_id: str | None,
    artifacts: reader.ArtifactData | None,
    controls: reader.ControlData | None,
    run_history: RunHistory,
) -> Governance:
    summary = run.summary if run is not None else None
    rows = artifacts.artifacts if artifacts is not None else ()
    seat_health = summary.get("seat_health") if summary else None
    seat_details = summary.get("seat_details") if summary else None
    seats: list[SeatStatus] = []
    for seat in _SEATS:
        artifact = _latest_artifact(rows, run_id, seat)
        health = "unknown"
        if isinstance(seat_health, dict) and seat in seat_health:
            health = _HEALTH_FROM_SUMMARY.get(str(seat_health[seat]), "unknown")
        elif artifact is not None and artifact.outcome in _HEALTH_FROM_OUTCOME:
            health = _HEALTH_FROM_OUTCOME[artifact.outcome]
        credits: float | None = None
        detail = seat_details.get(seat) if isinstance(seat_details, dict) else None
        durable_credits = _number(detail.get("credits")) if isinstance(detail, dict) else None
        if durable_credits is not None and durable_credits >= 0:
            credits = durable_credits
        elif artifact is not None and artifact.cost_credits is not None:
            credits = artifact.cost_credits
        seats.append(
            SeatStatus(
                seat=seat,
                health=health,
                observed_at=artifact.created_at if artifact is not None else None,
                credits=credits,
                attempts=artifact.attempts if artifact is not None else None,
                latency_ms=None,
            )
        )

    policy = _research_policy(summary)
    operative = summary.get("policy") if summary else None
    operative = operative if isinstance(operative, dict) else {}
    effective_pm = summary.get("effective_pm") if summary else None
    effective_pm = effective_pm if isinstance(effective_pm, dict) else None
    paused = effective_pm is not None and effective_pm.get("pause") is True
    candidate = _number(effective_pm.get("gross_scale")) if effective_pm else None
    gross_scale = candidate if candidate is not None and 0 <= candidate <= 1 else None
    late = operative.get("late")
    late_scale = _number(late.get("effective_scale")) if isinstance(late, dict) else None
    late_active = late_scale is not None and 0 <= late_scale <= 0.5
    s4 = operative.get("s4")
    s4_scale = _number(s4.get("applied_scale")) if isinstance(s4, dict) else None
    for cap in (s4_scale, late_scale):
        if cap is not None and 0 <= cap <= 1 and gross_scale is not None:
            gross_scale = min(gross_scale, cap)
    entries_frozen = policy.get("entries_frozen") if policy else None
    ceiling = _number(policy.get("gross_scale_ceiling")) if policy else None
    pm_health = seat_health.get("pm") if isinstance(seat_health, dict) else None
    if paused:
        degradation = "paused"
    elif late_active:
        degradation = "reduce_only"
    elif policy is None or gross_scale is None or pm_health in {"defaulted", "timed-out", "stale"}:
        degradation = "unknown"
    elif entries_frozen is True:
        degradation = "entries_frozen"
    elif (ceiling is not None and ceiling < 1) or gross_scale < 1:
        degradation = "scaled"
    else:
        degradation = "normal"

    raw = policy.get("raw_vetoes") if policy else None
    rulings = effective_pm.get("veto_rulings") if effective_pm else None
    raw_count = len(raw) if isinstance(raw, list) else None
    effective_count = (
        sum(isinstance(r, dict) and r.get("ruling") == "accept" for r in rulings)
        if isinstance(rulings, list)
        else None
    )

    summary_reason = summary.get("reason") if summary else None
    run_stages = {stage for stage, _, _ in (run.stages if run else ())}
    s8 = next((state for stage, state, _ in (run.stages if run else ()) if stage == "S8"), None)
    # A "break" is a genuine broker/ledger mismatch only: an S8 stage failure of
    # another class (gate build, broker IO) is a stage failure, not a verdict.
    stop = summary.get("stop") if summary else None
    stop_failure = stop.get("failure") if isinstance(stop, dict) else None
    if summary_reason == "recon_break" or stop_failure == "RECON_DISCREPANCY":
        reconciliation = "break"
    elif summary and summary.get("status") == "completed" and s8 == "done" and "S8" in run_stages:
        reconciliation = "clean"
    else:
        reconciliation = "unknown"

    kill_active = controls.active if controls is not None else None
    if (
        kill_active
        or paused
        or reconciliation == "break"
        or (summary is not None and summary.get("status") == "stopped")
    ):
        fail_closed = "blocked"
    elif controls is not None and reconciliation == "clean":
        fail_closed = "clear"
    else:
        fail_closed = "unknown"

    veto_events: list[VetoEvent] = []
    if artifacts is not None:
        for row in artifacts.vetoes[:VETO_EVENT_LIMIT]:
            codes: list[str] = []
            for code in row.codes:
                value = code if code in _VETO_REASONS else "unknown"
                if value not in codes:
                    codes.append(value)
            veto_events.append(
                VetoEvent(
                    cycle_id=public_id(row.run_id),
                    symbol=row.symbol,
                    codes=codes[:32],
                    observed_at=row.created_at,
                )
            )

    stamps = [s.observed_at for s in seats if s.observed_at is not None]
    if run is not None:
        stamps.append(max([st[2] for st in run.stages] or [run.created_at]))
    if controls is not None and controls.observed_at is not None:
        stamps.append(controls.observed_at)
    return Governance(
        as_of=max(stamps) if stamps else None,
        seats=seats,
        degradation=degradation,
        gross_scale=gross_scale,
        entries_frozen=entries_frozen if isinstance(entries_frozen, bool) else None,
        raw_veto_count=raw_count,
        effective_veto_count=effective_count,
        vetoes=veto_events,
        kill_switch_active=kill_active,
        fail_closed=fail_closed,
        reconciliation=reconciliation,
        run_history=run_history,
    )


# -------------------------------------------------------------- build


@dataclass(frozen=True, slots=True)
class SourcePaths:
    ledger: Path
    artifact_index: Path
    cycles: Path
    controls: Path
    root: Path

    @classmethod
    def for_root(cls, root: Path, ledger: Path | None = None) -> SourcePaths:
        return cls(
            ledger=ledger if ledger is not None else root / "ledger.sqlite",
            artifact_index=root / "artifacts" / "index.sqlite",
            cycles=root / "artifacts" / "cycle.sqlite",
            controls=root / "kill.sqlite",
            root=root,
        )


def _read[T](fn: Callable[[Path], T], path: Path) -> tuple[str, T | None]:
    try:
        return "available", fn(path)
    except SourceUnavailable as exc:
        return exc.state, None


def _source(state: str, observed: datetime | None) -> Source:
    return Source(state=state, observed_at=observed)


def build_snapshot(
    root: Path, *, ledger_path: Path | None = None, now: datetime | None = None
) -> TelemetrySnapshot:
    """Project the runtime sources into one sanitized snapshot. Never writes."""

    paths = SourcePaths.for_root(root, ledger_path)
    published = _utc(now)
    ledger_state, ledger = _read(reader.read_ledger, paths.ledger)
    artifact_state, artifacts = _read(reader.read_artifacts, paths.artifact_index)
    cycle_state, cycles = _read(reader.read_cycles, paths.cycles)
    control_state, controls = _read(reader.read_controls, paths.controls)
    operations_state, operations = _read(ops_reader.read_operations, paths.root)

    facts = _LedgerFacts(ledger)
    if any(len(rows) > reader.MAX_INTENTS_PER_CYCLE for rows in facts.intents_by_run.values()):
        # Over model capacity: the ledger cannot be represented faithfully, so it is refused.
        ledger, ledger_state = None, "invalid"
        facts = _LedgerFacts(None)

    runs = list(cycles.runs) if cycles is not None else []
    runs.sort(key=lambda r: (r.session, r.created_at))
    latest_run = runs[-1] if runs else None
    latest_artifact_run: str | None = None
    if artifacts is not None and artifacts.artifacts:
        latest_artifact_run = max(
            artifacts.artifacts, key=lambda r: (r.cycle_date, r.created_at)
        ).run_id
    run_id = latest_run.run_id if latest_run is not None else latest_artifact_run
    observed_ids = {
        x
        for x in (
            ledger.snapshot.run_id if ledger is not None and ledger.snapshot else None,
            latest_run.run_id if latest_run is not None else None,
            latest_artifact_run,
        )
        if x is not None
    }

    nav = nav_metrics(ledger.navs if ledger is not None else ())
    book = pnl.build_cost_book(ledger)
    positions, equity_snapshot, gross, net = _portfolio(
        ledger.snapshot if ledger is not None else None, book
    )
    cash = ledger.snapshot.cash if ledger is not None and ledger.snapshot else None
    nav_equity = ledger.navs[-1].nav if ledger is not None and ledger.navs else None
    equity = equity_snapshot if equity_snapshot is not None else nav_equity
    targets = _targets(facts, run_id if latest_run is not None else None, equity_snapshot)

    # Newest session first; runs were sorted ascending above.
    cycle_models = [_cycle(run, facts) for run in reversed(runs[-CYCLE_LIMIT:])]
    trades, trades_incomplete = _trades(ledger, facts, book)

    # Average-cost P&L. Unknown components stay null; net needs all three.
    has_snapshot = ledger is not None and ledger.snapshot is not None
    costed = has_snapshot and all(p.avg_price is not None for p in positions)
    unrealized = (
        _finite_or_none(sum(p.pnl or 0.0 for p in positions))
        if has_snapshot and all(p.pnl is not None for p in positions)
        else None
    )
    realized = _finite_or_none(book.realized_total) if book is not None else None
    fees_total = _finite_or_none(book.fees_total) if book is not None else None
    if fees_total is not None and fees_total < 0:
        fees_total = None
    net_pnl = (
        _finite_or_none(realized + unrealized - fees_total)
        if None not in (realized, unrealized, fees_total)
        else None
    )

    # Decision log: every recorded intent, with the same status derivation as the cycles.
    cycle_status_by_run = {
        r.run_id: (
            (r.summary or {}).get("status")
            if (r.summary or {}).get("status") in _CYCLE_STATUS
            else "unknown"
        )
        for r in runs
    }
    intent_status = {
        intent.intent_id: _intent_view(
            facts, intent, cycle_status_by_run.get(intent.run_id, "unknown")
        ).status
        for intent in facts.intents.values()
    }
    decisions, decision_limitations = build_decisions(
        ledger=ledger,
        artifacts=artifacts,
        runs=runs,
        intent_status=intent_status,
        sources_complete=all(
            state == "available" for state in (ledger_state, artifact_state, cycle_state)
        ),
    )
    run_history, run_history_limitations = build_run_history(artifacts, runs)

    observed_at_by_source = {
        "ledger": ledger.observed_at if ledger is not None else None,
        "artifacts": artifacts.observed_at if artifacts is not None else None,
        "cycles": cycles.observed_at if cycles is not None else None,
        "controls": None,
        "operations": operations.observed_at if operations is not None else None,
    }
    if controls is not None:
        observed_at_by_source["controls"] = controls.observed_at
    states = {
        "ledger": ledger_state,
        "artifacts": artifact_state,
        "cycles": cycle_state,
        "controls": control_state,
    }
    # The operations feed is supplementary: it is shown with its own state but never decides
    # live/stub mode or the fail-closed verdict, which rest on the four trading sources.
    last_cycle = max((c.observed_at for c in cycle_models), default=None)
    sharpe_sufficient = nav.sharpe_sample_sufficient

    limitations: list[str] = list(_STATIC_LIMITATIONS)
    if not costed:
        limitations.append("cost_basis_unavailable")
    if unrealized is None:
        limitations.append("pnl_unavailable")
    if realized is None:
        limitations.append("realized_pnl_incomplete")
    if fees_total is None and trades:
        limitations.append("fees_unattributed")
    limitations.extend(decision_limitations)
    limitations.extend(run_history_limitations)
    if not sharpe_sufficient:
        limitations.append("insufficient_nav_history")
    if not targets:
        limitations.append("targets_unavailable")
    if any(position.sector is None for position in positions):
        limitations.append("sector_unavailable")
    if any(state != "available" for state in states.values()):
        limitations.append("partial_sources")
    if len(observed_ids) > 1:
        limitations.append("run_mismatch")
    if ledger is not None and ledger.navs:
        limitations.append("nav_change_not_flow_adjusted")
    has_execution = any(
        m.fill_rate_pct is not None or m.slippage_bps is not None for m in cycle_models
    )
    if not has_execution:
        limitations.append("execution_metrics_unavailable")
    if artifacts is not None and artifacts.veto_overflow:
        limitations.append("vetoes_truncated")
    if trades_incomplete:
        limitations.append("trades_incomplete")
    mode = "live" if all(state == "available" for state in states.values()) else "stub"

    governance = _governance(
        run=latest_run,
        run_id=run_id,
        artifacts=artifacts,
        controls=controls,
        run_history=run_history,
    )
    if governance.fail_closed == "clear" and (
        any(state != "available" for state in states.values()) or len(observed_ids) > 1
    ):
        governance = governance.model_copy(update={"fail_closed": "unknown"})
    return TelemetrySnapshot(
        schema_version=SCHEMA_VERSION,
        published_at=published,
        mode=mode,
        sources=Sources(
            ledger=_source(ledger_state, observed_at_by_source["ledger"]),
            artifacts=_source(artifact_state, observed_at_by_source["artifacts"]),
            cycles=_source(cycle_state, observed_at_by_source["cycles"]),
            controls=_source(control_state, observed_at_by_source["controls"]),
            operations=_source(operations_state, observed_at_by_source["operations"]),
        ),
        limitations=list(dict.fromkeys(limitations)),
        summary=Summary(
            equity=_finite_or_none(equity),
            cash=_finite_or_none(cash),
            return_pct=nav.return_pct,
            benchmark_return_pct=None,
            max_drawdown=nav.max_drawdown,
            sharpe=nav.sharpe,
            last_cycle_timestamp=last_cycle,
            unrealized_pnl=unrealized,
            realized_pnl=realized,
            fees=fees_total,
            net_pnl=net_pnl,
        ),
        performance=Performance(
            as_of=ledger.navs[-1].observed_at if ledger is not None and ledger.navs else None,
            history=list(nav.history),
            return_basis="nav_change",
            sharpe_basis="daily_nav_change_252_zero_rf_min_20",
        ),
        portfolio=Portfolio(
            as_of=ledger.snapshot.observed_at if ledger is not None and ledger.snapshot else None,
            positions=positions,
            target_allocations=targets,
            gross_exposure_pct=gross,
            net_exposure_pct=net,
        ),
        governance=governance,
        cycles=cycle_models,
        trades=trades,
        decisions=decisions,
        operations=_operations(operations, published),
    )


def snapshot_bytes(snapshot: TelemetrySnapshot) -> bytes:
    return (snapshot.model_dump_json(indent=2) + "\n").encode("utf-8")


# -------------------------------------------------------------- export


def _fsync_directory(directory: Path) -> None:
    with contextlib.suppress(OSError):
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _atomic_write(target: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    _fsync_directory(target.parent)


def check_destination(export_path: Path, *, root: Path, sha256: str, paths: SourcePaths) -> Path:
    """Validate an export target without writing. Returns the resolved directory."""

    if export_path.name != "snapshot.json":
        raise PublishError("export path must be named snapshot.json")
    directory = Path(os.path.abspath(export_path.parent))
    if os.path.islink(directory):
        raise PublishError("export directory must not be a symbolic link")
    if directory.exists() and not directory.is_dir():
        raise PublishError("export directory is not a directory")
    real_dir = Path(os.path.realpath(directory))
    protected = Path(os.path.realpath(root / "artifacts"))
    if real_dir == protected or protected in real_dir.parents:
        raise PublishError("export directory overlaps the artifact store")

    sources = [paths.ledger, paths.artifact_index, paths.cycles, paths.controls]
    real_sources: set[Path] = set()
    identities: set[tuple[int, int]] = set()
    for source in sources:
        for candidate in (source, *(Path(f"{source}{s}") for s in ("-wal", "-shm", "-journal"))):
            real_sources.add(Path(os.path.realpath(candidate)))
        with contextlib.suppress(OSError):
            stat = os.stat(source)
            identities.add((stat.st_dev, stat.st_ino))

    for name in ("snapshot.json", f"snapshot.{sha256}.json", "manifest.json"):
        destination = real_dir / name
        if destination in real_sources:
            raise PublishError("export destination overlaps a source database")
        if os.path.lexists(destination):
            if os.path.islink(destination):
                raise PublishError("export destination must not be a symbolic link")
            stat = os.stat(destination)
            if (stat.st_dev, stat.st_ino) in identities:
                raise PublishError("export destination is hard-linked to a source database")
    return real_dir


def publish(
    snapshot: TelemetrySnapshot, export_path: Path, *, root: Path, paths: SourcePaths
) -> Manifest:
    data = snapshot_bytes(snapshot)
    sha256 = hashlib.sha256(data).hexdigest()
    real_dir = check_destination(export_path, root=root, sha256=sha256, paths=paths)
    real_dir.mkdir(parents=True, exist_ok=True)
    immutable = real_dir / f"snapshot.{sha256}.json"
    if immutable.exists():
        if immutable.read_bytes() != data:
            raise PublishError("immutable snapshot already exists with different content")
    else:
        _atomic_write(immutable, data)
    _atomic_write(real_dir / "snapshot.json", data)
    manifest = Manifest(
        schema_version=SCHEMA_VERSION,
        snapshot=f"snapshot.{sha256}.json",
        sha256=sha256,
        published_at=snapshot.published_at,
    )
    _atomic_write(real_dir / "manifest.json", (manifest.model_dump_json(indent=2) + "\n").encode())
    return manifest


# ----------------------------------------------------------------- CLI


def _fail(message: str, code: int) -> int:
    print(f"error: {message}", file=sys.stderr)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m foundry.telemetry.publisher")
    parser.add_argument("--root", required=True, type=Path, help="runtime root directory")
    parser.add_argument("--db", type=Path, help="explicit ledger database (overrides root ledger)")
    parser.add_argument("--export-path", type=Path, help="destination <dir>/snapshot.json")
    parser.add_argument("--dry-run", action="store_true", help="validate without writing")
    args = parser.parse_args(argv)

    root = Path(os.path.abspath(args.root))
    if not root.is_dir():
        return _fail("runtime root is not a directory", 2)
    ledger = Path(os.path.abspath(args.db)) if args.db is not None else None
    if ledger is not None and not ledger.is_file():
        return _fail("explicit ledger database does not exist", 2)
    export = Path(os.path.abspath(args.export_path)) if args.export_path is not None else None
    paths = SourcePaths.for_root(root, ledger)
    try:
        snapshot = build_snapshot(root, ledger_path=ledger)
        data = snapshot_bytes(snapshot)
        if export is None or args.dry_run:
            if export is not None:
                check_destination(
                    export,
                    root=root,
                    sha256=hashlib.sha256(data).hexdigest(),
                    paths=paths,
                )
            sys.stdout.write(data.decode("utf-8"))
            return 0
        manifest = publish(snapshot, export, root=root, paths=paths)
    except PublishError as exc:
        return _fail(str(exc), 1)
    except (ValidationError, ValueError, OSError, OverflowError):
        return _fail("publication refused: snapshot failed validation or write", 1)
    sys.stdout.write(f"published {manifest.snapshot} sha256={manifest.sha256}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
