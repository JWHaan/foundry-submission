"""Agent output validation: two layers, one outcome (ARTIFACTS.md section 6).

L1 Schema       JSON parses; the contract model accepts it.
L2 Referential  the payload covers exactly the keys it was given (symbols,
                vetoes, intent IDs), cites only evidence in its pack, and
                shrinks only below the planned quantity.

L1 or L2 failure raises ``MalformedArtifact``: the agent misread its input or
broke the format. The harness retries once, then applies the seat's default.

There is no policy layer here. A valid artifact is always stored as-is; how
many vetoes a Researcher reported, or how a degraded seat is handled, is decided
by the cycle harness from durable seat health (``foundry.ops.policy``).

Per-order limits (position cap, $10k max order, 150 submissions per session,
buying power) are not checked here. They need ledger and live context and
belong to the RiskEngine and rate limiter at S6.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError

from foundry.artifacts.contracts import (
    AGENT_CONTRACTS,
    ExecutionReport,
    PmDecision,
    ResearcherReview,
    RiskReview,
)
from foundry.artifacts.pack import ContextPackIndex
from foundry.artifacts.types import ArtifactType, Verdict

AGENT_ARTIFACT_TYPES = frozenset(ArtifactType(t) for t in AGENT_CONTRACTS)

#: Raw agent output as it arrives from a session: JSON text, bytes, or a dict.
RawOutput = str | bytes | Mapping[str, Any]


class MalformedArtifact(Exception):
    """L1/L2 failure. Retry once with ``errors``, then apply the safe default."""

    def __init__(self, artifact_type: ArtifactType, errors: tuple[str, ...]) -> None:
        super().__init__(f"{artifact_type}: " + "; ".join(errors))
        self.artifact_type = artifact_type
        self.errors = errors


@dataclass(frozen=True, slots=True, kw_only=True)
class ValidationContext:
    """What the harness handed the seat. L2 checks the output against it.

    Each seat uses one field:

    - researcher: ``scope`` (symbols to review) and ``pack``
    - pm: ``researcher_vetoes`` (the veto set the PM must rule on)
    - risk auditor: ``planned_qty`` (intent_id -> absolute planned quantity)
    - executor: ``approved_intent_ids``
    """

    scope: tuple[str, ...] = ()
    pack: ContextPackIndex | None = None
    researcher_vetoes: tuple[str, ...] = ()
    planned_qty: Mapping[str, float] = field(default_factory=dict)
    approved_intent_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "planned_qty", MappingProxyType(dict(self.planned_qty)))


def parse_agent_output(
    artifact_type: ArtifactType, raw: RawOutput, ctx: ValidationContext
) -> BaseModel:
    """Run L1 and L2. Returns the typed model or raises.

    Raises ``MalformedArtifact``. Raises ``ValueError`` only
    for harness mistakes (unknown type, missing pack), which are not the
    agent's fault and must not be absorbed by a default.
    """

    model_cls = AGENT_CONTRACTS.get(artifact_type.value)
    if model_cls is None:
        raise ValueError(f"{artifact_type} is not an agent contract")
    if artifact_type is ArtifactType.RESEARCHER_REVIEW and ctx.pack is None:
        raise ValueError("researcher validation needs the context pack index")

    payload = _decode(artifact_type, raw)
    if artifact_type is ArtifactType.RESEARCHER_REVIEW:
        payload = fill_unreviewed_keeps(payload, ctx.scope)
    try:
        model = model_cls.model_validate(payload)
    except ValidationError as exc:
        raise MalformedArtifact(artifact_type, _format_errors(exc)) from None

    errors = _referential_errors(artifact_type, model, ctx)
    if errors:
        raise MalformedArtifact(artifact_type, tuple(errors))
    return model


def fill_unreviewed_keeps(payload: Any, scope: tuple[str, ...]) -> Any:
    """Code completes Researcher coverage: an unmentioned scope name is a bare keep.

    The seat reports its vetoes and the names it actually investigated; every other
    scope name is a keep with no review, exactly what the prompt used to make the agent
    write out ~80 times. Requiring the agent to restate the whole scope defaulted the
    11-23 review when it lost names on resubmission. Symbols outside the scope, and
    malformed payloads, are left for the normal validators to reject.
    """

    if not isinstance(payload, dict) or not isinstance(payload.get("decisions"), list):
        return payload
    named = {d.get("symbol") for d in payload["decisions"] if isinstance(d, dict)}
    missing = [s for s in scope if s not in named]
    if not missing:
        return payload
    filled = dict(payload)
    keeps = ({"symbol": s, "decision": "keep"} for s in missing)
    filled["decisions"] = [*payload["decisions"], *keeps]
    return filled


# --------------------------------------------------------------------- L1


def _decode(artifact_type: ArtifactType, raw: RawOutput) -> Any:
    if isinstance(raw, Mapping):
        return dict(raw)
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise MalformedArtifact(
            artifact_type, (f"output is not valid JSON: {exc.msg} at char {exc.pos}",)
        ) from None


def _format_errors(exc: ValidationError) -> tuple[str, ...]:
    out = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err["loc"]) or "<root>"
        out.append(f"{loc}: {err['msg']}")
    return tuple(out)


# --------------------------------------------------------------------- L2


def _set_errors(label: str, got: list[str], expected: tuple[str, ...]) -> list[str]:
    errors = []
    missing = sorted(set(expected) - set(got))
    extra = sorted(set(got) - set(expected))
    if missing:
        errors.append(f"{label}: missing {missing}")
    if extra:
        errors.append(f"{label}: not in input {extra}")
    return errors


def _referential_errors(
    artifact_type: ArtifactType, model: BaseModel, ctx: ValidationContext
) -> list[str]:
    if isinstance(model, ResearcherReview):
        return _researcher_errors(model, ctx)
    if isinstance(model, PmDecision):
        return _set_errors(
            "veto_rulings", [r.symbol for r in model.veto_rulings], ctx.researcher_vetoes
        )
    if isinstance(model, RiskReview):
        return _auditor_errors(model, ctx)
    if isinstance(model, ExecutionReport):
        return _set_errors("results", [r.intent_id for r in model.results], ctx.approved_intent_ids)
    raise ValueError(f"no referential rules for {artifact_type}")


def _researcher_errors(model: ResearcherReview, ctx: ValidationContext) -> list[str]:
    assert ctx.pack is not None  # checked before parsing
    errors = _set_errors("decisions", [d.symbol for d in model.decisions], ctx.scope)
    for d in model.decisions:
        for ref in d.evidence_refs:
            item = ctx.pack.get(ref)
            if item is None:
                errors.append(f"decisions[{d.symbol}]: evidence_ref {ref!r} is not in the pack")
            elif item.symbol is None:
                errors.append(f"decisions[{d.symbol}]: evidence_ref {ref!r} has no symbol binding")
            elif item.symbol != d.symbol:
                errors.append(
                    f"decisions[{d.symbol}]: evidence_ref {ref!r} belongs to {item.symbol}"
                )
    return errors


def _auditor_errors(model: RiskReview, ctx: ValidationContext) -> list[str]:
    errors = _set_errors("verdicts", [v.intent_id for v in model.verdicts], tuple(ctx.planned_qty))
    for v in model.verdicts:
        if v.verdict is not Verdict.SHRINK or v.intent_id not in ctx.planned_qty:
            continue
        planned = ctx.planned_qty[v.intent_id]
        if v.shrink_qty is not None and v.shrink_qty >= planned:
            errors.append(
                f"verdicts[{v.intent_id}]: shrink_qty {v.shrink_qty} must be below "
                f"planned qty {planned:g}"
            )
    return errors


__all__ = [
    "AGENT_ARTIFACT_TYPES",
    "MalformedArtifact",
    "RawOutput",
    "ValidationContext",
    "parse_agent_output",
]
