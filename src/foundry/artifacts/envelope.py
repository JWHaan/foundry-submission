"""Artifact envelope: the stamp every artifact carries (ARTIFACTS.md section 4).

The agent produces only the ``payload``. The Mac harness builds the envelope at
ingestion time, so an agent cannot forge ``strategy_hash``, ``inputs`` or
``data_cutoff``. Hashing reuses ``foundry.core.ids`` — sorted keys, tight
separators — there is exactly one hashing scheme.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from foundry.artifacts.types import ARTIFACT_SPEC, ArtifactType, Outcome, Producer, Stage
from foundry.core.ids import content_hash, new_id

SCHEMA_VERSION = 1


class InputRef(BaseModel):
    """One upstream artifact this stage consumed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_type: ArtifactType
    artifact_id: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)


class AgentCall(BaseModel):
    """Per-call provenance and cost record. Null for code-produced records."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_id: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    model: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    context_pack_sha256: str = Field(min_length=64, max_length=64)
    tokens_in: int | None = Field(default=None, ge=0)
    tokens_out: int | None = Field(default=None, ge=0)
    cost_credits: float | None = Field(default=None, ge=0)
    attempts: int = Field(ge=1, le=2)
    outcome: Outcome
    #: Every response the seat gave, verbatim, one path per attempt.
    raw_refs: tuple[str, ...] = ()
    #: The archived session transcript (JSONL) and the sha256 of its bytes.
    transcript_ref: str | None = Field(default=None, min_length=1)
    transcript_sha256: str | None = Field(default=None, min_length=64, max_length=64)

    @field_validator("transcript_sha256")
    @classmethod
    def _hex(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                int(value, 16)
            except ValueError:
                raise ValueError("transcript_sha256 must be 64 hex characters") from None
        return value


class Envelope(BaseModel):
    """The stamp half of a stored artifact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_id: str = Field(min_length=1)
    artifact_type: ArtifactType
    schema_version: int = Field(default=SCHEMA_VERSION, ge=1)
    run_id: str = Field(min_length=1)
    cycle_date: date
    stage: Stage
    producer: Producer
    strategy_id: str = Field(min_length=1)
    strategy_hash: str = Field(min_length=64, max_length=64)
    data_cutoff: date
    inputs: tuple[InputRef, ...] = ()
    payload_sha256: str = Field(min_length=64, max_length=64)
    created_at: datetime
    agent_call: AgentCall | None = None

    @field_validator("created_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value


class StoredArtifact(BaseModel):
    """On-disk shape: ``{"envelope": {...}, "payload": {...}}``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    envelope: Envelope
    payload: dict[str, Any]


class RunStamp(BaseModel):
    """Run-level facts the harness stamps onto every artifact. Never agent-written."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(min_length=1)
    cycle_date: date
    strategy_id: str = Field(min_length=1)
    strategy_hash: str = Field(min_length=64, max_length=64)
    data_cutoff: date

    @classmethod
    def new(
        cls, *, cycle_date: date, strategy_id: str, strategy_hash: str, data_cutoff: date
    ) -> RunStamp:
        return cls(
            run_id=new_id("run"),
            cycle_date=cycle_date,
            strategy_id=strategy_id,
            strategy_hash=strategy_hash,
            data_cutoff=data_cutoff,
        )


def artifact_id_for(
    *, run_id: str, artifact_type: ArtifactType, stage: Stage, payload_sha256: str
) -> str:
    """Deterministic ID scoped to the run.

    The run is part of the ID: the same payload on two days (an all-``keep``
    review of an unchanged held book, say) must be two artifacts, not a
    write conflict.
    """

    digest = content_hash(
        {
            "run_id": run_id,
            "artifact_type": artifact_type.value,
            "payload_sha256": payload_sha256,
        }
    )
    return f"art_{digest[:24]}_{stage.value.lower()}"


def payload_sha256_of(payload_json: dict[str, Any]) -> str:
    return content_hash(payload_json)


def envelope_sha256_of(envelope: Envelope) -> str:
    return content_hash(envelope.model_dump(mode="json"))


def ref_to(artifact: StoredArtifact) -> InputRef:
    """InputRef pointing at a stored artifact, for the next stage's ``inputs``."""

    env = artifact.envelope
    return InputRef(
        artifact_type=env.artifact_type, artifact_id=env.artifact_id, sha256=env.payload_sha256
    )


def build_envelope(
    *,
    artifact_type: ArtifactType,
    payload_json: dict[str, Any],
    run: RunStamp,
    inputs: tuple[InputRef, ...] = (),
    agent_call: AgentCall | None = None,
    created_at: datetime | None = None,
    schema_version: int = SCHEMA_VERSION,
) -> Envelope:
    """Stamp an envelope around an already-JSON payload.

    ``payload_json`` must be the canonical JSON-ready dict (Pydantic
    ``mode="json"`` output). Stage and producer come from ``ARTIFACT_SPEC``,
    so they cannot disagree with the artifact type.
    """

    stage, producer = ARTIFACT_SPEC[artifact_type]
    payload_hash = payload_sha256_of(payload_json)
    return Envelope(
        artifact_id=artifact_id_for(
            run_id=run.run_id,
            artifact_type=artifact_type,
            stage=stage,
            payload_sha256=payload_hash,
        ),
        artifact_type=artifact_type,
        schema_version=schema_version,
        run_id=run.run_id,
        cycle_date=run.cycle_date,
        stage=stage,
        producer=producer,
        strategy_id=run.strategy_id,
        strategy_hash=run.strategy_hash,
        data_cutoff=run.data_cutoff,
        inputs=inputs,
        payload_sha256=payload_hash,
        created_at=created_at or datetime.now(UTC),
        agent_call=agent_call,
    )


def payload_json_of(model: Any) -> dict[str, Any]:
    """Normalise a payload to its canonical JSON-ready dict.

    Accepts a Pydantic model (``model_dump(mode="json")``) or a plain dict
    (returned as-is; callers must already have JSON-safe content).
    """

    if isinstance(model, BaseModel):
        return model.model_dump(mode="json")
    if isinstance(model, dict):
        return model
    raise TypeError(f"cannot serialise payload of type {type(model).__name__}")
