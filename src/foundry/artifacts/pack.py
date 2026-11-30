"""Context-pack index (ARTIFACTS.md section 8.2).

The context pack is an *input* to agents, not an artifact. This module defines
the index only; the builder is the next layer. Two rules matter now:

- every evidence ref an agent cites must resolve to an item in the pack with
  an explicit binding to the decision's symbol;
- no item may be timestamped after the pack was built (``built_at``).

The cutoff is ``built_at``, not the run's bar ``data_cutoff``. The bar cutoff
is the last completed session, but the Researcher's most useful evidence is
overnight news from the run day itself. Using the bar cutoff would reject it.
The no-look-ahead rule for agents is "nothing after the moment the pack was
assembled", which is what the harness can actually guarantee.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _require_aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


class EvidenceItem(BaseModel):
    """One citable piece of evidence inside a context pack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    symbol: str | None = None
    source: str = Field(min_length=1)
    as_of: datetime

    @field_validator("as_of")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "as_of")


class ContextPackIndex(BaseModel):
    """What the harness knows about the pack an agent was shown."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pack_sha256: str = Field(min_length=64, max_length=64)
    built_at: datetime
    evidence: tuple[EvidenceItem, ...] = ()

    @field_validator("built_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "built_at")

    @model_validator(mode="after")
    def _no_future_evidence(self) -> ContextPackIndex:
        refs = [e.ref for e in self.evidence]
        if len(set(refs)) != len(refs):
            raise ValueError("evidence refs must be unique")
        for item in self.evidence:
            if item.as_of > self.built_at:
                raise ValueError(
                    f"evidence {item.ref} is timestamped {item.as_of.isoformat()}, "
                    f"after the pack was built at {self.built_at.isoformat()}"
                )
        return self

    def get(self, ref: str) -> EvidenceItem | None:
        return next((e for e in self.evidence if e.ref == ref), None)

    def known_refs(self) -> frozenset[str]:
        return frozenset(e.ref for e in self.evidence)


__all__ = ["ContextPackIndex", "EvidenceItem"]
