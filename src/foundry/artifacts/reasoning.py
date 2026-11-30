"""Reasoning ledger: one row per decision, with the why behind it (ARTIFACTS.md section 7.1).

Every agent artifact is flattened into rows a dashboard can show directly:

    seat | subject | action | codes | confidence | evidence | note | rationale

``subject`` is what the decision is about: a symbol, an intent ID, ``book`` (PM
scale or pause), ``kill_switch``, or ``cycle`` (the seat's summary of its cycle).
``symbol`` is filled for every per-name row, including auditor and executor rows
(resolved from their input artifacts), so the dashboard can show one name's full
history across seats. The S6 gate also writes a row for every blocked order, so
the dashboard can show why an order the agents approved still did not go out.

The ledger is a *projection* of the artifacts, not a second record. Rows are written
in the same transaction as the artifact's index row, and ``rebuild`` regenerates the
whole table from the files. If the two ever disagree, the artifacts win.

Reasoning text is display-only. Nothing in the pipeline reads it back.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from foundry.artifacts.envelope import StoredArtifact
from foundry.artifacts.types import ArtifactType

SCHEMA = """
CREATE TABLE IF NOT EXISTS reasoning (
    artifact_id   TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    run_id        TEXT NOT NULL,
    cycle_date    TEXT NOT NULL,
    stage         TEXT NOT NULL,
    seat          TEXT NOT NULL,
    model         TEXT,
    outcome       TEXT,
    subject       TEXT NOT NULL,
    symbol        TEXT,
    action        TEXT NOT NULL,
    codes         TEXT NOT NULL,
    confidence    TEXT,
    evidence_refs TEXT NOT NULL,
    note          TEXT,
    rationale     TEXT,
    raw_refs      TEXT NOT NULL,
    session_id    TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (artifact_id, seq)
);
CREATE INDEX IF NOT EXISTS reasoning_run ON reasoning (run_id, stage);
CREATE INDEX IF NOT EXISTS reasoning_symbol ON reasoning (symbol, cycle_date);
"""

COLUMNS = (
    "artifact_id",
    "seq",
    "run_id",
    "cycle_date",
    "stage",
    "seat",
    "model",
    "outcome",
    "subject",
    "symbol",
    "action",
    "codes",
    "confidence",
    "evidence_refs",
    "note",
    "rationale",
    "raw_refs",
    "session_id",
    "created_at",
)


_NON_SYMBOL_SUBJECTS = frozenset({"book", "kill_switch", "cycle"})


@dataclass(frozen=True, slots=True)
class _Entry:
    subject: str
    action: str
    codes: tuple[str, ...] = ()
    confidence: str | None = None
    evidence_refs: tuple[str, ...] = ()
    note: str | None = None
    rationale: str | None = None


def intent_symbols(inputs: Iterable[StoredArtifact]) -> dict[str, str]:
    """intent_id -> symbol, from an artifact's order_plan or approved_list inputs."""

    out: dict[str, str] = {}
    for art in inputs:
        p = art.payload
        if art.envelope.artifact_type is ArtifactType.ORDER_PLAN:
            out |= {i["intent_id"]: i["symbol"] for i in p["intents"]}
        elif art.envelope.artifact_type is ArtifactType.APPROVED_LIST:
            out |= {o["order"]["intent_id"]: o["order"]["symbol"] for o in p["orders"]}
    return out


_SYMBOL_SUBJECTS = frozenset(
    {ArtifactType.RESEARCHER_REVIEW, ArtifactType.PM_DECISION, ArtifactType.APPROVED_LIST}
)

#: Transcript event type whose free text is projected into the ledger. Kept as a
#: literal so this module stays independent of ``foundry.cloud``.
_AGENT_MESSAGE_TYPE = "agent.message"


def _message_text(event: Mapping[str, Any]) -> str:
    """Join the text blocks of an ``agent.message`` event into one string."""

    blocks = event.get("content") or ()
    parts = [
        b.get("text", "") for b in blocks if isinstance(b, Mapping) and b.get("type") == "text"
    ]
    return "\n".join(parts)


