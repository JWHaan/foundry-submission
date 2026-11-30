from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from foundry.telemetry.models import Manifest, TelemetrySnapshot

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("filename", ["synthetic.json", "unavailable.json"])
def test_shared_fixtures_validate(filename: str) -> None:
    snapshot = TelemetrySnapshot.model_validate_json((FIXTURES / filename).read_bytes())
    assert len(snapshot.governance.seats) == 4
    assert snapshot.model_dump(mode="json") == json.loads((FIXTURES / filename).read_bytes())


@pytest.mark.parametrize(
    ("model", "filename"),
    [(TelemetrySnapshot, "telemetry.schema.json"), (Manifest, "manifest.schema.json")],
)
def test_committed_schema_matches_models(model: type, filename: str) -> None:
    assert model.model_json_schema() == json.loads((FIXTURES / filename).read_bytes())


@pytest.mark.parametrize(
    "key",
    [
        "account_id",
        "broker_order_id",
        "raw_refs",
        "rationale",
        "signal_value",
        "alpha_weights",
        "token",
    ],
)
@pytest.mark.parametrize("location", ["root", "summary", "position", "seat", "intent", "trade"])
def test_private_fields_are_not_in_contract(key: str, location: str) -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    target = {
        "root": body,
        "summary": body["summary"],
        "position": body["portfolio"]["positions"][0],
        "seat": body["governance"]["seats"][0],
        "intent": body["cycles"][0]["intents"][0],
        "trade": body["trades"][0],
    }[location]
    target[key] = "PRIVATE-CANARY"
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


@pytest.mark.parametrize("value", [True, "100000", float("nan"), float("inf"), -float("inf")])
def test_strict_finite_financial_numbers(value: object) -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    body["summary"]["equity"] = value
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


@pytest.mark.parametrize("value", ["2026-11-20T15:00:00", "PRIVATE-CANARY", 12345])
def test_timestamp_requires_aware_datetime_string(value: object) -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    body["published_at"] = value
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


@pytest.mark.parametrize("value", ["2026-02-30", "2026-13-01", "0000-01-01", "2025-02-29"])
@pytest.mark.parametrize("section", ["cycles", "performance"])
def test_sessions_require_real_calendar_dates(value: str, section: str) -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    rows = body["cycles"] if section == "cycles" else body["performance"]["history"]
    rows[0]["session"] = value
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


def test_each_seat_must_appear_exactly_once() -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    body["governance"]["seats"][1]["seat"] = "researcher"
    with pytest.raises(ValidationError, match="exactly one"):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


def test_veto_codes_do_not_accept_raw_prose() -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    body["governance"]["vetoes"][0]["codes"] = ["PRIVATE-CANARY"]
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


def test_public_ids_cannot_contain_raw_identifiers() -> None:
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    body["cycles"][0]["cycle_id"] = "broker-account-123"
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))
    body = json.loads((FIXTURES / "synthetic.json").read_bytes())
    body["trades"][0]["trade_id"] = "3146970"
    with pytest.raises(ValidationError):
        TelemetrySnapshot.model_validate_json(json.dumps(body))


@pytest.mark.parametrize(
    "path", ["../snapshot.json", "/snapshot.json", "https://example.invalid/a"]
)
def test_manifest_filename_is_not_an_arbitrary_path(path: str) -> None:
    with pytest.raises(ValidationError):
        Manifest.model_validate_json(
            json.dumps(
                {
                    "schema_version": "1",
                    "snapshot": path,
                    "sha256": "a" * 64,
                    "published_at": "2026-11-20T15:00:00Z",
                }
            )
        )
