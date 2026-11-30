"""Gate 2 (artifact and contract acceptance): the stub contract gate and the audit renderer."""

from __future__ import annotations

import json
from pathlib import Path

from foundry.ops.spike1 import GateResult, contract_gate, render

REQUIRED_CHECKS = {
    "ingest_no_schema_errors",
    "l2_referential_validation",
    "order_intents_deterministic",
    "artifact_hashes_deterministic",
    "store_verify_all",
    "intent_hash_format",
}


def test_contract_gate_passes(tmp_path: Path) -> None:
    result = contract_gate(tmp_path)

    failed = [check for check in result.checks if not check[1]]
    assert failed == []
    assert result.passed
    assert {name for name, _, _ in result.checks} >= REQUIRED_CHECKS


def test_render_reports_failed_check_and_overall_fail() -> None:
    gate = GateResult(
        name="unit gate",
        passed=False,
        checks=(("ok_check", True, "fine"), ("bad_check", False, "broke")),
    )

    text = render([gate])

    assert "[PASS] ok_check: fine" in text
    assert "[FAIL] bad_check: broke" in text
    assert "OVERALL: FAIL" in text


def test_gate_result_as_json_is_serialisable() -> None:
    gate = GateResult(
        name="unit gate",
        passed=False,
        checks=(("ok_check", True, "fine"), ("bad_check", False, "broke")),
    )

    data = gate.as_json()

    assert json.loads(json.dumps(data)) == data
    assert data["checks"][1] == {"name": "bad_check", "passed": False, "detail": "broke"}
