"""Agent output ingestion: validate, retry once, default, stamp, store (section 6.2).

This is the only way agent output enters the store. The flow per seat:

1. Validate the first response (L1 to L3).
2. If malformed, save the raw text and send one retry containing only the
   validation errors. The retry gives the model no new information, so it
   cannot be used to get a different decision; it can only fix the format.
3. If still malformed, or the session never answered, store the seat's safe
   default with ``outcome = defaulted`` and continue the run.

A valid artifact is stored as-is, whatever it says (for example, a Researcher
review with more vetoes than the cap). Degraded handling is decided by the
cycle harness, not here.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pydantic import BaseModel

from foundry.artifacts.contracts import SUMMARY_MAX
from foundry.artifacts.defaults import default_from_context
from foundry.artifacts.envelope import AgentCall, InputRef, RunStamp, StoredArtifact
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType, Outcome
from foundry.artifacts.validate import (
    MalformedArtifact,
    RawOutput,
    ValidationContext,
    parse_agent_output,
)

#: Called with the validation errors from attempt 1. Returns the agent's second
#: response, or ``None`` if the session did not answer.
RetryFn = Callable[[tuple[str, ...]], RawOutput | None]

RETRY_INSTRUCTION = (
    "Your previous output failed validation. Fix only the format and coverage problems "
    "listed below. Do not change any decision that was valid. Return JSON only."
)

_SCOPE_RETRY_INSTRUCTION = (
    "Every scope symbol must appear exactly once. For every symbol listed as "
    'missing, emit a bare decision {"symbol": "<SYM>", "decision": "keep"} '
    "with no other fields — a bare keep is a valid format-only correction "
    "for an unreviewed name, not a judgment change."
)


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentMeta:
    """Who answered. Token and cost figures are session totals across attempts."""

    agent_id: str
    prompt_version: str
    model: str
    session_id: str
    context_pack_sha256: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_credits: float | None = None
    transcript_ref: str | None = None
    transcript_sha256: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class IngestResult:
    artifact: StoredArtifact
    model: BaseModel
    outcome: Outcome
    attempts: int
    errors: tuple[str, ...] = ()


def retry_prompt(errors: tuple[str, ...], *, scope: tuple[str, ...] = ()) -> str:
    """The exact retry message the harness sends: the errors, plus the scope
    and the stub-keep recovery path when the seat has a scope to cover."""

    out = RETRY_INSTRUCTION + "\n" + "\n".join(f"- {e}" for e in errors)
    if scope:
        out += "\nThe required scope is: " + ", ".join(scope) + ". " + _SCOPE_RETRY_INSTRUCTION
    return out


def ingest_agent_output(
    store: ArtifactStore,
    artifact_type: ArtifactType,
    first: RawOutput | None,
    *,
    ctx: ValidationContext,
    run: RunStamp,
    meta: AgentMeta,
    inputs: tuple[InputRef, ...] = (),
    retry: RetryFn | None = None,
) -> IngestResult:
    errors: tuple[str, ...] = ("session returned no output",)
    raw_refs: list[str] = []
    attempts = 0
    responses = [first] if first is not None else []

    def store_as(model: BaseModel, outcome: Outcome) -> IngestResult:
        return _store(
            store,
            artifact_type,
            model,
            run=run,
            meta=meta,
            inputs=inputs,
            attempts=max(attempts, 1),
            outcome=outcome,
            raw_refs=tuple(raw_refs),
            errors=errors if outcome is Outcome.DEFAULTED else (),
        )

    while responses:
        raw = responses.pop()
        attempts += 1
        valid = Outcome.VALID if attempts == 1 else Outcome.VALID_AFTER_RETRY
        # Every response is kept verbatim, valid or not: it is the agent's own words.
        raw_refs.append(store.write_raw(run, artifact_type, attempts, _as_text(raw)))
        try:
            model = parse_agent_output(artifact_type, raw, ctx)
        except MalformedArtifact as bad:
            errors = bad.errors
            if attempts == 1 and retry is not None:
                second = retry(errors)
                if second is not None:
                    responses.append(second)
                else:
                    errors = (*errors, "retry: session returned no output")
            continue
        return store_as(model, valid)

    default = default_from_context(artifact_type, ctx)
    reason = f"Safe default applied after {attempts} attempt(s). Validation errors: " + "; ".join(
        errors
    )
    default = default.model_copy(update={"summary": reason[:SUMMARY_MAX]})
    return store_as(default, Outcome.DEFAULTED)


def _store(
    store: ArtifactStore,
    artifact_type: ArtifactType,
    model: BaseModel,
    *,
    run: RunStamp,
    meta: AgentMeta,
    inputs: tuple[InputRef, ...],
    attempts: int,
    outcome: Outcome,
    raw_refs: tuple[str, ...],
    errors: tuple[str, ...],
) -> IngestResult:
    call = AgentCall(
        agent_id=meta.agent_id,
        prompt_version=meta.prompt_version,
        model=meta.model,
        session_id=meta.session_id,
        context_pack_sha256=meta.context_pack_sha256,
        tokens_in=meta.tokens_in,
        tokens_out=meta.tokens_out,
        cost_credits=meta.cost_credits,
        attempts=attempts,
        outcome=outcome,
        raw_refs=raw_refs,
        transcript_ref=meta.transcript_ref,
        transcript_sha256=meta.transcript_sha256,
    )
    artifact = store.put_model(artifact_type, model, run=run, inputs=inputs, agent_call=call)
    return IngestResult(
        artifact=artifact,
        model=model,
        outcome=outcome,
        attempts=attempts,
        errors=errors,
    )


def _as_text(raw: RawOutput) -> str:
    if isinstance(raw, Mapping):
        return json.dumps(dict(raw), sort_keys=True, default=str)
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


__all__ = [
    "RETRY_INSTRUCTION",
    "AgentMeta",
    "IngestResult",
    "RetryFn",
    "ingest_agent_output",
    "retry_prompt",
]
