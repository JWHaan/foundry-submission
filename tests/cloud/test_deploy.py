from __future__ import annotations

import copy
import json
import shutil
import warnings
from pathlib import Path
from typing import Any

import httpx
import pytest

from foundry.artifacts.contracts import AGENT_CONTRACTS
from foundry.artifacts.types import (
    AuditCode,
    KillCode,
    OverrideCode,
    PauseCode,
    SubmitStatus,
    VetoCode,
)
from foundry.cloud import deploy
from foundry.cloud.api import QoderUnavailable, SessionBusy
from foundry.cloud.client import HttpQoderClient
from foundry.cloud.deploy import (
    ORDER_TOOLS,
    PAPER_WRITES,
    SEATS,
    SeatMetadataDriftWarning,
    deploy_agents,
    load_definition,
    load_seat_spec,
    main,
    recover_deployment,
)

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / "agents", tmp_path / "agents")
    shutil.copytree(ROOT / "schemas", tmp_path / "schemas")
    (tmp_path / "AGENTS.md").write_text("# Deployment log\n")
    (tmp_path / "agents" / "registry.json").write_text("{}\n")
    return tmp_path


class Cloud:
    def __init__(self) -> None:
        self.agents: dict[str, dict[str, Any]] = {}
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.timeout = False
        self.fail_seat: str | None = None
        self.models = [
            {"id": "fast", "is_enabled": True},
            {"id": "ultimate", "is_enabled": True, "efforts": ["high"]},
            {"id": "qmodel_latest", "is_enabled": True, "efforts": ["high"]},
        ]
        self.client = HttpQoderClient(
            "test-token", transport=httpx.MockTransport(self.handle), sleep=lambda _: None
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/cloud")[-1]
        if request.method == "GET":
            if path == "/models":
                return httpx.Response(200, json={"data": self.models, "has_more": False})
            return httpx.Response(200, json=self.agents[path.split("/")[-1]])
        assert path.startswith("/agents"), "Deployment must not create sessions or broker orders"
        body = json.loads(request.content)
        self.writes.append((path, body))
        if body["metadata"]["seat"] == self.fail_seat:
            return httpx.Response(503, json={"error": {"type": "api_error", "message": "down"}})
        if path == "/agents":
            assert request.headers["Idempotency-Key"] == body["metadata"]["foundry_deployment"]
            agent_id, version = f"agent_{len(self.agents) + 1}", 1
        else:
            agent_id = path.split("/")[-1]
            if body["version"] != self.agents[agent_id]["version"]:
                return httpx.Response(409, json={"error": {"type": "conflict_error"}})
            assert body["multiagent"] is None
            version = body.pop("version") + 1
        self.agents[agent_id] = {**body, "id": agent_id, "version": version, "archived_at": None}
        if self.timeout:
            raise httpx.ReadTimeout("unknown result", request=request)
        return httpx.Response(200, json=self.agents[agent_id])


@pytest.fixture
def cloud() -> Any:
    server = Cloud()
    yield server
    server.client.close()


@pytest.mark.parametrize("seat", SEATS)
def test_definition_schema_and_permissions(seat: str) -> None:
    definition = load_definition(ROOT, seat)
    agent = definition["definition"]
    submit = agent["tools"][-1]
    assert submit["input_schema"] == AGENT_CONTRACTS[SEATS[seat][0]].model_json_schema()
    assert submit["name"] == f"submit_{SEATS[seat][0]}"
    assert submit["name"] in agent["system"]
    assert "No " in agent["system"]
    policies = {item["name"]: item for item in agent["tools"][1]["configs"]}
    for name in ORDER_TOOLS:
        expected = "always_ask" if seat == "executor" and name in PAPER_WRITES else "always_deny"
        assert policies[name]["permission_policy"]["type"] == expected
    assert "vault_ids" not in agent and "environment_id" not in agent


@pytest.mark.parametrize(
    ("seat", "codes"),
    [
        ("researcher", VetoCode),
        ("pm", OverrideCode),
        ("pm", PauseCode),
        ("risk_auditor", AuditCode),
        ("risk_auditor", KillCode),
        ("executor", SubmitStatus),
    ],
)
def test_prompts_cover_closed_codes(seat: str, codes: Any) -> None:
    prompt = load_definition(ROOT, seat)["definition"]["system"]
    for code in codes:
        assert f"`{code.value}`" in prompt


def test_preview_is_offline_and_does_not_write(root: Path, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.delenv("QODER_ACCESS_TOKEN", raising=False)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert main(["--root", str(root)]) == 0
    assert set(json.loads(capsys.readouterr().out)) == set(SEATS)
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_create_all_pins_audit_and_noop(root: Path, cloud: Cloud) -> None:
    results = deploy_agents(root, cloud.client, list(SEATS))
    assert len(cloud.writes) == 4
    assert len({v["agent_id"] for v in results.values()}) == 4
    registry = json.loads((root / "agents" / "registry.json").read_text())
    assert registry == results
    assert all(v["version"] == 1 for v in results.values())
    assert not (root / "agents" / "deployment.pending.json").exists()
    log = (root / "AGENTS.md").read_text()
    for entry in results.values():
        assert entry["prompt_sha256"] in log
        assert entry["agent_id"] in log
        assert entry["deployed_at"] in log
    assert deploy_agents(root, cloud.client, list(SEATS)) == results
    assert len(cloud.writes) == 4
    assert (root / "AGENTS.md").read_text() == log


def test_update_preserves_id_and_uses_current_version(root: Path, cloud: Cloud) -> None:
    first = deploy_agents(root, cloud.client, ["pm"])["pm"]
    prompt = root / "agents" / "pm" / "system.md"
    prompt.write_text(prompt.read_text() + "\nBe concise.\n")
    second = deploy_agents(root, cloud.client, ["pm"])["pm"]
    assert second["agent_id"] == first["agent_id"]
    assert second["version"] == 2
    assert second["prompt_sha256"] != first["prompt_sha256"]
    assert len(cloud.writes) == 2


def test_drift_blocks_all_writes(root: Path, cloud: Cloud) -> None:
    pins = deploy_agents(root, cloud.client, ["pm"])
    cloud.agents[pins["pm"]["agent_id"]]["version"] = 2
    with pytest.raises(ValueError, match="drift"):
        deploy_agents(root, cloud.client, ["researcher", "pm"])
    assert len(cloud.writes) == 1


@pytest.mark.parametrize(
    "mutation", ["allow_trade", "new_tool", "builtin", "skill", "vault", "schema"]
)
def test_unsafe_or_stale_config_rejected_before_network(
    root: Path, cloud: Cloud, mutation: str
) -> None:
    path = root / "agents" / "researcher" / "agent.json"
    config = json.loads(path.read_text())
    if mutation == "allow_trade":
        config["agent"]["tools"][1]["configs"][-1]["permission_policy"]["type"] = "always_allow"
    elif mutation == "new_tool":
        config["agent"]["tools"][1]["configs"].append({"name": "unknown_tool"})
    elif mutation == "builtin":
        config["agent"]["tools"][0]["default_config"]["enabled"] = True
    elif mutation == "skill":
        config["agent"]["skills"] = [{"skill_id": "unreviewed", "type": "custom"}]
    elif mutation == "vault":
        config["vault_role"] = "moomoo-trade"
    else:
        (root / "schemas" / "researcher_review.schema.json").write_text("{}")
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        deploy_agents(root, cloud.client, ["researcher"])
    assert cloud.writes == []


@pytest.mark.parametrize("models", [[], [{"id": "ultimate", "is_enabled": True, "efforts": []}]])
def test_model_preflight(root: Path, cloud: Cloud, models: Any) -> None:
    cloud.models = models
    with pytest.raises(ValueError):
        deploy_agents(root, cloud.client, ["pm"])
    assert cloud.writes == []


def test_uncertain_create_is_not_replayed_and_can_be_recovered(root: Path, cloud: Cloud) -> None:
    cloud.timeout = True
    with pytest.raises(QoderUnavailable):
        deploy_agents(root, cloud.client, ["researcher"])
    assert len(cloud.writes) == 1
    assert json.loads((root / "agents" / "registry.json").read_text()) == {}
    with pytest.raises(ValueError, match="Unresolved"):
        deploy_agents(root, cloud.client, ["researcher"])
    pin = recover_deployment(root, cloud.client, "agent_1")
    assert pin["version"] == 1
    assert len(cloud.writes) == 1
    assert not (root / "agents" / "deployment.pending.json").exists()
    assert deploy_agents(root, cloud.client, ["researcher"])["researcher"] == pin


def test_recovery_rejects_wrong_agent(root: Path, cloud: Cloud) -> None:
    cloud.timeout = True
    with pytest.raises(QoderUnavailable):
        deploy_agents(root, cloud.client, ["researcher"])
    cloud.agents["agent_2"] = copy.deepcopy(cloud.agents["agent_1"])
    cloud.agents["agent_2"]["id"] = "agent_2"
    cloud.agents["agent_2"]["metadata"]["foundry_deployment"] = "unrelated"
    with pytest.raises(ValueError, match="pending deployment"):
        recover_deployment(root, cloud.client, "agent_2")
    assert (root / "agents" / "deployment.pending.json").exists()


def test_partial_success_keeps_prior_pins(root: Path, cloud: Cloud) -> None:
    cloud.fail_seat = "pm"
    with pytest.raises(QoderUnavailable):
        deploy_agents(root, cloud.client, ["researcher", "pm", "risk_auditor"])
    registry = json.loads((root / "agents" / "registry.json").read_text())
    assert set(registry) == {"researcher"}
    assert len(cloud.writes) == 2
    assert (
        json.loads((root / "agents" / "deployment.pending.json").read_text())["candidate"]["seat"]
        == "pm"
    )


def test_registry_to_seats_and_vault_isolation(root: Path, cloud: Cloud) -> None:
    deploy_agents(root, cloud.client, list(SEATS))
    vaults = {"moomoo-read": "vault_read", "moomoo-trade": "vault_trade"}
    for seat in SEATS:
        spec = load_seat_spec(root, seat, environment_id="env_test", vault_ids=vaults)
        assert spec.agent_version == 1
        assert spec.vault_ids == (vaults[SEATS[seat][2]],)
        assert spec.deadline_s == SEATS[seat][1]
        assert spec.submit_tool == f"submit_{SEATS[seat][0]}"
    with pytest.raises(ValueError, match="distinct"):
        load_seat_spec(
            root,
            "pm",
            environment_id="env_test",
            vault_ids={
                "moomoo-read": "vault_trade",
                "moomoo-trade": "vault_trade",
            },
        )
    with pytest.raises(ValueError, match="required"):
        load_seat_spec(root, "pm", environment_id="env_test", vault_ids={})


def test_unpinned_changed_or_pending_seat_cannot_run(root: Path, cloud: Cloud) -> None:
    kwargs = {"environment_id": "env_test", "vault_ids": {"moomoo-read": "vault_read"}}
    with pytest.raises(ValueError, match="missing deployment"):
        load_seat_spec(root, "pm", **kwargs)
    deploy_agents(root, cloud.client, ["pm"])
    prompt = root / "agents" / "pm" / "system.md"
    prompt.write_text(prompt.read_text() + "\nChanged.\n")
    with pytest.raises(ValueError, match="local definition changed"):
        load_seat_spec(root, "pm", **kwargs)
    (root / "agents" / "deployment.pending.json").write_text("{}")
    with pytest.raises(ValueError, match="pending deployment"):
        load_seat_spec(root, "pm", **kwargs)


def test_directory_sync_order(root: Path, cloud: Cloud, monkeypatch: Any) -> None:
    sync = deploy._sync_directory
    events = []

    def record(path: Path) -> None:
        events.append((path, len(cloud.writes)))
        sync(path)

    monkeypatch.setattr(deploy, "_sync_directory", record)
    deploy_agents(root, cloud.client, ["pm"])
    assert events == [(root / "agents", 0), (root / "agents", 1), (root, 1), (root / "agents", 1)]


def test_pending_journal_sync_failure_prevents_cloud_write(
    root: Path, cloud: Cloud, monkeypatch: Any
) -> None:
    def fail(path: Path) -> None:
        raise OSError("directory fsync failed")

    monkeypatch.setattr(deploy, "_sync_directory", fail)
    with pytest.raises(OSError, match="fsync"):
        deploy_agents(root, cloud.client, ["pm"])
    assert cloud.writes == []


@pytest.mark.parametrize("after_replace", [False, True])
def test_audit_write_failure_recovers_without_partial_entry_or_replay(
    root: Path, cloud: Cloud, monkeypatch: Any, after_replace: bool
) -> None:
    replace = deploy.os.replace
    log = root / "AGENTS.md"
    original = log.read_text()

    def interrupt(source: Path, destination: Path) -> None:
        if destination == log:
            if after_replace:
                replace(source, destination)
            raise OSError("interrupted audit write")
        replace(source, destination)

    monkeypatch.setattr(deploy.os, "replace", interrupt)
    with pytest.raises(OSError, match="audit"):
        deploy_agents(root, cloud.client, ["pm"])
    pending = json.loads((root / "agents" / "deployment.pending.json").read_text())
    marker = f"<!-- deployment:{pending['deployment_id']} -->"
    if after_replace:
        assert marker in log.read_text()
        assert pending["candidate"]["prompt_sha256"] in log.read_text()
    else:
        assert log.read_text() == original
    monkeypatch.setattr(deploy.os, "replace", replace)
    pin = recover_deployment(root, cloud.client, "agent_1")
    assert pin["version"] == 1
    assert log.read_text().count(marker) == 1
    assert pin["prompt_sha256"] in log.read_text()
    assert len(cloud.writes) == 1
    assert not (root / "agents" / "deployment.pending.json").exists()


def test_client_conflict_never_retries(cloud: Cloud) -> None:
    cloud.agents["agent_1"] = {"version": 3}
    with pytest.raises(SessionBusy):
        cloud.client.update_agent("agent_1", 2, {"metadata": {"seat": "pm"}})
    assert len(cloud.writes) == 1


def _drift_registry(root: Path, seat: str, **changes: Any) -> dict[str, Any]:
    path = root / "agents" / "registry.json"
    registry = json.loads(path.read_text())
    registry[seat].update(changes)
    path.write_text(json.dumps(registry, indent=2, sort_keys=True) + "\n")
    return registry


def test_seat_metadata_drift_warns_and_loads_the_local_values(root: Path, cloud: Cloud) -> None:
    deploy_agents(root, cloud.client, SEATS)
    kwargs = {"environment_id": "env_test", "vault_ids": {"moomoo-trade": "trade"}}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert load_seat_spec(root, "executor", **kwargs).deadline_s == 1800
    _drift_registry(root, "executor", deadline_s=900, vault_role="moomoo-read")
    with pytest.warns(SeatMetadataDriftWarning) as caught:
        spec = load_seat_spec(root, "executor", **kwargs)
    assert spec.deadline_s == 1800 and spec.vault_ids == ("trade",)
    text = str(caught[0].message)
    assert "executor" in text and "deadline_s" in text and "vault_role" in text
    assert "900" in text and "1800" in text and "artifact_type" not in text


def test_deploy_reports_metadata_drift_without_cloud_or_registry_writes(
    root: Path, cloud: Cloud, capsys: Any, monkeypatch: Any
) -> None:
    deploy_agents(root, cloud.client, SEATS)
    registry = _drift_registry(root, "executor", deadline_s=900)
    before = (root / "agents" / "registry.json").read_bytes()
    log = (root / "AGENTS.md").read_bytes()
    writes = len(cloud.writes)
    with pytest.warns(SeatMetadataDriftWarning, match="executor.*deadline_s"):
        result = deploy_agents(root, cloud.client, SEATS)
    assert result["executor"]["metadata_drift"] == {"deadline_s": {"registry": 900, "local": 1800}}
    assert {k: v for k, v in result["executor"].items() if k != "metadata_drift"} == registry[
        "executor"
    ]
    assert all("metadata_drift" not in result[seat] for seat in SEATS if seat != "executor")
    assert len(cloud.writes) == writes
    assert (root / "agents" / "registry.json").read_bytes() == before
    assert (root / "AGENTS.md").read_bytes() == log

    monkeypatch.delenv("QODER_ACCESS_TOKEN", raising=False)
    with pytest.warns(SeatMetadataDriftWarning):
        assert main(["--root", str(root), "--seat", "executor"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["executor"]["metadata_drift"] == {"deadline_s": {"registry": 900, "local": 1800}}
    assert (root / "agents" / "registry.json").read_bytes() == before
