"""Tests for the in-memory FakeQoder (CLOUD_AGENTS.md section 3)."""

from __future__ import annotations

import pytest

from foundry.cloud.api import (
    AGENT_CUSTOM_TOOL_USE,
    AGENT_MCP_TOOL_RESULT,
    AGENT_MCP_TOOL_USE,
    REQUIRES_ACTION,
    STATUS_IDLE,
    SessionBusy,
)
from foundry.cloud.fake import FakeQoder, mcp_call, message, submit, thinking


def _open(agents) -> tuple[FakeQoder, str]:
    api = FakeQoder(agents)
    sid = api.create_session(
        agent_id="a", agent_version=1, environment_id="env", metadata={"seat": "pm"}
    )["id"]
    return api, sid


def _msg() -> list[dict]:
    return [{"type": "user.message", "content": [{"type": "text", "text": "hi"}]}]


def test_plain_step_is_end_turn_and_charges_credits() -> None:
    api, sid = _open({"a": [message("done")]})
    api.send_events(sid, _msg())
    log = api.list_events(sid)
    idles = [e for e in log if e["type"] == STATUS_IDLE]
    assert idles[-1]["stop_reason"] == {"type": "end_turn"}
    assert api.get_session(sid)["usage"]["total_credits"] == 1.0
    assert all("id" in e and "processed_at" in e for e in log)


def test_submit_pauses_with_requires_action() -> None:
    api, sid = _open({"a": [submit("submit_pm_decision", {"gross_scale": 1.0})]})
    api.send_events(sid, _msg())
    log = api.list_events(sid)
    use = next(e for e in log if e["type"] == AGENT_CUSTOM_TOOL_USE)
    idle = log[-1]
    assert idle["stop_reason"] == {"type": REQUIRES_ACTION, "event_ids": [use["id"]]}


def test_mcp_allow_emits_result_referencing_the_use() -> None:
    step = mcp_call("news", {"symbol": "US.TSLA"}, {"headline": "x"}) + submit("t", {})
    api, sid = _open({"a": [step]})
    api.send_events(sid, _msg())
    log = api.list_events(sid)
    use = next(e for e in log if e["type"] == AGENT_MCP_TOOL_USE)
    res = next(e for e in log if e["type"] == AGENT_MCP_TOOL_RESULT)
    assert res["mcp_tool_use_id"] == use["id"]
    assert use["mcp_server_name"] == "moomoo"
    assert use["evaluated_permission"] == "allow"


def test_ask_mcp_pauses_and_emits_no_result() -> None:
    step = mcp_call("place_order", {"symbol": "US.AAPL"}, {"ok": True}, permission="ask")
    api, sid = _open({"a": [step]})
    api.send_events(sid, _msg())
    log = api.list_events(sid)
    assert not any(e["type"] == AGENT_MCP_TOOL_RESULT for e in log)
    use = next(e for e in log if e["type"] == AGENT_MCP_TOOL_USE)
    assert log[-1]["stop_reason"] == {"type": REQUIRES_ACTION, "event_ids": [use["id"]]}


def test_message_while_pending_raises_session_busy() -> None:
    api, sid = _open({"a": [submit("t", {})]})
    api.send_events(sid, _msg())
    with pytest.raises(SessionBusy):
        api.send_events(sid, _msg())


def test_resolving_the_pending_action_emits_the_next_step() -> None:
    api, sid = _open({"a": [submit("t", {}), message("after")]})
    api.send_events(sid, _msg())
    use = next(e for e in api.list_events(sid) if e["type"] == AGENT_CUSTOM_TOOL_USE)
    api.send_events(
        sid,
        [{"type": "user.custom_tool_result", "custom_tool_use_id": use["id"], "content": []}],
    )
    texts = [
        b["text"]
        for e in api.list_events(sid)
        if e["type"] == "agent.message"
        for b in e["content"]
    ]
    assert "after" in texts


def test_stream_replays_after_last_event_id() -> None:
    api, sid = _open({"a": [message("done")]})
    api.send_events(sid, _msg())
    full = [e["id"] for e in api.stream_events(sid)]
    rest = [e["id"] for e in api.stream_events(sid, last_event_id=full[1])]
    assert rest == full[2:]


def test_drop_stream_after_truncates_once_then_recovers() -> None:
    api = FakeQoder({"a": [message("done")]}, drop_stream_after=2)
    sid = api.create_session(agent_id="a", agent_version=1, environment_id="env")["id"]
    api.send_events(sid, _msg())
    first = [e["id"] for e in api.stream_events(sid)]
    assert len(first) == 2
    rest = [e["id"] for e in api.stream_events(sid, last_event_id=first[-1])]
    assert rest  # the drop was a one-shot; reconnection sees the remainder
    assert first[-1] not in rest  # no duplication across the reconnect


def test_script_exhaustion_emits_plain_idle() -> None:
    api, sid = _open({"a": [message("one")]})
    api.send_events(sid, _msg())
    api.send_events(sid, _msg())  # second turn, script already spent
    assert api.list_events(sid)[-1]["stop_reason"] == {"type": "end_turn"}


def test_cancel_and_archive_are_recorded() -> None:
    api, sid = _open({"a": [thinking()]})
    api.send_events(sid, _msg())
    api.cancel(sid)
    api.archive(sid)
    rec = api.session(sid)
    assert rec.cancels == 1 and rec.archives == 1
