"""Decision log projection: one row per symbol decision per cycle.

Built only from durable ledger, artifact and cycle-summary records. Free text is never read
into these rows: every reason is mapped onto the closed ``DecisionReason`` vocabulary, and a
token outside it becomes ``"unknown"``. Raw intent, run and broker identifiers never leave
this module; the cycle identifier is the opaque public hash.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast, get_args

from foundry.telemetry import reader
from foundry.telemetry.models import (
    Decision,
    DecisionReason,
    Decisions,
    DecisionStage,
    IntentStatus,
)

#: Model capacity for decision rows.
MAX_DECISION_ROWS = 2000
#: Model capacity for reason codes per row.
MAX_REASON_CODES = 32

_KNOWN_REASONS: frozenset[str] = frozenset(get_args(DecisionReason))
_BLOCK_STAGES: dict[str, DecisionStage] = {
    "auditor_reject": "risk_auditor",
    "coerced_reject": "risk_auditor",
    "engine_block": "risk_engine",
    "kill_switch": "executor_gate",
}
#: Block reasons whose detail carries a closed code list. Other details are free text and
#: are never read.
_CODED_DETAIL_REASONS = frozenset({"engine_block", "auditor_reject"})
_RULINGS = frozenset({"accept", "override"})
_EPOCH_FLOOR = datetime.min.replace(tzinfo=UTC)

_Draft = tuple[str, datetime, Decision]


def _public_id(raw: str) -> str:
    """Same value as ``foundry.telemetry.publisher.public_id``; copied to avoid a cycle."""

    return "pub_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _known(token: str) -> DecisionReason:
    return cast(DecisionReason, token) if token in _KNOWN_REASONS else "unknown"


def _dedupe(codes: Iterable[DecisionReason]) -> list[DecisionReason]:
    out: list[DecisionReason] = []
    for code in codes:
        if code not in out:
            out.append(code)
    return out[:MAX_REASON_CODES]


def _detail_codes(reason: str | None, detail: str | None) -> list[DecisionReason]:
    if reason not in _CODED_DETAIL_REASONS or detail is None:
        return []
    if reason == "engine_block":
        # "code: message; code: message" -> keep only the code before each colon.
        tokens = [segment.split(":", 1)[0] for segment in detail.split(";")]
    else:
        # "concentration,gap_risk" or "no verdict".
        tokens = detail.split(",")
    return [_known(token.strip()) for token in tokens if token.strip()]


def _block_facts(
    reason: str | None, detail: str | None
) -> tuple[DecisionStage | None, list[DecisionReason], DecisionReason]:
    """Stage, reason codes and reason code for one gate block event."""

    block_code = _known(reason) if reason is not None else "unknown"
    details = _detail_codes(reason, detail)
    specific = next((code for code in details if code != "unknown"), None)
    stage = _BLOCK_STAGES.get(reason or "")
    codes = _dedupe([block_code, *details])
    return stage, codes, specific if specific is not None else block_code


def _pm_rulings(summary: Mapping[str, Any] | None) -> dict[str, str | None]:
    """Symbol -> PM ruling ("accept"/"override") from the run summary; other values -> None."""

    effective = summary.get("effective_pm") if summary is not None else None
    listed = effective.get("veto_rulings") if isinstance(effective, dict) else None
    out: dict[str, str | None] = {}
    if not isinstance(listed, list):
        return out
    for item in listed:
        if not isinstance(item, dict):
            continue
        symbol, ruling = item.get("symbol"), item.get("ruling")
        if isinstance(symbol, str):
            out[symbol] = ruling if isinstance(ruling, str) and ruling in _RULINGS else None
    return out


def _intent_facts(
    status: IntentStatus | None,
    block: reader.EventRow | None,
    engine_denied: bool,
) -> tuple[DecisionStage | None, str, list[DecisionReason], DecisionReason | None, bool]:
    """Stage, outcome, reason codes, reason code and whether the status was usable."""

    name = status.status if status is not None else "unknown"
    if name == "blocked":
        if block is not None:
            stage, codes, code = _block_facts(block.reason, block.detail)
        elif engine_denied:
            stage, codes, code = "risk_engine", ["engine_block"], "engine_block"
        else:
            return None, "blocked", [], None, False
        return stage, "blocked", codes, code, True
    if name == "cancelled":
        return "broker", "cancelled", ["cancelled"], "cancelled", True
    if name == "rejected":
        return "broker", "rejected", ["broker_rejected"], "broker_rejected", True
    if name == "uncertain":
        return "broker", "submitted", ["broker_uncertain"], "broker_uncertain", True
    if name in ("filled", "partial"):
        return "broker", "filled", [], None, True
    if name == "submitted":
        return "executor_gate", "submitted", [], None, True
    if name == "approved":
        not_submitted = status is not None and status.block_reason == "not_submitted"
        codes: list[DecisionReason] = ["not_submitted"] if not_submitted else []
        reason: DecisionReason | None = "not_submitted" if not_submitted else None
        return "executor_gate", "approved", codes, reason, True
    if name == "planned":
        return None, "proposed", [], None, True
    return None, "proposed", [], None, False


def build_decisions(
    *,
    ledger: reader.LedgerData | None,
    artifacts: reader.ArtifactData | None,
    runs: Sequence[reader.RunRow],
    intent_status: Mapping[str, IntentStatus],
    sources_complete: bool,
) -> tuple[Decisions, list[str]]:
    """Return the decision log model and its limitation codes.

    ``intent_status`` maps raw intent IDs to the publisher's computed status. Raw IDs are
    used only as lookup keys and are never emitted.
    """

    limitations: list[str] = []
    incomplete = not sources_complete or ledger is None or artifacts is None
    run_by_id = {run.run_id: run for run in runs}
    cycle_dates: dict[str, str] = {}
    if artifacts is not None:
        for artifact in artifacts.artifacts:
            cycle_dates.setdefault(artifact.run_id, artifact.cycle_date)
    rulings = {run.run_id: _pm_rulings(run.summary) for run in runs}

    def session_of(run_id: str) -> str | None:
        run = run_by_id.get(run_id)
        return run.session if run is not None else cycle_dates.get(run_id)

    def created_of(run_id: str) -> datetime:
        run = run_by_id.get(run_id)
        return run.created_at if run is not None else _EPOCH_FLOOR

    blocks: dict[str, reader.EventRow] = {}
    engine_denied: set[str] = set()
    intents: tuple[reader.IntentRow, ...] = ()
    if ledger is not None:
        for event in ledger.events:
            if event.kind == "blocks" and event.intent_id is not None:
                blocks[event.intent_id] = event  # the newest block event wins
        engine_denied = {a.intent_id for a in ledger.approvals if not a.engine_allowed}
        intents = ledger.intents

    veto_groups: dict[tuple[str, str], list[str]] = {}
    if artifacts is not None:
        for veto in artifacts.vetoes:
            codes = veto_groups.setdefault((veto.run_id, veto.symbol), [])
            for code in veto.codes:
                if code not in codes:
                    codes.append(code)

    intent_keys = {(intent.run_id, intent.symbol) for intent in intents}
    drafts: list[_Draft] = []

    for intent in intents:
        status = intent_status.get(intent.intent_id)
        stage, outcome, codes, reason_code, usable = _intent_facts(
            status, blocks.get(intent.intent_id), intent.intent_id in engine_denied
        )
        if not usable:
            incomplete = True
        vetoed = (intent.run_id, intent.symbol) in veto_groups
        pm_ruling = rulings.get(intent.run_id, {}).get(intent.symbol) if vetoed else None
        session = session_of(intent.run_id)
        decision = Decision(
            cycle_id=_public_id(intent.run_id),
            session=session,
            symbol=intent.symbol,
            side=intent.side,
            stage=stage,
            outcome=outcome,
            reason_code=reason_code,
            reason_codes=codes,
            pm_ruling=pm_ruling,
            requested_qty=status.requested_qty if status is not None else None,
            filled_qty=status.filled_qty if status is not None else None,
        )
        drafts.append((session or "", created_of(intent.run_id), decision))

    for (run_id, symbol), raw_codes in veto_groups.items():
        if (run_id, symbol) in intent_keys:
            continue
        codes = _dedupe(_known(code) for code in raw_codes)
        ruling = rulings.get(run_id, {}).get(symbol)
        if ruling == "override":
            # The PM overrode the veto and no order was recorded.
            stage, outcome, reason_code = "pm", "approved", None
        else:
            stage, outcome = "researcher", "vetoed"
            reason_code = codes[0] if codes else None
        session = session_of(run_id)
        decision = Decision(
            cycle_id=_public_id(run_id),
            session=session,
            symbol=symbol,
            side=None,
            stage=cast(DecisionStage, stage),
            outcome=cast(str, outcome),
            reason_code=reason_code,
            reason_codes=codes,
            pm_ruling=ruling,
            requested_qty=None,
            filled_qty=None,
        )
        drafts.append((session or "", created_of(run_id), decision))

    # Newest session and run first, then symbol ascending (stable sorts, applied last-key first).
    drafts.sort(key=lambda draft: draft[2].symbol)
    drafts.sort(key=lambda draft: (draft[0], draft[1]), reverse=True)
    if len(drafts) > MAX_DECISION_ROWS:
        drafts = drafts[:MAX_DECISION_ROWS]
        limitations.append("decisions_truncated")
    if artifacts is not None and artifacts.veto_overflow:
        incomplete = True
    if incomplete:
        limitations.append("decisions_incomplete")

    stamps: list[datetime] = []
    if ledger is not None and ledger.observed_at is not None:
        stamps.append(ledger.observed_at)
    if artifacts is not None and artifacts.observed_at is not None:
        stamps.append(artifacts.observed_at)
    for run in runs:
        stamps.append(run.created_at)
        stamps.extend(stamp for _, _, stamp in run.stages)
    as_of = max(stamps) if stamps else None

    model = Decisions(as_of=as_of, rows=[decision for _, _, decision in drafts])
    return model, limitations
