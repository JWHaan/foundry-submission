"""Per-seat Qoder configuration (CLOUD_AGENTS.md section 3, table in section 4).

A ``SeatSpec`` is the static definition of one agent seat: which pinned Agent
version answers, in which environment, with which vaults and submit tool, and
how long the orchestrator waits before it cancels and defaults. Real agent,
environment and vault IDs come from a deploy-time registry (``registry.json``);
nothing here is a secret.
"""

from __future__ import annotations

from dataclasses import dataclass

from foundry.artifacts.types import ArtifactType
from foundry.artifacts.validate import AGENT_ARTIFACT_TYPES


@dataclass(frozen=True, slots=True, kw_only=True)
class SeatSpec:
    seat: str
    artifact_type: ArtifactType
    agent_id: str
    agent_version: int
    environment_id: str
    vault_ids: tuple[str, ...] = ()
    submit_tool: str = ""
    prompt_version: str
    model: str
    deadline_s: float

    def __post_init__(self) -> None:
        if self.artifact_type not in AGENT_ARTIFACT_TYPES:
            raise ValueError(f"{self.artifact_type} is not an agent contract")
        if not self.submit_tool:
            object.__setattr__(self, "submit_tool", f"submit_{self.artifact_type.value}")


__all__ = ["SeatSpec"]
