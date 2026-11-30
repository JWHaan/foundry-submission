from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import tempfile
import warnings
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from foundry.artifacts.contracts import AGENT_CONTRACTS
from foundry.artifacts.types import ArtifactType
from foundry.cloud.api import QoderError
from foundry.cloud.client import HttpQoderClient
from foundry.cloud.seats import SeatSpec
from foundry.core.ids import content_hash

SEATS = {
    "researcher": ("researcher_review", 1800, "moomoo-read"),
    "pm": ("pm_decision", 600, "moomoo-read"),
    "risk_auditor": ("risk_review", 600, "moomoo-read"),
    "executor": ("execution_report", 1800, "moomoo-trade"),
}
PAPER_WRITES = frozenset({"sim_trade_input_order", "sim_trade_cancel_order"})
ORDER_TOOLS = PAPER_WRITES | {
    "sim_trade_modify_order",
    "trading_order_place",
    "trading_order_replace",
    "trading_order_cancel",
    "trading_order_confirm",
    "crypto_account_create_order",
    "crypto_account_cancel_order",
    "crypto_account_modify_order",
}
READ_TOOLS = {
    "researcher": {
        "news_search",
        "quote_stock_quote",
        "quote_community_search",
        "quote_cur_kline",
        "quote_capital_flow",
        "quote_option_chain",
        "quote_option_volatility",
        "quote_short_interest",
        "quote_financials_earnings_price_history",
    },
    "pm": {"quote_stock_quote"},
    "risk_auditor": {
        "quote_stock_quote",
        "quote_capital_flow",
        "quote_option_chain",
        "quote_option_volatility",
    },
    "executor": {
        "sim_trade_cash_info",
        "sim_trade_position_list",
        "sim_trade_history_order_list",
        "sim_trade_max_buy_sell",
        "quote_stock_quote",
        "quote_order_book",
    },
}
MCP_SERVERS = [{"type": "url", "name": "moomoo", "url": "https://mcp.moomoo.com/mcp"}]
BUILTINS_DISABLED = {
    "type": "agent_toolset_20260401",
    "default_config": {"enabled": False, "permission_policy": {"type": "always_deny"}},
}


SEAT_METADATA = ("artifact_type", "deadline_s", "vault_role")


class SeatMetadataDriftWarning(UserWarning):
    """A registry pin's seat metadata differs from the local definition."""


