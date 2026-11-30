"""Closed two-dimensional stop taxonomy: *where* the cycle failed x *what* failed.

Every ``except`` path in the cycle runner renders one of these instead of a
catch-all string. The 20 Nov 2026 incident showed why: a contract error raised
while the confirm gate was being rebuilt inside S8 was flattened to
``recon_break``, which reads as a broker/ledger mismatch and nearly suspended
the strategy for a problem reconciliation never even saw.

``StopReason.code`` is the stable rendering, ``S8::GATE_BUILD``. ``StopStage``
values are the durable stage names (``S1``..``S8`` plus ``GUARD``/``WAIT_OPEN``);
``FailureClass`` is a deliberately small, closed vocabulary:

- ``CONTRACT_VALIDATION`` — an approved order or intent failed the order
  contract (symbol, remark, side/type, quantity or price).
- ``DATA_QUALITY`` — prepared data, quotes, durable artifacts or live state
  could not be trusted.
- ``SEAT_OUTPUT`` — a cloud seat produced output the harness cannot use
  (malformed artifact, occupied slot, API error).
- ``BROKER_IO`` — broker reads/account checks failed.
- ``LIMITER`` — the submission limiter denied a placement.
- ``GATE_BUILD`` — constructing the confirm gate itself failed (bad prices,
  bad contract, execution-store binding).
- ``RECON_DISCREPANCY`` — a genuine broker/ledger mismatch; keeps the legacy
  ``recon_break`` suspension semantics.
- ``INTERNAL`` — anything else; fail closed, always classified.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum

from pydantic import ValidationError

from foundry.artifacts.store import ArtifactConflictError, ArtifactIntegrityError
from foundry.artifacts.validate import MalformedArtifact
from foundry.broker.reader import AccountMismatchError, BrokerReadError
from foundry.cloud.api import QoderError
from foundry.core.errors import FoundryError, PersistenceError
from foundry.domain.errors import OrderPlanningError
from foundry.domain.symbol import SymbolNormalizationError
from foundry.ops.runtime import RuntimeStateError


class StopStage(StrEnum):
    """The durable stage names plus the two harness pseudo-stages."""

    GUARD = "GUARD"
    WAIT_OPEN = "WAIT_OPEN"
    S1 = "S1"
    S2 = "S2"
    S3 = "S3"
    S4 = "S4"
    S5 = "S5"
    S6 = "S6"
    S7 = "S7"
    S8 = "S8"
    EOD = "EOD"

    @classmethod
    def of(cls, stage: str) -> StopStage:
        """Map a durable stage name (``"s8"``/``"S8"``) onto the enum; never invents one."""

        return cls(stage.strip().upper())


class FailureClass(StrEnum):
    CONTRACT_VALIDATION = "CONTRACT_VALIDATION"
    DATA_QUALITY = "DATA_QUALITY"
    SEAT_OUTPUT = "SEAT_OUTPUT"
    BROKER_IO = "BROKER_IO"
    LIMITER = "LIMITER"
    GATE_BUILD = "GATE_BUILD"
    RECON_DISCREPANCY = "RECON_DISCREPANCY"
    INTERNAL = "INTERNAL"


@dataclass(frozen=True, slots=True, kw_only=True)
class StopReason:
    """One classified stop: the stage that failed and the class of failure."""

    stage: StopStage
    failure: FailureClass

    @property
    def code(self) -> str:
        return f"{self.stage.value}::{self.failure.value}"

    def as_json(self) -> dict[str, str]:
        return {
            "stage": self.stage.value,
            "failure": self.failure.value,
            "code": self.code,
        }


class GateBuildError(FoundryError):
    """Confirm-gate construction failed; classified ``GATE_BUILD``, never reconciliation."""


def failure_class(exc: BaseException) -> FailureClass:
    """Classify a non-``CycleStop`` exception by what failed. Never raises."""

    if isinstance(exc, GateBuildError):
        return FailureClass.GATE_BUILD
    if isinstance(exc, (SymbolNormalizationError, OrderPlanningError)):
        return FailureClass.CONTRACT_VALIDATION
    if isinstance(exc, (BrokerReadError, AccountMismatchError)):
        return FailureClass.BROKER_IO
    if isinstance(exc, (RuntimeStateError, ArtifactIntegrityError)):
        return FailureClass.DATA_QUALITY
    if isinstance(exc, (ArtifactConflictError, MalformedArtifact, ValidationError, QoderError)):
        return FailureClass.SEAT_OUTPUT
    if isinstance(exc, (PersistenceError, sqlite3.Error, OSError)):
        return FailureClass.INTERNAL
    return FailureClass.INTERNAL


__all__ = [
    "FailureClass",
    "GateBuildError",
    "StopReason",
    "StopStage",
    "failure_class",
]
