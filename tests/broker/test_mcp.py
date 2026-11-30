"""McpSession tests: offline MockTransport, no network or Moomoo calls.

Response bodies are provisional fixtures, not live server captures.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from foundry.broker.mcp import (
    MCP_READ_TOOLS,
    McpAuthError,
    McpConfigurationError,
    McpHttpError,
    McpProtocolError,
    McpSession,
    ToolNotAllowedError,
)

NOW = datetime(2026, 11, 19, 15, 0, tzinfo=UTC)
# Moomoo publishes this in https://mcp.moomoo.com/.well-known/oauth-authorization-server.
TOKEN_ENDPOINT = "https://webapi.moomoo.com/oauth2/token"


def _token_file(tmp_path: Path, **overrides: object) -> Path:
    payload: dict[str, object] = {
        "client_id": "client-1",
        "token_endpoint": TOKEN_ENDPOINT,
        "access_token": "access-1",
        "token_type": "Bearer",
        "scope": "quote:read trade:read",
        "refresh_token": "refresh-1",
    }
    payload.update(overrides)
    path = tmp_path / "moomoo_read.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _session(path: Path, handler, clock=NOW) -> McpSession:
    return McpSession(
        path,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock,
    )


def _rpc(body: dict[str, object], result: dict[str, object], **kwargs: object) -> httpx.Response:
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}, **kwargs
    )


def _initialize(body: dict[str, object]) -> httpx.Response:
    return _rpc(
        body,
        {"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake"}},
        headers={"mcp-session-id": "session-1"},
    )


def _no_http(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected HTTP request to {request.url}")


def test_call_performs_initialize_notification_and_structured_call(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    seen: list[tuple[str | None, str | None, str | None, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(
            (
                body.get("method"),
                request.headers.get("authorization"),
                request.headers.get("mcp-session-id"),
                body,
            )
        )
        if body.get("method") == "initialize":
            return _initialize(body)
        if body.get("method") == "notifications/initialized":
            return httpx.Response(202)
        if body.get("method") == "tools/call":
            return _rpc(body, {"structuredContent": {"ok": True}})
        raise AssertionError(body)

    with _session(path, handler) as session:
        assert session.call("sim_trade_account_list", {"acc_id": "paper-1"}) == {"ok": True}

    assert [entry[0] for entry in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert seen[0][3]["params"]["protocolVersion"] == "2025-06-18"
    assert seen[0][1] == "Bearer access-1"
    assert seen[1][2] == "session-1"
    assert seen[2][2] == "session-1"
    assert seen[2][3]["params"] == {
        "name": "sim_trade_account_list",
        "arguments": {"acc_id": "paper-1"},
    }


def test_sse_response_selects_the_exact_request_id(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        if calls == 1:
            return _initialize(body)
        if calls == 2:
            return httpx.Response(202)
        event = "\n\n".join(
            [
                ": keepalive",
                'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}',
                'data: {"jsonrpc":"2.0","id":999,"result":{"wrong":true}}',
                'data: {"jsonrpc":"2.0","id":2,"result":{"content":'
                '[{"type":"text","text":"{\\"cash\\": 123.5}"}]}}',
            ]
        )
        return httpx.Response(
            200, text=event + "\n\n", headers={"content-type": "text/event-stream"}
        )

    with _session(path, handler) as session:
        assert session.call("sim_trade_cash_info", {}) == {"cash": 123.5}


def test_tools_list_follows_cursor_pagination(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    cursors: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            cursors.append(body["params"].get("cursor"))
            page = len(cursors)
            if page == 1:
                return _rpc(
                    body,
                    {"tools": [{"name": "a"}], "nextCursor": "cursor-1"},
                )
            if page == 2:
                return _rpc(
                    body,
                    {"tools": [{"name": "b"}], "nextCursor": "cursor-2"},
                )
            return _rpc(body, {"tools": [{"name": "c"}]})
        raise AssertionError(method)

    with _session(path, handler) as session:
        assert [tool["name"] for tool in session.tools()] == ["a", "b", "c"]
    assert cursors == [None, "cursor-1", "cursor-2"]


def test_write_and_unknown_tools_are_refused_before_http(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    with _session(path, _no_http) as session:
        with pytest.raises(ToolNotAllowedError):
            session.call("sim_trade_input_order", {"acc_id": "paper-1"})
        with pytest.raises(ToolNotAllowedError):
            session.call("sim_trade_cancel_order", {"order_id": "B1"})
        with pytest.raises(ToolNotAllowedError):
            session.call("trading_order_place", {})
    forbidden = {
        "sim_trade_input_order",
        "sim_trade_cancel_order",
        "sim_trade_modify_order",
        "trading_order_place",
        "crypto_account_create_order",
    }
    assert forbidden.isdisjoint(MCP_READ_TOOLS)


@pytest.mark.parametrize(
    "scope",
    [
        "quote:read",
        "quote:read trade:read trade:write",
        "quote:read trade:read admin",
        "quote:read trade:read accid:123 trade:write",
        "quote:read trade:read accid:abc",
        "quote:read trade:read accid:*",
    ],
)
def test_bad_or_unknown_scopes_are_refused_before_http(tmp_path: Path, scope: str) -> None:
    path = _token_file(tmp_path, scope=scope)
    with pytest.raises(McpConfigurationError):
        _session(path, _no_http)


def test_trade_write_scope_is_refused_even_when_read_scopes_are_present(
    tmp_path: Path,
) -> None:
    path = _token_file(tmp_path, scope="trade:write quote:read trade:read")
    with pytest.raises(McpConfigurationError):
        _session(path, _no_http)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://evil.example/oauth2/token",
        "https://mcp.moomoo.com/oauth2/token",
        "http://webapi.moomoo.com/oauth2/token",
        "https://webapi.moomoo.com:8443/oauth2/token",
        "https://user:pass@webapi.moomoo.com/oauth2/token",
        "https://webapi.moomoo.com/oauth2/token?next=https://evil.example",
    ],
)
def test_token_endpoint_must_be_the_pinned_https_moomoo_origin(
    tmp_path: Path, endpoint: str
) -> None:
    path = _token_file(tmp_path, token_endpoint=endpoint)
    with pytest.raises(McpConfigurationError):
        _session(path, _no_http)


def test_token_file_must_not_be_group_or_world_readable(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    os.chmod(path, 0o644)
    with pytest.raises(McpConfigurationError):
        _session(path, _no_http)


def test_injected_client_must_not_follow_redirects(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    client = httpx.Client(transport=httpx.MockTransport(_no_http), follow_redirects=True)
    try:
        with pytest.raises(ValueError):
            McpSession(path, client=client, clock=lambda: NOW)
    finally:
        client.close()


def test_refresh_on_401_retries_once_and_persists_atomically(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    tool_calls: list[str | None] = []
    token_calls: list[dict[str, list[str]]] = []
    first_tool = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_tool
        if request.url.path == "/oauth2/token":
            token_calls.append(parse_qs(request.content.decode()))
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "refresh_token": "refresh-2",
                    "token_type": "Bearer",
                    "scope": "quote:read trade:read",
                    "expires_in": 3600,
                },
            )
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls.append(request.headers.get("authorization"))
        if first_tool:
            first_tool = False
            return httpx.Response(401)
        return _rpc(body, {"structuredContent": {"cash": 10.0}})

    with _session(path, handler) as session:
        assert session.call("sim_trade_cash_info", {}) == {"cash": 10.0}

    assert tool_calls == ["Bearer access-1", "Bearer access-2"]
    assert len(token_calls) == 1
    assert token_calls[0]["grant_type"] == ["refresh_token"]
    assert token_calls[0]["refresh_token"] == ["refresh-1"]
    assert token_calls[0]["client_id"] == ["client-1"]
    assert token_calls[0]["scope"] == ["quote:read trade:read"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["access_token"] == "access-2"
    assert saved["refresh_token"] == "refresh-2"
    assert saved["scope"] == "quote:read trade:read"
    assert saved["expires_at"] > NOW.timestamp()
    assert (os.stat(path).st_mode & 0o777) == 0o600


def test_a_second_401_fails_without_another_refresh(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    token_calls = 0
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, tool_calls
        if request.url.path == "/oauth2/token":
            token_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "token_type": "Bearer",
                    "scope": "quote:read trade:read",
                },
            )
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls += 1
        return httpx.Response(401)

    with _session(path, handler) as session, pytest.raises(McpAuthError):
        session.call("sim_trade_cash_info", {})
    assert token_calls == 1
    assert tool_calls == 2


@pytest.mark.parametrize(
    "scope",
    ["quote:read trade:read trade:write", "quote:read", "quote:read trade:read admin"],
)
def test_refresh_scope_widening_is_refused_and_not_persisted(tmp_path: Path, scope: str) -> None:
    path = _token_file(tmp_path)
    before = path.read_text(encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "token_type": "Bearer",
                    "scope": scope,
                },
            )
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(401)

    with _session(path, handler) as session, pytest.raises(McpConfigurationError):
        session.call("sim_trade_cash_info", {})
    assert path.read_text(encoding="utf-8") == before


def test_expired_token_refreshes_before_the_first_request(tmp_path: Path) -> None:
    path = _token_file(tmp_path, expires_at=NOW.timestamp() - 1)
    token_calls = 0
    authorizations: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.path == "/oauth2/token":
            token_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "token_type": "Bearer",
                    "scope": "quote:read trade:read",
                    "expires_in": 3600,
                },
            )
        authorizations.append(request.headers.get("authorization"))
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        return _rpc(body, {"structuredContent": {}})

    with _session(path, handler) as session:
        session.call("sim_trade_account_list", {})
    assert token_calls == 1
    assert authorizations[0] == "Bearer access-2"


def test_no_retry_on_server_error_and_no_secret_in_the_error(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        tool_calls += 1
        return httpx.Response(500, text="access-1 refresh-1")

    with _session(path, handler) as session, pytest.raises(McpHttpError) as caught:
        session.call("sim_trade_cash_info", {})
    assert tool_calls == 1
    assert "access-1" not in str(caught.value)
    assert "refresh-1" not in str(caught.value)


def test_redirects_are_refused(tmp_path: Path) -> None:
    path = _token_file(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(302, headers={"location": "https://evil.example/"})

    with _session(path, handler) as session, pytest.raises(McpAuthError):
        session.call("sim_trade_cash_info", {})


@pytest.mark.parametrize(
    "result",
    [
        {"isError": True, "structuredContent": {"cash": 1.0}},
        {"isError": "false", "structuredContent": {"cash": 1.0}},
        {"content": [{"type": "text", "text": "{}"}, {"type": "text", "text": "{}"}]},
        {"content": [{"type": "text", "text": "[]"}]},
        {"content": [{"type": "json", "text": "{}"}]},
        {"structuredContent": [1, 2]},
        {"isError": False},
    ],
)
def test_bad_tool_results_fail_closed(tmp_path: Path, result: dict[str, object]) -> None:
    path = _token_file(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        return _rpc(body, result)

    with _session(path, handler) as session, pytest.raises(McpProtocolError):
        session.call("sim_trade_cash_info", {})


def test_jsonrpc_error_and_id_mismatch_fail_closed(tmp_path: Path) -> None:
    path = _token_file(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if body["params"]["name"] == "sim_trade_cash_info":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": -32000, "message": "boom"},
                },
            )
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 999, "result": {"structuredContent": {}}}
        )

    with _session(path, handler) as session, pytest.raises(McpProtocolError):
        session.call("sim_trade_cash_info", {})
    with _session(path, handler) as session, pytest.raises(McpProtocolError):
        session.call("sim_trade_account_list", {})


def test_non_finite_json_numbers_are_rejected(tmp_path: Path) -> None:
    path = _token_file(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            content=(b'{"jsonrpc":"2.0","id":2,"result":{"structuredContent":{"cash":NaN}}}'),
            headers={"content-type": "application/json"},
        )

    with _session(path, handler) as session, pytest.raises(McpProtocolError):
        session.call("sim_trade_cash_info", {})


@pytest.mark.parametrize("version", [None, "1.0", 2.0])
def test_invalid_jsonrpc_version_is_rejected(tmp_path: Path, version) -> None:
    path = _token_file(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return _initialize(body)
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200, json={"jsonrpc": version, "id": body["id"], "result": {"structuredContent": {}}}
        )

    with _session(path, handler) as session, pytest.raises(McpProtocolError):
        session.call("sim_trade_cash_info", {})


def test_missing_refresh_token_reports_an_auth_error(tmp_path: Path) -> None:
    path = _token_file(tmp_path)
    path.write_text(
        json.dumps(
            {
                "client_id": "client-1",
                "token_endpoint": TOKEN_ENDPOINT,
                "access_token": "access-1",
                "token_type": "Bearer",
                "scope": "quote:read trade:read",
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o600)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(401)

    with _session(path, handler) as session, pytest.raises(McpAuthError):
        session.call("sim_trade_cash_info", {})


def test_account_grant_scopes_are_accepted_alongside_read_scopes(tmp_path: Path) -> None:
    # Moomoo adds one accid:<digits> grant per authorized account (seen at sign-in, 19 Nov).
    path = _token_file(
        tmp_path, scope="quote:read trade:read accid:283726816558097095 accid:283726798233133677"
    )
    _session(path, _no_http)


def test_refresh_persists_the_account_grants_the_refreshed_token_carries(tmp_path: Path) -> None:
    path = _token_file(tmp_path, scope="quote:read trade:read accid:222 accid:111")
    first_tool = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_tool
        if request.url.path == "/oauth2/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "access-2",
                    "token_type": "Bearer",
                    "scope": "accid:222 trade:read accid:111 quote:read",
                },
            )
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return _initialize(body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if first_tool:
            first_tool = False
            return httpx.Response(401)
        return _rpc(body, {"structuredContent": {"cash": 10.0}})

    with _session(path, handler) as session:
        assert session.call("sim_trade_cash_info", {}) == {"cash": 10.0}

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["scope"] == "quote:read trade:read accid:111 accid:222"
    # The persisted file still loads, with the account grants intact.
    _session(path, _no_http)