class AgentAPI(Protocol):
    def list_models(self) -> list[dict[str, Any]]: ...
    def get_agent(self, agent_id: str) -> dict[str, Any]: ...
    def create_agent(
        self, definition: Mapping[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]: ...
    def update_agent(
        self, agent_id: str, version: int, definition: Mapping[str, Any]
    ) -> dict[str, Any]: ...


def load_definition(root: Path, seat: str) -> dict[str, Any]:
    if seat not in SEATS:
        raise ValueError(f"Unknown seat: {seat}")
    artifact, deadline, vault = SEATS[seat]
    directory = root / "agents" / seat
    config = json.loads((directory / "agent.json").read_text())
    if set(config) != {"artifact_type", "deadline_s", "vault_role", "agent"}:
        raise ValueError(f"{seat}: unexpected configuration fields")
    if (config["artifact_type"], config["deadline_s"], config["vault_role"]) != SEATS[seat]:
        raise ValueError(f"{seat}: artifact, deadline or vault role does not match its authority")
    agent = config["agent"]
    if set(agent) != {"name", "description", "model", "skills", "mcp_servers", "tools"}:
        raise ValueError(f"{seat}: unexpected agent fields")
    if agent["skills"] or agent["mcp_servers"] != MCP_SERVERS:
        raise ValueError(f"{seat}: only the Moomoo server and no skills are permitted")
    tools = agent["tools"]
    if len(tools) != 2 or tools[0] != BUILTINS_DISABLED:
        raise ValueError(f"{seat}: built-in tools must be disabled")
    mcp = tools[1]
    if (
        set(mcp) != {"type", "mcp_server_name", "permission_policy", "configs"}
        or mcp["type"] != "mcp_toolset"
        or mcp["mcp_server_name"] != "moomoo"
        or mcp["permission_policy"] != {"type": "always_deny"}
    ):
        raise ValueError(f"{seat}: MCP tools must default to deny")
    expected = {}
    for name in ORDER_TOOLS | READ_TOOLS[seat]:
        policy = "always_deny"
        if name in READ_TOOLS[seat]:
            policy = "always_allow"
        elif seat == "executor" and name in PAPER_WRITES:
            policy = "always_ask"
        expected[name] = {
            "name": name,
            "enabled": policy != "always_deny",
            "permission_policy": {"type": policy},
        }
    actual = {item["name"]: item for item in mcp["configs"]}
    if len(actual) != len(mcp["configs"]) or actual != expected:
        raise ValueError(f"{seat}: tool permissions do not match the seat allowlist")
    prompt = (directory / "system.md").read_text(encoding="utf-8")
    if not prompt.strip() or len(prompt) > 100000:
        raise ValueError(f"{seat}: missing or oversized system prompt")
    schema = json.loads((root / "schemas" / f"{artifact}.schema.json").read_text())
    if schema != AGENT_CONTRACTS[artifact].model_json_schema():
        raise ValueError(
            f"{seat}: committed schema differs from the contract; export schemas first"
        )
    agent["system"] = prompt
    agent["tools"].append(
        {
            "type": "custom",
            "name": f"submit_{artifact}",
            "description": "Submit the complete seat payload for validation. No envelope. "
            "Correct formatting once if the orchestrator returns a validation error.",
            "input_schema": schema,
        }
    )
    return {
        "seat": seat,
        "artifact_type": artifact,
        "deadline_s": deadline,
        "vault_role": vault,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "definition_sha256": content_hash(agent),
        "definition": agent,
    }


def _registry(root: Path) -> dict[str, Any]:
    data = json.loads((root / "agents" / "registry.json").read_text())
    if not isinstance(data, dict) or set(data) - SEATS.keys():
        raise ValueError("Invalid agent registry")
    ids = []
    for seat, entry in data.items():
        if (
            not re.fullmatch(r"agent_[A-Za-z0-9_-]+", entry["agent_id"])
            or type(entry["version"]) is not int
            or entry["version"] < 1
            or entry["seat"] != seat
            or entry["definition_sha256"] != content_hash(entry["definition"])
            or entry["prompt_sha256"]
            != hashlib.sha256(entry["definition"]["system"].encode("utf-8")).hexdigest()
        ):
            raise ValueError(f"Invalid registry pin for {seat}")
        ids.append(entry["agent_id"])
    if len(ids) != len(set(ids)):
        raise ValueError("Every seat must have a separate agent ID")
    return data


def _metadata_drift(
    entry: Mapping[str, Any], definition: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Seat metadata outside ``definition_sha256`` that the registry pin records differently."""

    drift = {
        name: {"registry": entry.get(name), "local": definition[name]}
        for name in SEAT_METADATA
        if entry.get(name) != definition[name]
    }
    if drift:
        fields = ", ".join(
            f"{name} (registry {v['registry']!r}, local {v['local']!r})"
            for name, v in drift.items()
        )
        warnings.warn(
            f"{definition['seat']}: registry metadata differs from the local definition: "
            f"{fields}; local values apply and the pin is refreshed only by a cloud deploy",
            SeatMetadataDriftWarning,
            stacklevel=3,
        )
    return drift


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_text(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as out:
        temporary = Path(out.name)
        try:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temporary, path)
            _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _atomic_json(path: Path, value: Any) -> None:
    _atomic_text(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


@contextmanager
def _deployment_lock(root: Path) -> Iterator[None]:
    # Lock the directory inode so atomic registry replacement cannot invalidate the lock.
    fd = os.open(root / "agents", os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _validate_models(definitions: Sequence[dict[str, Any]], api: AgentAPI) -> None:
    catalog = {item["id"]: item for item in api.list_models() if item.get("is_enabled")}
    for definition in definitions:
        model = definition["definition"]["model"]
        model = {"id": model} if isinstance(model, str) else model
        if set(model) - {"id", "effort", "context_window"} or model["id"] not in catalog:
            raise ValueError(f"Unavailable or invalid model: {model}")
        available = catalog[model["id"]]
        if "effort" in model and model["effort"] not in available.get("efforts", []):
            raise ValueError(f"Unsupported reasoning effort: {model}")
        if "context_window" in model and model["context_window"] not in available.get(
            "available_context_windows", []
        ):
            raise ValueError(f"Unsupported context window: {model}")


def _matches(remote: Mapping[str, Any], definition: Mapping[str, Any]) -> bool:
    for key, value in definition.items():
        actual = remote.get(key)
        if key == "model":
            actual = {"id": actual} if isinstance(actual, str) else actual
            value = {"id": value} if isinstance(value, str) else value
        if actual != value:
            return False
    return remote.get("archived_at") is None and remote.get("multiagent") is None


def _finish(root: Path, pending: dict[str, Any], remote: dict[str, Any]) -> dict[str, Any]:
    candidate = pending["candidate"]
    seat = candidate["seat"]
    previous = pending["previous"]
    if (
        not isinstance(remote.get("id"), str)
        or not re.fullmatch(r"agent_[A-Za-z0-9_-]+", remote["id"])
        or type(remote.get("version")) is not int
        or remote["version"] < 1
        or not _matches(remote, candidate["definition"])
        or remote.get("metadata", {}).get("foundry_deployment") != pending["deployment_id"]
        or (
            previous
            and (
                remote["id"] != previous["agent_id"] or remote["version"] != previous["version"] + 1
            )
        )
    ):
        raise ValueError(
            "Cloud response does not match the pending deployment; inspect before retry"
        )
    registry = _registry(root)
    if any(v["agent_id"] == remote["id"] for k, v in registry.items() if k != seat):
        raise ValueError("A cloud agent cannot be shared between seats")
    entry = {
        **candidate,
        "agent_id": remote["id"],
        "version": remote["version"],
        "deployed_at": pending["started_at"],
        "deployment_id": pending["deployment_id"],
    }
    current = registry.get(seat)
    if current != previous and current != entry:
        raise ValueError("Registry changed during deployment; inspect before retry")
    registry[seat] = entry
    _atomic_json(root / "agents" / "registry.json", registry)
    log = root / "AGENTS.md"
    marker = f"<!-- deployment:{pending['deployment_id']} -->"
    original_log = log.read_text(encoding="utf-8")
    if marker not in original_log:
        definition = candidate["definition"]
        mcp = definition["tools"][1]
        policies = ", ".join(
            f"{item['name']}={item['permission_policy']['type']}" for item in mcp["configs"]
        )
        audit_entry = (
            f"\n{marker}\n### {seat} — {entry['deployed_at']}\n\n"
            f"- Agent: `{entry['agent_id']}`, pinned version `{entry['version']}`.\n"
            f"- Prompt: `agents/{seat}/system.md`; SHA-256 `{entry['prompt_sha256']}`.\n"
            f"- Definition SHA-256: `{entry['definition_sha256']}`.\n"
            f"- Model: `{json.dumps(definition['model'], sort_keys=True)}`.\n"
            f"- MCP: `https://mcp.moomoo.com/mcp`; default deny; {policies}.\n"
            "- Built-ins disabled; skills none; "
            f"submit tool `submit_{entry['artifact_type']}`.\n"
        )
        _atomic_text(log, original_log + audit_entry)
    else:
        _sync_directory(log.parent)
    (root / "agents" / "deployment.pending.json").unlink()
    _sync_directory(root / "agents")
    return entry


def deploy_agents(root: Path, api: AgentAPI, seats: Sequence[str]) -> dict[str, Any]:
    with _deployment_lock(root):
        pending_path = root / "agents" / "deployment.pending.json"
        if pending_path.exists():
            raise ValueError(
                "Unresolved deployment: inspect cloud state and use --recover-agent-id"
            )
        if not (root / "AGENTS.md").is_file():
            raise ValueError("AGENTS.md deployment log is missing")
        definitions = [load_definition(root, seat) for seat in dict.fromkeys(seats)]
        _validate_models(definitions, api)
        registry = _registry(root)
        for candidate in definitions:
            previous = registry.get(candidate["seat"])
            if previous:
                remote = api.get_agent(previous["agent_id"])
                if remote.get("version") != previous["version"] or not _matches(
                    remote, previous["definition"]
                ):
                    raise ValueError(f"{candidate['seat']}: cloud drift from registry pin")
        results = {}
        for candidate in definitions:
            seat = candidate["seat"]
            previous = registry.get(seat)
            if previous and previous["definition_sha256"] == candidate["definition_sha256"]:
                drift = _metadata_drift(previous, candidate)
                results[seat] = {**previous, "metadata_drift": drift} if drift else previous
                continue
            pending = {
                "candidate": candidate,
                "previous": previous,
                "deployment_id": uuid4().hex,
                "started_at": datetime.now(UTC).isoformat(),
            }
            _atomic_json(pending_path, pending)
            payload = {
                **candidate["definition"],
                "metadata": {
                    "project": "foundry",
                    "seat": seat,
                    "foundry_deployment": pending["deployment_id"],
                },
            }
            if previous:
                remote = api.update_agent(previous["agent_id"], previous["version"], payload)
            else:
                remote = api.create_agent(payload, idempotency_key=pending["deployment_id"])
            results[seat] = _finish(root, pending, remote)
            registry[seat] = results[seat]
        return results


def recover_deployment(root: Path, api: AgentAPI, agent_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"agent_[A-Za-z0-9_-]+", agent_id):
        raise ValueError("Invalid agent ID")
    with _deployment_lock(root):
        pending = json.loads((root / "agents" / "deployment.pending.json").read_text())
        return _finish(root, pending, api.get_agent(agent_id))


def load_seat_spec(
    root: Path, seat: str, *, environment_id: str, vault_ids: Mapping[str, str]
) -> SeatSpec:
    if (root / "agents" / "deployment.pending.json").exists():
        raise ValueError("Resolve the pending deployment before running seats")
    definition = load_definition(root, seat)
    entry = _registry(root).get(seat)
    if not entry or entry["definition_sha256"] != definition["definition_sha256"]:
        raise ValueError(f"{seat}: missing deployment or local definition changed; deploy first")
    _metadata_drift(entry, definition)
    if not environment_id or not vault_ids.get(definition["vault_role"]):
        raise ValueError("An environment and the seat's vault ID are required")
    read, trade = vault_ids.get("moomoo-read"), vault_ids.get("moomoo-trade")
    if read and trade and read == trade:
        raise ValueError("Read and trade vault IDs must be distinct")
    model = entry["definition"]["model"]
    return SeatSpec(
        seat=seat,
        artifact_type=ArtifactType(definition["artifact_type"]),
        agent_id=entry["agent_id"],
        agent_version=entry["version"],
        environment_id=environment_id,
        vault_ids=(vault_ids[definition["vault_role"]],),
        prompt_version=entry["prompt_sha256"],
        model=model if isinstance(model, str) else model["id"],
        deadline_s=definition["deadline_s"],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preview or deploy Foundry cloud agent definitions"
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--seat", choices=tuple(SEATS), action="append")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply", action="store_true", help="Create/update cloud agents; never run them"
    )
    mode.add_argument(
        "--recover-agent-id", help="Read and verify a pending write; no cloud mutation"
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    seats = args.seat or list(SEATS)
    try:
        if args.apply or args.recover_agent_id:
            with HttpQoderClient() as api:
                if args.recover_agent_id:
                    result = recover_deployment(root, api, args.recover_agent_id)
                else:
                    result = deploy_agents(root, api, seats)
        else:
            result = {seat: load_definition(root, seat) for seat in seats}
            try:
                pins = _registry(root)
            except (ValueError, OSError, KeyError, TypeError):
                pins = {}
            for seat, definition in result.items():
                pin = pins.get(seat)
                if pin and pin["definition_sha256"] == definition["definition_sha256"]:
                    drift = _metadata_drift(pin, definition)
                    if drift:
                        definition["metadata_drift"] = drift
        print(json.dumps(result, indent=2, sort_keys=True))
    except (ValueError, OSError, KeyError, QoderError) as exc:
        parser.exit(1, f"Deployment stopped: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
