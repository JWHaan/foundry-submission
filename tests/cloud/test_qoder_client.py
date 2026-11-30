"""HttpQoderClient against httpx.MockTransport. No network."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from foundry.cloud.api import DEFAULT_BASE_URL, QoderAPI, QoderError, QoderUnavailable, SessionBusy
from foundry.cloud.client import HttpQoderClient

TOKEN = "pt-secret-token-value"
SID = "sess_123"


def _error(status: int, etype: str, message: str, **headers: str) -> httpx.Response:
    body = {
        "type": "error",
        "request_id": "req-abc",
        "error": {"type": etype, "message": message},
    }
    return httpx.Response(status, json=body, headers=headers)


class Recorder:
    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make(
    handler: Callable[[httpx.Request], httpx.Response], **kwargs: object
) -> tuple[HttpQoderClient, Recorder, list[float]]:
    rec = Recorder(handler)
    waits: list[float] = []
    client = HttpQoderClient(
        TOKEN, transport=httpx.MockTransport(rec), sleep=waits.append, **kwargs
    )
    return client, rec, waits


def test_implements_protocol() -> None:
    client, _, _ = make(lambda r: httpx.Response(200, json={}))
    api: QoderAPI = client
    assert api is client


def test_auth_header_and_token_hidden() -> None:
    client, rec, _ = make(lambda r: _error(404, "not_found_error", "Session not found"))
    with pytest.raises(QoderError) as info:
        client.get_session(SID)
    assert rec.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert str(rec.requests[0].url) == f"{DEFAULT_BASE_URL}/sessions/{SID}"
    assert "Content-Type" not in rec.requests[0].headers
    assert TOKEN not in repr(client)
    assert TOKEN not in str(info.value)
    assert TOKEN not in repr(info.value)


def test_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QODER_ACCESS_TOKEN", "pt-from-env")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(200, json={"id": SID})

    client = HttpQoderClient(transport=httpx.MockTransport(handler))
    client.get_session(SID)
    assert seen == ["Bearer pt-from-env"]


def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QODER_ACCESS_TOKEN", raising=False)
    with pytest.raises(ValueError):
        HttpQoderClient()


def test_create_session_body() -> None:
    client, rec, _ = make(lambda r: httpx.Response(200, json={"id": SID, "status": "idle"}))
    out = client.create_session(
        agent_id="agent_1",
        agent_version=3,
        environment_id="env_1",
        vault_ids=["vault_1"],
        title="Researcher",
        metadata={"seat": "researcher"},
    )
    assert out["id"] == SID
    req = rec.requests[0]
    assert req.method == "POST"
    assert req.url.path.endswith("/sessions")
    assert req.headers["Content-Type"] == "application/json"
    assert json.loads(req.content) == {
        "agent": {"type": "agent", "id": "agent_1", "version": 3},
        "environment_id": "env_1",
        "vault_ids": ["vault_1"],
        "title": "Researcher",
        "metadata": {"seat": "researcher"},
    }


def test_create_session_omits_empty_optionals() -> None:
    client, rec, _ = make(lambda r: httpx.Response(200, json={"id": SID}))
    client.create_session(agent_id="agent_1", agent_version=1, environment_id="env_1")
    assert json.loads(rec.requests[0].content) == {
        "agent": {"type": "agent", "id": "agent_1", "version": 1},
        "environment_id": "env_1",
    }


def test_send_events_returns_data() -> None:
    sent = [{"type": "user.message", "content": [{"type": "text", "text": "hi"}]}]
    client, rec, _ = make(
        lambda r: httpx.Response(200, json={"data": [{"id": "evt_1", **sent[0]}]})
    )
    out = client.send_events(SID, sent)
    assert out == [{"id": "evt_1", **sent[0]}]
    assert json.loads(rec.requests[0].content) == {"events": sent}
    assert rec.requests[0].url.path.endswith(f"/sessions/{SID}/events")


def test_list_events_paginates_three_pages() -> None:
    pages = {
        None: ({"data": [{"id": "e1"}, {"id": "e2"}], "next_page": "p2", "has_more": True}),
        "p2": ({"data": [{"id": "e3"}], "next_page": "p3", "has_more": True}),
        "p3": ({"data": [{"id": "e4"}], "next_page": None, "has_more": False}),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=pages[request.url.params.get("page")])

    client, rec, _ = make(handler)
    events = client.list_events(SID)
    assert [e["id"] for e in events] == ["e1", "e2", "e3", "e4"]
    assert len(rec.requests) == 3
    for req in rec.requests:
        assert req.url.params["order"] == "asc"
        assert req.url.params["limit"] == "100"
    assert "page" not in rec.requests[0].url.params
    assert [r.url.params.get("page") for r in rec.requests[1:]] == ["p2", "p3"]


SSE_BODY = (
    ": heartbeat\n"
    "\n"
    "id: evt_1\n"
    "event: user.message\n"
    'data: {"id":"evt_1","type":"user.message"}\n'
    "\n"
    "id: evt_2\n"
    "event: event_start\n"
    'data: {"event":{"id":"evt_2","type":"agent.message"},"type":"event_start"}\n'
    "\n"
    "id: evt_2\n"
    "event: event_delta\n"
    'data: {"delta":{},"event_id":"evt_2","type":"event_delta"}\n'
    "\n"
    ": heartbeat\n"
    "id: evt_2\n"
    "event: agent.message\n"
    'data: {"id":"evt_2","type":"agent.message",\n'
    'data: "content":[{"type":"text","text":"a\\nb"}]}\n'
    "\n"
    "id: evt_3\r\n"
    "event: session.status_idle\r\n"
    'data:{"id":"evt_3","type":"session.status_idle"}\r\n'
    "\r\n"
)


def test_stream_events_parses_sse() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=SSE_BODY.encode(), headers={"Content-Type": "text/event-stream"}
        )

    client, rec, _ = make(handler)
    events = list(client.stream_events(SID, last_event_id="evt_0"))
    assert events == [
        {"id": "evt_1", "type": "user.message"},
        {"id": "evt_2", "type": "agent.message", "content": [{"type": "text", "text": "a\nb"}]},
        {"id": "evt_3", "type": "session.status_idle"},
    ]
    req = rec.requests[0]
    assert req.url.path.endswith(f"/sessions/{SID}/events/stream")
    assert req.headers["Accept"] == "text/event-stream"
    assert req.headers["Last-Event-ID"] == "evt_0"
    assert "event_deltas[]" not in req.url.params


def test_stream_events_without_cursor_and_initial_retry() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return _error(503, "api_error", "try again")
        return httpx.Response(200, content=b'data: {"type":"x"}\n\n')

    client, rec, waits = make(handler)
    assert list(client.stream_events(SID)) == [{"type": "x"}]
    assert "Last-Event-ID" not in rec.requests[0].headers
    assert waits == [0.5]


def test_409_session_busy_no_retry() -> None:
    client, rec, waits = make(
        lambda r: _error(409, "invalid_request_error", "Session is currently processing a turn.")
    )
    with pytest.raises(SessionBusy) as info:
        client.send_events(SID, [{"type": "user.message", "content": []}])
    assert info.value.status == 409
    assert "req-abc" in str(info.value)
    assert len(rec.requests) == 1
    assert waits == []


def test_503_on_get_retried_then_succeeds() -> None:
    responses = [
        _error(503, "api_error", "down"),
        _error(500, "api_error", "down"),
        httpx.Response(200, json={"id": SID, "status": "idle"}),
    ]
    client, rec, waits = make(lambda r: responses.pop(0))
    assert client.get_session(SID)["status"] == "idle"
    assert len(rec.requests) == 3
    assert waits == [0.5, 1.0]


def test_read_timeout_on_get_retried() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={"id": SID})

    client, _, waits = make(handler)
    assert client.get_session(SID) == {"id": SID}
    assert waits == [0.5]


def test_503_on_post_events_not_retried() -> None:
    client, rec, waits = make(lambda r: _error(503, "api_error", "down"))
    with pytest.raises(QoderUnavailable) as info:
        client.send_events(SID, [{"type": "user.message", "content": []}])
    assert info.value.status == 503
    assert len(rec.requests) == 1
    assert waits == []


def test_read_timeout_on_post_not_retried() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client, rec, waits = make(handler)
    with pytest.raises(QoderUnavailable):
        client.send_events(SID, [{"type": "user.message", "content": []}])
    assert len(rec.requests) == 1
    assert waits == []


def test_connect_error_on_post_retried() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"data": [{"id": "evt_1"}]})

    client, rec, waits = make(handler)
    assert client.send_events(SID, [{"type": "user.message"}]) == [{"id": "evt_1"}]
    assert len(rec.requests) == 2
    assert waits == [0.5]


def test_429_on_post_retried_honouring_retry_after() -> None:
    responses = [
        _error(429, "rate_limit_error", "slow down", **{"Retry-After": "7"}),
        _error(429, "rate_limit_error", "slow down", **{"Retry-After": "120"}),
        _error(429, "rate_limit_error", "slow down"),
        httpx.Response(200, json={"data": []}),
    ]
    client, rec, waits = make(lambda r: responses.pop(0))
    assert client.send_events(SID, [{"type": "user.message"}]) == []
    assert len(rec.requests) == 4
    assert waits == [7.0, 30.0, 2.0]  # Retry-After, capped, then backoff 0.5 * 2**2


def test_4xx_raises_qoder_error_without_retry() -> None:
    client, rec, waits = make(lambda r: _error(400, "invalid_request_error", "bad field"))
    with pytest.raises(QoderError) as info:
        client.get_session(SID)
    assert not isinstance(info.value, QoderUnavailable | SessionBusy)
    assert info.value.status == 400
    assert info.value.error_type == "invalid_request_error"
    assert "bad field" in info.value.message
    assert "request_id=req-abc" in info.value.message
    assert len(rec.requests) == 1
    assert waits == []


def test_feature_not_available_not_retried() -> None:
    client, rec, _ = make(lambda r: _error(503, "feature_not_available", "beta off"))
    with pytest.raises(QoderError) as info:
        client.get_session(SID)
    assert not isinstance(info.value, QoderUnavailable)
    assert len(rec.requests) == 1


def test_exhausted_retries_raise_unavailable() -> None:
    client, rec, waits = make(lambda r: _error(502, "api_error", "bad gateway"), max_attempts=3)
    with pytest.raises(QoderUnavailable) as info:
        client.get_session(SID)
    assert info.value.status == 502
    assert len(rec.requests) == 3
    assert waits == [0.5, 1.0]


def test_exhausted_connect_errors_raise_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client, rec, _ = make(handler)
    with pytest.raises(QoderUnavailable) as info:
        client.cancel(SID)
    assert info.value.status == 0
    assert len(rec.requests) == 4
    assert TOKEN not in str(info.value)


def test_non_json_error_body() -> None:
    client, _, _ = make(lambda r: httpx.Response(403, text="<html>nope</html>"))
    with pytest.raises(QoderError) as info:
        client.get_session(SID)
    assert info.value.status == 403
    assert info.value.error_type == "http_error"


def test_cancel_and_archive() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cancel"):
            return httpx.Response(202, json={"id": SID, "status": "canceling"})
        return httpx.Response(200, json={"id": SID, "archived_at": "2026-01-01T00:00:00Z"})

    with make(handler)[0] as client:
        assert client.cancel(SID) is None
        assert client.archive(SID) is None
