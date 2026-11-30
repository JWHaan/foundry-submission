"""Decision log projection tests, built directly from reader records and IntentStatus models."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest

from foundry.telemetry import decisions, reader
from foundry.telemetry.models import Decision, DecisionOutcome, DecisionReason, IntentStatus

T0 = datetime(2026, 11, 18, 14, 0, tzinfo=UTC)
RUN = "run-alpha"
SESSION = "2026-11-18"
CANARY = "SECRET-CANARY rationale text"
RAW_BROKER = "BRK123"


def _pub(seed: str) -> str:
    return "pub_" + (seed.encode().hex() * 24)[:24]


def _run(
    run_id: str = RUN,
    session: str = SESSION,
    created: datetime = T0,
    summary: dict[str, Any] | None = None,
    stages: tuple[tuple[str, str, datetime], ...] = (),
) -> reader.RunRow:
    return reader.RunRow(
        run_id=run_id, session=session, created_at=created, summary=summary, stages=stages
    )


def _intent(
    intent_id: str, symbol: str = "AAPL", side: str = "buy", run_id: str = RUN
) -> reader.IntentRow:
    return reader.IntentRow(
        intent_id=intent_id,
        run_id=run_id,
        symbol=symbol,
        side=side,
        current_qty=0.0,
        delta_qty=10.0,
        reference_price=100.0,
    )


def _status(
    intent_id: str,
    symbol: str = "AAPL",
    status: str = "planned",
    *,
    requested: float = 10.0,
    filled: float | None = None,
    block_reason: str | None = None,
) -> IntentStatus:
    return IntentStatus(
        intent_id=_pub(intent_id),
        symbol=symbol,
        side="buy",
        status=status,  # type: ignore[arg-type]
        requested_qty=requested,
        filled_qty=filled,
        slippage_bps=None,
        block_reason=block_reason,  # type: ignore[arg-type]
    )


def _block(intent_id: str, reason: str | None, detail: str | None) -> reader.EventRow:
    return reader.EventRow("blocks", intent_id, reason=reason, detail=detail)


def _approval(intent_id: str, *, allowed: bool, run_id: str = RUN) -> reader.ApprovalRow:
    return reader.ApprovalRow(
        intent_id=intent_id,
        run_id=run_id,
        symbol="AAPL",
        side="buy",
        quantity=10.0,
        reference_price=100.0,
        engine_allowed=allowed,
    )


def _ledger(
    intents: tuple[reader.IntentRow, ...] = (),
    approvals: tuple[reader.ApprovalRow, ...] = (),
    events: tuple[reader.EventRow, ...] = (),
) -> reader.LedgerData:
    return reader.LedgerData(
        observed_at=T0,
        snapshot=None,
        navs=(),
        intents=intents,
        approvals=approvals,
        submitted=frozenset(),
        broker_latest=(),
        fills=(),
        events=events,
    )


def _artifacts(
    vetoes: tuple[reader.VetoRow, ...] = (), veto_overflow: bool = False
) -> reader.ArtifactData:
    return reader.ArtifactData(
        observed_at=T0,
        artifacts=(
            reader.ArtifactRow(
                run_id=RUN,
                cycle_date=SESSION,
                producer="researcher",
                outcome="valid",
                attempts=1,
                cost_credits=None,
                created_at=T0,
            ),
        ),
        vetoes=vetoes,
        veto_overflow=veto_overflow,
    )


def _veto(symbol: str, codes: tuple[str, ...], run_id: str = RUN) -> reader.VetoRow:
    return reader.VetoRow(run_id=run_id, symbol=symbol, codes=codes, created_at=T0)


def _build(
    *,
    ledger: reader.LedgerData | None = None,
    artifacts: reader.ArtifactData | None = None,
    runs: tuple[reader.RunRow, ...] = (),
    intent_status: dict[str, IntentStatus] | None = None,
    sources_complete: bool = True,
) -> tuple[list[Decision], list[str]]:
    model, limitations = decisions.build_decisions(
        ledger=ledger,
        artifacts=artifacts,
        runs=runs,
        intent_status=intent_status or {},
        sources_complete=sources_complete,
    )
    return list(model.rows), limitations


def _one(
    status: IntentStatus,
    *,
    events: tuple[reader.EventRow, ...] = (),
    approvals: tuple[reader.ApprovalRow, ...] = (),
) -> Decision:
    rows, _ = _build(
        ledger=_ledger(
            intents=(_intent("I1", symbol=status.symbol),), approvals=approvals, events=events
        ),
        artifacts=_artifacts(),
        runs=(_run(),),
        intent_status={"I1": status},
    )
    assert len(rows) == 1
    return rows[0]


# ------------------------------------------------------------- intent outcomes


def test_planned_is_proposed_without_stage() -> None:
    row = _one(_status("I1", status="planned"))
    assert (row.stage, row.outcome, row.reason_code, row.reason_codes) == (
        None,
        "proposed",
        None,
        [],
    )


def test_approved_before_submission_is_executor_gate() -> None:
    row = _one(_status("I1", status="approved"))
    assert (row.stage, row.outcome, row.reason_code) == ("executor_gate", "approved", None)


def test_approved_not_submitted_carries_reason() -> None:
    row = _one(_status("I1", status="approved", block_reason="not_submitted"))
    assert (row.stage, row.outcome, row.reason_code) == (
        "executor_gate",
        "approved",
        "not_submitted",
    )
    assert row.reason_codes == ["not_submitted"]


def test_submitted_is_executor_gate() -> None:
    row = _one(_status("I1", status="submitted"))
    assert (row.stage, row.outcome, row.reason_code) == ("executor_gate", "submitted", None)


def test_filled_and_partial_are_broker_filled_with_quantities() -> None:
    full = _one(_status("I1", status="filled", filled=10.0))
    partial = _one(_status("I1", status="partial", filled=4.0))
    for row, qty in ((full, 10.0), (partial, 4.0)):
        assert (row.stage, row.outcome, row.reason_code) == ("broker", "filled", None)
        assert row.filled_qty == qty
        assert row.requested_qty == 10.0


def test_uncertain_is_broker_submitted_with_reason() -> None:
    row = _one(_status("I1", status="uncertain"))
    assert (row.stage, row.outcome, row.reason_code) == (
        "broker",
        "submitted",
        "broker_uncertain",
    )


def test_rejected_is_broker_rejected() -> None:
    row = _one(_status("I1", status="rejected", block_reason="broker_rejected"))
    assert (row.stage, row.outcome, row.reason_code) == ("broker", "rejected", "broker_rejected")


def test_cancelled_is_broker_cancelled() -> None:
    row = _one(_status("I1", status="cancelled"), events=(reader.EventRow("cancels", "I1"),))
    assert (row.stage, row.outcome, row.reason_code) == ("broker", "cancelled", "cancelled")
    assert row.reason_codes == ["cancelled"]


def test_unknown_status_is_incomplete_proposed() -> None:
    rows, limitations = _build(
        ledger=_ledger(intents=(_intent("I1"),)),
        artifacts=_artifacts(),
        runs=(_run(),),
        intent_status={"I1": _status("I1", status="unknown")},
    )
    assert (rows[0].stage, rows[0].outcome) == (None, "proposed")
    assert "decisions_incomplete" in limitations


def test_missing_status_is_incomplete_proposed_with_no_quantities() -> None:
    rows, limitations = _build(
        ledger=_ledger(intents=(_intent("I1"),)),
        artifacts=_artifacts(),
        runs=(_run(),),
        intent_status={},
    )
    assert rows[0].outcome == "proposed"
    assert rows[0].requested_qty is None and rows[0].filled_qty is None
    assert "decisions_incomplete" in limitations


# ------------------------------------------------------------------ blocks


@pytest.mark.parametrize(
    ("reason", "stage"),
    [
        ("auditor_reject", "risk_auditor"),
        ("coerced_reject", "risk_auditor"),
        ("engine_block", "risk_engine"),
        ("kill_switch", "executor_gate"),
        ("bogus_reason", None),
    ],
)
def test_block_reason_maps_to_stage(reason: str, stage: str | None) -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        events=(_block("I1", reason, "no verdict"),),
    )
    assert row.outcome == "blocked"
    assert row.stage == stage
    expected = reason if reason in get_args(DecisionReason) else "unknown"
    assert row.reason_codes[0] == expected


def test_engine_detail_codes_and_specific_reason_code() -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        events=(_block("I1", "engine_block", "position_limit: too big; gross_exposure: over"),),
    )
    assert row.stage == "risk_engine"
    assert row.reason_code == "position_limit"
    assert row.reason_codes == ["engine_block", "position_limit", "gross_exposure"]


def test_auditor_detail_codes() -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        events=(_block("I1", "auditor_reject", "concentration,gap_risk"),),
    )
    assert row.stage == "risk_auditor"
    assert row.reason_code == "concentration"
    assert row.reason_codes == ["auditor_reject", "concentration", "gap_risk"]


def test_auditor_no_verdict_detail_is_unknown_and_not_specific() -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        events=(_block("I1", "auditor_reject", "no verdict"),),
    )
    assert row.reason_codes == ["auditor_reject", "unknown"]
    assert row.reason_code == "auditor_reject"


def test_unknown_detail_tokens_become_unknown() -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        events=(_block("I1", "engine_block", "FOO_BAR: whatever; position_limit: too big"),),
    )
    assert row.reason_codes == ["engine_block", "unknown", "position_limit"]
    assert row.reason_code == "position_limit"


def test_kill_switch_block_uses_block_reason_only() -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        events=(_block("I1", "kill_switch", "kill switch active; only reduce-only pass"),),
    )
    assert row.stage == "executor_gate"
    assert row.reason_code == "kill_switch"
    assert row.reason_codes == ["kill_switch"]


def test_engine_denied_approval_without_block_event_is_risk_engine() -> None:
    row = _one(
        _status("I1", status="blocked", block_reason="gate_blocked"),
        approvals=(_approval("I1", allowed=False),),
    )
    assert (row.stage, row.outcome, row.reason_code) == ("risk_engine", "blocked", "engine_block")


def test_blocked_without_any_source_is_incomplete() -> None:
    rows, limitations = _build(
        ledger=_ledger(intents=(_intent("I1"),)),
        artifacts=_artifacts(),
        runs=(_run(),),
        intent_status={"I1": _status("I1", status="blocked", block_reason="gate_blocked")},
    )
    assert (rows[0].stage, rows[0].outcome, rows[0].reason_code) == (None, "blocked", None)
    assert "decisions_incomplete" in limitations


# ---------------------------------------------------------- researcher and PM


def test_veto_without_ruling_is_researcher_vetoed() -> None:
    rows, _ = _build(
        artifacts=_artifacts(vetoes=(_veto("MSFT", ("earnings_event", "not_a_code")),)),
        runs=(_run(),),
    )
    row = rows[0]
    assert (row.stage, row.outcome, row.pm_ruling) == ("researcher", "vetoed", None)
    assert row.reason_code == "earnings_event"
    assert row.reason_codes == ["earnings_event", "unknown"]
    assert row.side is None and row.requested_qty is None and row.filled_qty is None


def test_pm_accept_override_and_invalid_ruling() -> None:
    summary = {
        "effective_pm": {
            "veto_rulings": [
                {"symbol": "AAA", "ruling": "override"},
                {"symbol": "BBB", "ruling": "accept"},
                {"symbol": "CCC", "ruling": "weird"},
            ]
        }
    }
    vetoes = tuple(_veto(s, ("liquidity",)) for s in ("AAA", "BBB", "CCC", "DDD"))
    rows, _ = _build(artifacts=_artifacts(vetoes=vetoes), runs=(_run(summary=summary),))
    by_symbol = {row.symbol: row for row in rows}

    assert (by_symbol["AAA"].stage, by_symbol["AAA"].outcome) == ("pm", "approved")
    assert by_symbol["AAA"].pm_ruling == "override"
    assert by_symbol["AAA"].reason_code is None
    assert (by_symbol["BBB"].stage, by_symbol["BBB"].outcome) == ("researcher", "vetoed")
    assert by_symbol["BBB"].pm_ruling == "accept"
    assert by_symbol["CCC"].pm_ruling is None
    assert by_symbol["DDD"].pm_ruling is None


def test_intent_with_vetoed_symbol_gets_pm_ruling_and_suppresses_veto_row() -> None:
    summary = {"effective_pm": {"veto_rulings": [{"symbol": "AAPL", "ruling": "override"}]}}
    rows, _ = _build(
        ledger=_ledger(intents=(_intent("I1"),)),
        artifacts=_artifacts(vetoes=(_veto("AAPL", ("sentiment_shock",)),)),
        runs=(_run(summary=summary),),
        intent_status={"I1": _status("I1", status="filled", filled=10.0)},
    )
    assert len(rows) == 1
    assert (rows[0].stage, rows[0].outcome, rows[0].pm_ruling) == ("broker", "filled", "override")


# ------------------------------------------------------------------ coverage


def test_every_outcome_and_stage_is_reachable() -> None:
    statuses = {
        "I_plan": _status("I_plan", "AAA", "planned"),
        "I_appr": _status("I_appr", "AAB", "approved"),
        "I_sub": _status("I_sub", "AAC", "submitted"),
        "I_fill": _status("I_fill", "AAD", "filled", filled=10.0),
        "I_rej": _status("I_rej", "AAE", "rejected"),
        "I_can": _status("I_can", "AAF", "cancelled"),
        "I_blk": _status("I_blk", "AAG", "blocked"),
    }
    intents = tuple(_intent(key, symbol=status.symbol) for key, status in statuses.items())
    events = (
        _block("I_blk", "engine_block", "position_limit: x"),
        reader.EventRow("cancels", "I_can"),
    )
    summary = {"effective_pm": {"veto_rulings": [{"symbol": "ZZZ", "ruling": "accept"}]}}
    rows, _ = _build(
        ledger=_ledger(intents=intents, events=events),
        artifacts=_artifacts(vetoes=(_veto("ZZZ", ("guidance_change",)),)),
        runs=(_run(summary=summary),),
        intent_status=statuses,
    )
    outcomes = {row.outcome for row in rows}
    stages = {row.stage for row in rows}
    assert outcomes == set(get_args(DecisionOutcome))
    assert stages == {"researcher", "risk_engine", "executor_gate", "broker", None}


def test_pm_override_without_order_is_pm_stage_approved() -> None:
    summary = {"effective_pm": {"veto_rulings": [{"symbol": "ZZZ", "ruling": "override"}]}}
    rows, _ = _build(
        artifacts=_artifacts(vetoes=(_veto("ZZZ", ("liquidity",)),)),
        runs=(_run(summary=summary),),
    )
    assert (rows[0].stage, rows[0].outcome, rows[0].pm_ruling) == ("pm", "approved", "override")


# -------------------------------------------------------------- privacy


def test_free_text_and_raw_identifiers_never_leave_the_model() -> None:
    run_id = f"{RUN}-{RAW_BROKER}"
    intent_id = f"intent-{RAW_BROKER}"
    ledger = _ledger(
        intents=(_intent(intent_id, run_id=run_id),),
        approvals=(_approval(intent_id, allowed=False, run_id=run_id),),
        events=(
            _block(
                intent_id,
                "engine_block",
                f"{RAW_BROKER}: {CANARY}; position_limit: {CANARY}",
            ),
        ),
    )
    model, limitations = decisions.build_decisions(
        ledger=ledger,
        artifacts=reader.ArtifactData(
            observed_at=T0,
            artifacts=(),
            vetoes=(reader.VetoRow(run_id, "MSFT", (CANARY,), T0),),
            veto_overflow=False,
        ),
        runs=(_run(run_id=run_id, summary={"note": CANARY}),),
        intent_status={intent_id: _status(intent_id, status="blocked")},
        sources_complete=True,
    )
    serialised = json.dumps(model.model_dump(mode="json"))
    assert CANARY not in serialised
    assert "SECRET" not in serialised
    assert RAW_BROKER not in serialised
    assert intent_id not in serialised
    assert run_id not in serialised
    assert {row.symbol: row.reason_code for row in model.rows} == {
        "AAPL": "position_limit",
        "MSFT": "unknown",
    }
    assert all(row.cycle_id.startswith("pub_") and len(row.cycle_id) == 28 for row in model.rows)
    assert limitations == []


# -------------------------------------------------------- ordering and limits


def test_rows_order_newest_session_first_then_symbol_ascending() -> None:
    older = "2026-11-17"
    vetoes = (
        _veto("MSFT", ("liquidity",), run_id="run-new"),
        _veto("AAPL", ("liquidity",), run_id="run-new"),
        _veto("ZZZ", ("liquidity",), run_id="run-old"),
    )
    artifacts = reader.ArtifactData(
        observed_at=T0, artifacts=(), vetoes=vetoes, veto_overflow=False
    )
    runs = (
        _run(run_id="run-new", session=SESSION, created=T0),
        _run(run_id="run-old", session=older, created=T0 - timedelta(days=1)),
    )
    rows, _ = _build(artifacts=artifacts, runs=runs)
    assert [(r.session, r.symbol) for r in rows] == [
        (SESSION, "AAPL"),
        (SESSION, "MSFT"),
        (older, "ZZZ"),
    ]


def test_truncation_caps_rows_and_reports_limitation() -> None:
    count = decisions.MAX_DECISION_ROWS + 5
    intents = tuple(_intent(f"I{n}", symbol=f"S{n:04d}") for n in range(count))
    statuses = {f"I{n}": _status(f"I{n}", f"S{n:04d}", "planned") for n in range(count)}
    rows, limitations = _build(
        ledger=_ledger(intents=intents),
        artifacts=_artifacts(),
        runs=(_run(),),
        intent_status=statuses,
    )
    assert len(rows) == decisions.MAX_DECISION_ROWS
    assert "decisions_truncated" in limitations


def test_missing_sources_mark_incomplete_and_invent_no_rows() -> None:
    model, limitations = decisions.build_decisions(
        ledger=None,
        artifacts=None,
        runs=(),
        intent_status={},
        sources_complete=False,
    )
    assert model.rows == []
    assert model.as_of is None
    assert limitations == ["decisions_incomplete"]


def test_veto_overflow_marks_incomplete() -> None:
    rows, limitations = _build(
        artifacts=_artifacts(vetoes=(_veto("MSFT", ("liquidity",)),), veto_overflow=True),
        runs=(_run(),),
    )
    assert len(rows) == 1
    assert "decisions_incomplete" in limitations


def test_as_of_is_latest_available_timestamp() -> None:
    later = T0 + timedelta(hours=1)
    model, _ = decisions.build_decisions(
        ledger=_ledger(),
        artifacts=_artifacts(),
        runs=(_run(stages=(("S1", "done", later),)),),
        intent_status={},
        sources_complete=True,
    )
    assert model.as_of == later
