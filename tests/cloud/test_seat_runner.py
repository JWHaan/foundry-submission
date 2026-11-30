"""Tests for the seat runner (CLOUD_AGENTS.md section 3)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from foundry.artifacts.store import ArtifactConflictError, ArtifactStore
from foundry.artifacts.types import ArtifactType, Outcome
from foundry.artifacts.validate import ValidationContext
from foundry.cloud.api import QoderUnavailable
from foundry.cloud.fake import FakeQoder, mcp_call, message, submit, thinking
from foundry.cloud.runner import SeatRunner, SeatSlotConflict
from foundry.cloud.seats import SeatSpec

HASH = "a" * 64
RR = ArtifactType.RESEARCHER_REVIEW
PM = ArtifactType.PM_DECISION


@pytest.fixture
def store(tmp_path: Path) -> ArtifactStore:
    return ArtifactStore(tmp_path)


def _run():
    from foundry.artifacts.envelope import RunStamp

    return RunStamp(
        run_id="run-1",
        cycle_date=date(2026, 11, 18),
        strategy_id="strat-x",
        strategy_hash=HASH,
        data_cutoff=date(2026, 11, 17),
    )


def _spec(artifact_type: ArtifactType, seat: str = "seat", deadline_s: float = 30.0) -> SeatSpec:
    return SeatSpec(
        seat=seat,
        artifact_type=artifact_type,
        agent_id="a",
        agent_version=1,
        environment_id="env",
        vault_ids=("moomoo-read",),
        prompt_version="v1",
        model="m",
        deadline_s=deadline_s,
    )


def _pm_valid() -> dict:
    return {"gross_scale": 1.0, "pause": False, "veto_rulings": []}


def _runner(api: FakeQoder, store: ArtifactStore) -> SeatRunner:
    # ``now`` must sit after the fake's deterministic transcript timestamps.
    return SeatRunner(
        store=store,
        api=api,
        now=lambda: datetime(2026, 11, 19, tzinfo=UTC),
        sleep=lambda _s: None,
        watchdog=False,
    )


def _keep(symbol: str) -> dict:
    return {"symbol": symbol, "decision": "keep"}


# --------------------------------------------------------------- submits


def test_valid_first_submit(store: ArtifactStore) -> None:
    api = FakeQoder(
        {
            "a": [
                message("looked at the book")
                + submit("submit_researcher_review", {"decisions": [_keep("AAPL")]})
            ]
        }
    )
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review AAPL",
        ctx=ValidationContext(scope=("AAPL",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.VALID
    assert out.submissions == 1
    assert api.session(out.session_id).archives == 1


def test_malformed_then_valid(store: ArtifactStore) -> None:
    api = FakeQoder(
        {
            "a": [
                submit("submit_pm_decision", {"gross_scale": 2.0}),  # bad literal
                submit("submit_pm_decision", _pm_valid()),
            ]
        }
    )
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.VALID_AFTER_RETRY
    assert out.submissions == 2
    # The first retry reply carried the validation errors, nothing else.
    errs = [
        b["text"]
        for e in api.session(out.session_id).sent_events
        if e.get("is_error")
        for b in e["content"]
    ]
    assert errs and "gross_scale" in errs[0]


def test_two_malformed_defaults_and_cancels(store: ArtifactStore) -> None:
    api = FakeQoder(
        {
            "a": [
                submit("submit_pm_decision", {"gross_scale": 2.0}),
                submit("submit_pm_decision", {"gross_scale": 3.0}),
            ]
        }
    )
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.DEFAULTED
    assert out.submissions == 2
    assert api.session(out.session_id).cancels >= 1


def test_researcher_retry_restates_scope_and_stub_keep_recovers(
    store: ArtifactStore,
) -> None:
    api = FakeQoder(
        {
            "a": [
                # An invented symbol fails; the retry restates the scope.
                submit("submit_researcher_review", {"decisions": [_keep("AAPL"), _keep("TSLA")]}),
                submit("submit_researcher_review", {"decisions": [_keep("AAPL")]}),
            ]
        }
    )
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review",
        ctx=ValidationContext(scope=("AAPL", "MSFT", "NVDA")),
        run=_run(),
    )
    assert out.result.outcome is Outcome.VALID_AFTER_RETRY
    errs = [
        b["text"]
        for e in api.session(out.session_id).sent_events
        if e.get("is_error")
        for b in e["content"]
    ]
    assert errs and '"decision": "keep"' in errs[0]
    assert "MSFT" in errs[0] and "NVDA" in errs[0]


def test_retry_without_scope_keeps_errors_only(store: ArtifactStore) -> None:
    api = FakeQoder(
        {
            "a": [
                submit("submit_pm_decision", {"gross_scale": 2.0}),
                submit("submit_pm_decision", _pm_valid()),
            ]
        }
    )
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    errs = [
        b["text"]
        for e in api.session(out.session_id).sent_events
        if e.get("is_error")
        for b in e["content"]
    ]
    assert errs and "scope" not in errs[0]


def test_json_in_agent_message_is_parsed(store: ArtifactStore) -> None:
    api = FakeQoder({"a": [message(json.dumps(_pm_valid()))]})
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.VALID
    assert out.submissions == 0


def test_no_output_defaults(store: ArtifactStore) -> None:
    api = FakeQoder({"a": [thinking()]})
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.DEFAULTED
    assert out.submissions == 0


def test_unknown_custom_tool_is_rejected(store: ArtifactStore) -> None:
    api = FakeQoder({"a": [submit("submit_wrong_thing", {})]})
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    replies = [
        b["text"]
        for e in api.session(out.session_id).sent_events
        if e.get("type") == "user.custom_tool_result"
        for b in e["content"]
    ]
    assert replies == ["unknown tool"]
    assert out.submissions == 0
    assert out.result.outcome is Outcome.DEFAULTED


# --------------------------------------------------------------- deadline / SSE


def test_deadline_cancels_and_defaults(store: ArtifactStore) -> None:
    api = FakeQoder({"a": [submit("submit_pm_decision", _pm_valid())]})
    ticks = iter([0.0, 10**9, 10**9, 10**9])
    runner = SeatRunner(
        api=api,
        store=store,
        clock=lambda: next(ticks),
        now=lambda: datetime(2026, 11, 19, tzinfo=UTC),
    )
    out = runner.run(
        _spec(PM, "pm", deadline_s=30.0),
        message="decide",
        ctx=ValidationContext(researcher_vetoes=()),
        run=_run(),
    )
    assert out.timed_out is True
    assert out.result.outcome is Outcome.DEFAULTED
    assert api.session(out.session_id).cancels >= 1


def test_sse_drop_reconnects_without_duplicates(store: ArtifactStore) -> None:
    api = FakeQoder({"a": [submit("submit_pm_decision", _pm_valid())]}, drop_stream_after=2)
    runner = _runner(api, store)
    out = runner.run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.VALID
    transcript = (store.root / out.transcript_ref).read_text().splitlines()
    ids = [json.loads(line)["id"] for line in transcript]
    assert len(ids) == len(set(ids))  # the reconnect did not duplicate events


# --------------------------------------------------------------- researcher evidence


def _veto(symbol: str, ref: str) -> dict:
    return {
        "symbol": symbol,
        "decision": "veto",
        "veto_codes": ["earnings_event"],
        "confidence": "high",
        "evidence_refs": [ref],
    }


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("news_search", {"keyword": "TSLA"}),
        ("quote_community_search", {"keyword": "us.tsla"}),
        ("quote_stock_quote", {"code_list": ["US.TSLA"]}),
        ("quote_cur_kline", {"symbol": "US.TSLA", "num": 5}),
        ("quote_capital_flow", {"symbol": "US.TSLA"}),
        ("quote_option_chain", {"symbol": "US.TSLA"}),
        ("quote_short_interest", {"symbol": "US.TSLA"}),
        ("quote_financials_earnings_price_history", {"symbol": "US.TSLA"}),
    ],
)
def test_researcher_veto_with_matching_mcp_evidence(
    store: ArtifactStore, tool: str, tool_input: dict
) -> None:
    # evt_4 is the MCP tool-use id (user.message=1, running=2, thinking=3, mcp_use=4).
    step = (
        thinking()
        + mcp_call(tool, tool_input, {"headline": "earnings tonight"})
        + submit("submit_researcher_review", {"decisions": [_veto("TSLA", "evt_4")]})
    )
    api = FakeQoder({"a": [step]})
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review TSLA",
        ctx=ValidationContext(scope=("TSLA",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.VALID


def test_researcher_veto_cites_wrong_symbol_is_malformed(store: ArtifactStore) -> None:
    step = (
        thinking()
        + mcp_call("news_search", {"keyword": "US.AAPL"}, {"headline": "about aapl"})
        + submit("submit_researcher_review", {"decisions": [_veto("TSLA", "evt_4")]})
    )
    api = FakeQoder({"a": [step]})
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review TSLA",
        ctx=ValidationContext(scope=("TSLA",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.DEFAULTED
    assert any("belongs to AAPL" in e for e in out.result.errors)


@pytest.mark.parametrize(
    ("tool", "tool_input", "server"),
    [
        ("news_search", {"symbol": "US.TSLA"}, "moomoo"),
        ("news_search", {"keyword": "AAPL earnings", "symbol": "TSLA"}, "moomoo"),
        ("news_search", {"keyword": "Tesla"}, "moomoo"),
        ("news_search", {"keyword": "AAPL TSLA"}, "moomoo"),
        ("quote_community_search", {"keyword": "technology sector"}, "moomoo"),
        ("quote_stock_quote", {"code_list": ["US.TSLA", "US.AAPL"]}, "moomoo"),
        ("quote_stock_quote", {"code_list": []}, "moomoo"),
        ("quote_stock_quote", {"code_list": "US.TSLA"}, "moomoo"),
        ("quote_stock_quote", {"code_list": [123]}, "moomoo"),
        ("quote_cur_kline", {"symbol": "HK.TSLA"}, "moomoo"),
        ("quote_cur_kline", {"symbol": "JP.TSLA"}, "moomoo"),
        ("quote_option_volatility", {"symbol": "US.TSLA261120C275000"}, "moomoo"),
        ("quote_cur_kline", {"symbol": "US.TSLA"}, "other"),
        ("unknown_tool", {"symbol": "US.TSLA"}, "moomoo"),
    ],
)
def test_unscoped_or_unrelated_evidence_cannot_support_veto(
    store: ArtifactStore, tool: str, tool_input: dict, server: str
) -> None:
    step = (
        thinking()
        + mcp_call(tool, tool_input, {"headline": "claim about TSLA"}, server=server)
        + submit("submit_researcher_review", {"decisions": [_veto("TSLA", "evt_4")]})
    )
    api = FakeQoder({"a": [step]})
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review TSLA",
        ctx=ValidationContext(scope=("TSLA",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.DEFAULTED
    assert any("symbol" in error or "belongs to" in error for error in out.result.errors)


@pytest.mark.parametrize(("code", "target"), [("US.BRK.B", "B"), ("HK.A", "A")])
def test_market_or_class_suffix_cannot_become_an_unrelated_symbol(
    store: ArtifactStore, code: str, target: str
) -> None:
    step = (
        thinking()
        + mcp_call("quote_stock_quote", {"code_list": [code]}, {})
        + submit("submit_researcher_review", {"decisions": [_veto(target, "evt_4")]})
    )
    api = FakeQoder({"a": [step]})
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message=f"review {target}",
        ctx=ValidationContext(scope=(target,)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.DEFAULTED


def test_dotted_equity_symbol_keeps_class_suffix(store: ArtifactStore) -> None:
    step = (
        thinking()
        + mcp_call("quote_stock_quote", {"code_list": ["US.BRK.B"]}, {})
        + submit("submit_researcher_review", {"decisions": [_veto("BRK.B", "evt_4")]})
    )
    api = FakeQoder({"a": [step]})
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review BRK.B",
        ctx=ValidationContext(scope=("BRK.B",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.VALID


_SCOPED_CALLS = [
    ("news_search", {"keyword": "TSLA"}),
    ("quote_community_search", {"keyword": "us.tsla"}),
    ("quote_stock_quote", {"code_list": ["US.TSLA"]}),
    ("quote_cur_kline", {"symbol": "US.TSLA", "num": 5}),
    ("quote_option_chain", {"symbol": "US.TSLA"}),
]


def _research(step: list, scope: tuple[str, ...], store: ArtifactStore):
    api = FakeQoder({"a": [step]})
    return _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review",
        ctx=ValidationContext(scope=scope),
        run=_run(),
    )


@pytest.mark.parametrize(("tool", "tool_input"), _SCOPED_CALLS)
def test_researcher_veto_cites_handle_for_own_lookup(
    store: ArtifactStore, tool: str, tool_input: dict
) -> None:
    # Qoder does not show the agent event IDs; it cites mcp:<tool>:<TICKER> instead.
    step = (
        thinking()
        + mcp_call(tool, tool_input, {"headline": "earnings tonight"})
        + submit("submit_researcher_review", {"decisions": [_veto("TSLA", f"mcp:{tool}:TSLA")]})
    )
    assert _research(step, ("TSLA",), store).result.outcome is Outcome.VALID


@pytest.mark.parametrize(
    "ref",
    [
        "mcp:news_search:AAPL",  # a lookup of another symbol
        "mcp:quote_cur_kline:TSLA",  # a tool that was not called
        "mcp:news_search:tsla",  # handles use the uppercase ticker
    ],
)
def test_handle_without_matching_lookup_cannot_support_veto(store: ArtifactStore, ref: str) -> None:
    step = (
        thinking()
        + mcp_call("news_search", {"keyword": "AAPL"}, {"headline": "about aapl"})
        + submit("submit_researcher_review", {"decisions": [_veto("TSLA", ref)]})
    )
    out = _research(step, ("TSLA",), store)
    assert out.result.outcome is Outcome.DEFAULTED


def test_unscoped_lookup_has_no_handle(store: ArtifactStore) -> None:
    step = (
        thinking()
        + mcp_call("quote_stock_quote", {"code_list": ["US.TSLA", "US.AAPL"]}, {})
        + submit(
            "submit_researcher_review",
            {"decisions": [_veto("TSLA", "mcp:quote_stock_quote:TSLA")]},
        )
    )
    out = _research(step, ("TSLA",), store)
    assert out.result.outcome is Outcome.DEFAULTED
    assert any("not in the pack" in e for e in out.result.errors)


@pytest.mark.parametrize(
    "failure",
    [
        {"is_error": True},
        {"content": [{"type": "text", "text": '{"ret_code":-11,"ret_msg":"rate limit"}'}]},
    ],
)
@pytest.mark.parametrize("ref", ["evt_4", "mcp:news_search:TSLA"])
def test_failed_lookup_is_not_evidence(store: ArtifactStore, failure: dict, ref: str) -> None:
    use, result = mcp_call("news_search", {"keyword": "TSLA"}, None)
    result.update(failure)
    review = {"decisions": [_veto("TSLA", ref)]}
    step = [*thinking(), use, result, *submit("submit_researcher_review", review)]
    out = _research(step, ("TSLA",), store)
    assert out.result.outcome is Outcome.DEFAULTED


def test_successful_moomoo_body_is_evidence(store: ArtifactStore) -> None:
    use, result = mcp_call("news_search", {"keyword": "TSLA"}, None)
    result["content"] = [{"type": "text", "text": '{"ret_code":0,"data":{"items":[]}}'}]
    review = {"decisions": [_veto("TSLA", "mcp:news_search:TSLA")]}
    step = [*thinking(), use, result, *submit("submit_researcher_review", review)]
    assert _research(step, ("TSLA",), store).result.outcome is Outcome.VALID


# --------------------------------------------------------------- confirmations


def test_ask_mcp_denied_without_confirmer(store: ArtifactStore) -> None:
    step = mcp_call("place_order", {"symbol": "US.AAPL"}, {}, permission="ask")
    api = FakeQoder({"a": [step, submit("submit_pm_decision", _pm_valid())]})
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="go", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    confirms = [
        e
        for e in api.session(out.session_id).sent_events
        if e.get("type") == "user.tool_confirmation"
    ]
    assert confirms[0]["result"] == "deny"
    assert confirms[0]["deny_message"] == "not permitted for this seat"
    assert out.result.outcome is Outcome.VALID  # the turn continued to the submit


def test_ask_mcp_allowed_with_confirmer(store: ArtifactStore) -> None:
    step = mcp_call("place_order", {"symbol": "US.AAPL"}, {}, permission="ask")
    api = FakeQoder({"a": [step, submit("submit_pm_decision", _pm_valid())]})
    out = _runner(api, store).run(
        _spec(PM, "pm"),
        message="go",
        ctx=ValidationContext(researcher_vetoes=()),
        run=_run(),
        confirm=lambda ev: (True, ""),
    )
    confirms = [
        e
        for e in api.session(out.session_id).sent_events
        if e.get("type") == "user.tool_confirmation"
    ]
    assert confirms[0]["result"] == "allow"
    assert out.result.outcome is Outcome.VALID


# --------------------------------------------------------------- transcript / ledger / cost


def test_transcript_hash_credits_and_agent_message_rows(store: ArtifactStore) -> None:
    api = FakeQoder(
        {
            "a": [
                message("Reviewed the book overnight.")
                + submit("submit_researcher_review", {"decisions": [_keep("AAPL")]})
            ]
        },
        credits_per_step=2.5,
    )
    run = _run()
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review AAPL",
        ctx=ValidationContext(scope=("AAPL",)),
        run=run,
    )
    call = out.result.artifact.envelope.agent_call
    assert call.transcript_ref == out.transcript_ref
    path = store.root / out.transcript_ref
    assert path.exists()
    import hashlib

    assert hashlib.sha256(path.read_bytes()).hexdigest() == call.transcript_sha256

    messages = [r for r in store.reasoning(run_id=run.run_id) if r["action"] == "agent_message"]
    assert len(messages) == 1
    assert messages[0]["rationale"] == "Reviewed the book overnight."
    assert messages[0]["subject"] == "cycle"

    before = store.reasoning(run_id=run.run_id)
    store.rebuild_reasoning()
    assert store.reasoning(run_id=run.run_id) == before

    row = next(r for r in store.rows(run_id=run.run_id) if r["artifact_type"] == RR.value)
    assert row["cost_credits"] == 2.5
    assert out.credits == 2.5


# --------------------------------------------------------------- outages


def test_single_stream_drop_reconnects_and_keeps_the_answer(store: ArtifactStore) -> None:
    api = FakeQoder({"a": [submit("submit_pm_decision", _pm_valid())]})
    api.raise_on_stream = QoderUnavailable(0, "transport_error", "connection reset")
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.VALID
    assert any("reconnect 1" in n for n in out.notes)


class _DownFake(FakeQoder):
    def stream_events(self, session_id, *, last_event_id=None):  # type: ignore[override]
        raise QoderUnavailable(503, "unavailable", "down")


def test_persistent_outage_mid_session_defaults(store: ArtifactStore) -> None:
    api = _DownFake({"a": [submit("submit_pm_decision", _pm_valid())]})
    out = _runner(api, store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=_run()
    )
    assert out.result.outcome is Outcome.DEFAULTED
    assert out.submissions == 0
    assert any("api error mid-session" in n for n in out.notes)
    assert api.session(out.session_id).cancels >= 1


def test_watchdog_cancels_a_blocking_stream(store: ArtifactStore) -> None:
    import threading

    release = threading.Event()

    class _HangingFake(FakeQoder):
        def stream_events(self, session_id, *, last_event_id=None):  # type: ignore[override]
            yield {"id": "evt_hb", "type": "session.status_running"}
            release.wait(5)  # a real SSE stream blocks on heartbeats

        def cancel(self, session_id):  # type: ignore[override]
            super().cancel(session_id)
            release.set()

    api = _HangingFake({"a": [submit("submit_pm_decision", _pm_valid())]})
    runner = SeatRunner(
        store=store, api=api, now=lambda: datetime(2026, 11, 19, tzinfo=UTC), sleep=lambda _s: None
    )
    out = runner.run(
        _spec(PM, "pm", deadline_s=0.2),
        message="decide",
        ctx=ValidationContext(researcher_vetoes=()),
        run=_run(),
    )
    assert out.timed_out
    assert out.result.outcome is Outcome.DEFAULTED


# --------------------------------------------------------------- per-attempt evidence


def test_retry_replay_validates_each_attempt_against_its_own_evidence(
    store: ArtifactStore,
) -> None:
    review = {"decisions": [_veto("TSLA", "mcp:news_search:TSLA")]}
    api = FakeQoder(
        {
            "a": [
                # Attempt one cites a lookup that has not happened yet.
                submit("submit_researcher_review", review),
                mcp_call("news_search", {"keyword": "TSLA"}, {"headline": "earnings tonight"})
                + submit("submit_researcher_review", review),
            ]
        }
    )
    run = _run()
    out = _research_api(api, ("TSLA",), store, run)
    replies = [
        e
        for e in api.session(out.session_id).sent_events
        if e.get("type") == "user.custom_tool_result"
    ]
    assert [bool(r.get("is_error")) for r in replies] == [True, False]
    assert out.submissions == 2
    assert out.result.outcome is Outcome.VALID_AFTER_RETRY
    assert out.result.attempts == 2
    call = store.get(out.result.artifact.envelope.artifact_id).envelope.agent_call
    assert call.outcome is Outcome.VALID_AFTER_RETRY and call.attempts == 2
    assert len(call.raw_refs) == 2
    assert all((store.root / ref).exists() for ref in call.raw_refs)
    row = next(r for r in store.rows(run_id=run.run_id) if r["artifact_type"] == RR.value)
    assert (row["outcome"], row["attempts"]) == (Outcome.VALID_AFTER_RETRY.value, 2)


def test_second_attempt_rejected_live_stays_rejected_on_replay(store: ArtifactStore) -> None:
    api = FakeQoder(
        {
            "a": [
                submit(
                    "submit_researcher_review",
                    {"decisions": [_veto("TSLA", "mcp:news_search:TSLA")]},
                ),
                mcp_call("news_search", {"keyword": "TSLA"}, {"headline": "earnings tonight"})
                + submit(
                    "submit_researcher_review",
                    {"decisions": [_veto("TSLA", "mcp:quote_cur_kline:TSLA")]},
                ),
            ]
        }
    )
    out = _research_api(api, ("TSLA",), store, _run())
    assert out.submissions == 2
    assert out.result.outcome is Outcome.DEFAULTED
    assert out.result.attempts == 2


def _research_api(api: FakeQoder, scope: tuple[str, ...], store: ArtifactStore, run):
    return _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review",
        ctx=ValidationContext(scope=scope),
        run=run,
    )


# --------------------------------------------------------------- later sessions in one run


def test_later_transcripts_get_numbered_paths_and_never_alter_the_first(
    store: ArtifactStore,
) -> None:
    import hashlib

    run = _run()
    first = store.write_transcript(run, PM, [{"id": "evt_1"}])
    second = store.write_transcript(run, PM, [{"id": "evt_2"}])
    third = store.write_transcript(run, PM, [{"id": "evt_3"}])
    assert first[0].endswith("S3_pm_decision.jsonl")
    assert second[0].endswith("S3_pm_decision_2.jsonl")
    assert third[0].endswith("S3_pm_decision_3.jsonl")
    assert len({first[1], second[1], third[1]}) == 3
    for ref, sha in (first, second, third):
        assert hashlib.sha256((store.root / ref).read_bytes()).hexdigest() == sha
    # Re-archiving the same events is a no-op that resolves to the same path.
    assert store.write_transcript(run, PM, [{"id": "evt_1"}]) == first
    assert store.write_transcript(run, PM, [{"id": "evt_2"}]) == second
    assert store.verify_all() == 0


def test_second_session_in_one_run_archives_its_transcript_and_reports_the_conflict(
    store: ArtifactStore,
) -> None:
    import hashlib

    run = _run()
    one = _runner(FakeQoder({"a": [submit("submit_pm_decision", _pm_valid())]}), store).run(
        _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=run
    )
    first_path = store.root / one.transcript_ref
    first_bytes = first_path.read_bytes()
    slot = store.root / store.rows(run_id=run.run_id)[0]["path"]
    slot_bytes = slot.read_bytes()

    api = FakeQoder({"a": [message("cancelling") + submit("submit_pm_decision", _pm_valid())]})
    with pytest.raises(SeatSlotConflict) as caught:
        _runner(api, store).run(
            _spec(PM, "pm"), message="decide", ctx=ValidationContext(researcher_vetoes=()), run=run
        )
    conflict = caught.value
    assert isinstance(conflict, ArtifactConflictError)
    assert conflict.seat == "pm" and conflict.run_id == run.run_id
    assert conflict.artifact_type is PM
    assert conflict.transcript_ref != one.transcript_ref
    assert conflict.transcript_ref.endswith("_2.jsonl")
    later = (store.root / conflict.transcript_ref).read_bytes()
    assert hashlib.sha256(later).hexdigest() == conflict.transcript_sha256
    assert conflict.submissions == 1
    assert api.session(conflict.session_id).archives == 1

    # The first session's transcript and artifact are untouched and still verify.
    assert first_path.read_bytes() == first_bytes
    assert slot.read_bytes() == slot_bytes
    assert len(store.rows(run_id=run.run_id)) == 1
    assert store.verify_all() == 1
    stored = store.get(one.result.artifact.envelope.artifact_id)
    assert stored.envelope.agent_call.transcript_ref == one.transcript_ref
    store.rebuild_reasoning()


def test_platform_retried_session_error_is_not_final() -> None:
    # 11-24: a transient 504 arrived as session.error with retry_status "retrying"; the
    # session kept working, so the runner must keep reading instead of defaulting.
    from foundry.cloud import runner as runner_mod

    retrying = {
        "type": "session.error",
        "error": {"message": "504", "retry_status": {"type": "retrying"}},
    }
    fatal = {"type": "session.error", "error": {"message": "boom"}}
    idle = {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}}
    assert runner_mod._retrying(retrying)
    assert not runner_mod._retrying(fatal)
    assert not runner_mod._retrying({"type": "session.error"})
    take = runner_mod.SeatRunner._take_until_final
    assert take(iter([retrying, {"type": "agent.message"}, idle])) == [
        retrying,
        {"type": "agent.message"},
        idle,
    ]
    assert take(iter([fatal, idle])) == [fatal]



def test_failed_archive_cancels_the_session_then_archives_again(store: ArtifactStore) -> None:
    # 11-20..11-24: archive raced a still-running turn (409), the session was never
    # archived and kept retrying for hours. The runner now cancels, waits, re-archives.
    from foundry.cloud.api import QoderError

    api = FakeQoder({"a": [submit("submit_researcher_review", {"decisions": [_keep("AAPL")]})]})
    real_archive, calls = api.archive, []

    def flaky_archive(session_id: str) -> None:
        calls.append(session_id)
        if len(calls) == 1:
            raise QoderError(409, "invalid_request_error", "Version or state conflict.")
        real_archive(session_id)

    api.archive = flaky_archive  # type: ignore[method-assign]
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review AAPL",
        ctx=ValidationContext(scope=("AAPL",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.VALID
    session = api.session(out.session_id)
    assert len(calls) == 2 and session.archives == 1 and session.cancels >= 1
    assert "archived after cancel" in out.notes


def test_accepted_submission_ends_the_turn_without_waiting_for_idle(store: ArtifactStore) -> None:
    # 11-25 rehearsal: the PM submitted a valid decision, kept going until the deadline
    # watchdog fired and was graded timed-out. The turn now ends at acceptance.
    api = FakeQoder(
        {
            "a": [
                submit("submit_researcher_review", {"decisions": [_keep("AAPL")]}),
                message("still talking after the submission"),
            ]
        }
    )
    out = _runner(api, store).run(
        _spec(RR, "researcher"),
        message="review AAPL",
        ctx=ValidationContext(scope=("AAPL",)),
        run=_run(),
    )
    assert out.result.outcome is Outcome.VALID
    assert not out.timed_out
    session = api.session(out.session_id)
    assert session.cancels >= 1 and session.archives == 1
