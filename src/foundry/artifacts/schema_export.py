"""JSON Schema export (ARTIFACTS.md section 11).

Every agent contract exports a JSON Schema so the Qoder session can be given
an explicit output spec — and so the same schema can drive constrained
decoding or a reusable agent template. Deterministic records are excluded:
they are code-produced and already typed by ``domain/`` dataclasses.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from foundry.artifacts.contracts import AGENT_CONTRACTS
from foundry.artifacts.envelope import Envelope


def agent_schemas() -> dict[str, dict[str, Any]]:
    """artifact_type -> JSON Schema for each agent-written contract."""

    return {name: model.model_json_schema() for name, model in AGENT_CONTRACTS.items()}


def envelope_schema() -> dict[str, Any]:
    return Envelope.model_json_schema()


def write_schemas(out_dir: Path | str) -> list[Path]:
    """Write one ``<name>.schema.json`` per contract plus ``envelope.schema.json``."""

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, schema in agent_schemas().items():
        path = out / f"{name}.schema.json"
        path.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
        written.append(path)
    env_path = out / "envelope.schema.json"
    env_path.write_text(json.dumps(envelope_schema(), indent=2, sort_keys=True) + "\n")
    written.append(env_path)
    return written


__all__ = ["agent_schemas", "envelope_schema", "write_schemas"]