def rows_for(
    artifact: StoredArtifact,
    symbols: Mapping[str, str] | None = None,
    *,
    transcript_events: Iterable[Mapping[str, Any]] | None = None,
) -> list[tuple[Any, ...]]:
    """Ledger rows for one stored artifact. Records other than the gate yield none.

    ``symbols`` maps intent IDs to symbols for the auditor and executor, whose
    payloads key on intent IDs. Build it with ``intent_symbols``.

    ``transcript_events`` is the archived session history (decoded JSONL). When
    given, each ``agent.message`` event adds one ``cycle`` / ``agent_message``
    row carrying the message text, so the dashboard shows what the agent said
    outside its submit call. Reading the transcript file is the caller's job.
    """

    symbols = symbols or {}

    entries = _entries(artifact.envelope.artifact_type, artifact.payload)
    for event in transcript_events or ():
        if event.get("type") == _AGENT_MESSAGE_TYPE:
            entries.append(
                _Entry(subject="cycle", action="agent_message", rationale=_message_text(event))
            )
    env = artifact.envelope
    call = env.agent_call
    out = []
    for seq, e in enumerate(entries):
        if e.subject in _NON_SYMBOL_SUBJECTS:
            symbol = None
        elif env.artifact_type in _SYMBOL_SUBJECTS:
            symbol = e.subject
        else:
            symbol = symbols.get(e.subject)
        out.append(
            (
                env.artifact_id,
                seq,
                env.run_id,
                env.cycle_date.isoformat(),
                env.stage.value,
                env.producer.value,
                call.model if call else None,
                call.outcome.value if call else None,
                e.subject,
                symbol,
                e.action,
                json.dumps(list(e.codes)),
                e.confidence,
                json.dumps(list(e.evidence_refs)),
                e.note,
                e.rationale,
                json.dumps(list(call.raw_refs) if call else []),
                call.session_id if call else None,
                env.created_at.isoformat(),
            )
        )
    return out


def decode_row(row: dict[str, Any]) -> dict[str, Any]:
    """Turn a stored row's JSON columns back into lists, for API and dashboard use."""

    out = dict(row)
    for key in ("codes", "evidence_refs", "raw_refs"):
        out[key] = json.loads(out[key])
    return out


def _entries(artifact_type: ArtifactType, p: dict[str, Any]) -> list[_Entry]:
    entries: list[_Entry] = []

    if artifact_type is ArtifactType.RESEARCHER_REVIEW:
        for d in p["decisions"]:
            entries.append(
                _Entry(
                    subject=d["symbol"],
                    action=d["decision"],
                    codes=tuple(d.get("veto_codes", ())),
                    confidence=d.get("confidence"),
                    evidence_refs=tuple(d.get("evidence_refs", ())),
                    note=d.get("note"),
                    rationale=d.get("rationale"),
                )
            )

    elif artifact_type is ArtifactType.PM_DECISION:
        for r in p.get("veto_rulings", ()):
            code = r.get("override_code")
            entries.append(
                _Entry(
                    subject=r["symbol"],
                    action=f"veto_{r['ruling']}",
                    codes=(code,) if code else (),
                    note=r.get("note"),
                    rationale=r.get("rationale"),
                )
            )
        if p.get("pause"):
            action, codes = "pause", (p["pause_code"],)
        else:
            action, codes = f"gross_scale_{p['gross_scale']:g}", ()
        entries.append(
            _Entry(
                subject="book",
                action=action,
                codes=codes,
                note=p.get("note"),
                rationale=p.get("rationale"),
            )
        )

    elif artifact_type is ArtifactType.RISK_REVIEW:
        for v in p["verdicts"]:
            action = v["verdict"]
            if action == "shrink":
                action = f"shrink_to_{v['shrink_qty']}"
            entries.append(
                _Entry(
                    subject=v["intent_id"],
                    action=action,
                    codes=tuple(v.get("audit_codes", ())),
                    note=v.get("note"),
                    rationale=v.get("rationale"),
                )
            )
        if p.get("activate_kill_switch"):
            entries.append(
                _Entry(
                    subject="kill_switch",
                    action="activate",
                    codes=(p["kill_code"],),
                    note=p.get("kill_note"),
                    rationale=p.get("kill_rationale"),
                )
            )

    elif artifact_type is ArtifactType.EXECUTION_REPORT:
        for r in p["results"]:
            entries.append(
                _Entry(
                    subject=r["intent_id"],
                    action=r["status"],
                    note=r.get("broker_message") or r.get("note"),
                )
            )

    elif artifact_type is ArtifactType.APPROVED_LIST:
        for b in p.get("blocked", ()):
            entries.append(
                _Entry(
                    subject=b["symbol"],
                    action="blocked",
                    codes=(b["reason"],),
                    note=b["intent_id"],
                    rationale=b.get("detail") or None,
                )
            )

    summary = p.get("summary")
    if summary:
        entries.append(_Entry(subject="cycle", action="summary", rationale=summary))
    return entries


__all__ = ["COLUMNS", "SCHEMA", "decode_row", "intent_symbols", "rows_for"]
