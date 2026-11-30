"""Read-only MCP client for the Moomoo HTTP endpoint.

Promoted from ``archive/moomoo_read_probe.py`` (Spike 0b): token-file OAuth renewal only (no
login UI), a pinned read-tool allowlist, strict JSON-RPC parsing and a single
refresh attempt on HTTP 401. Bearer and refresh tokens are only ever sent to
the pinned Moomoo origin; redirects are refused.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from foundry.core.errors import FoundryError

MCP_ENDPOINT = "https://mcp.moomoo.com/mcp"
MCP_HOST = "mcp.moomoo.com"
#: Moomoo's authorization server publishes its token endpoint on this host
#: (https://mcp.moomoo.com/.well-known/oauth-authorization-server, verified 2026-11-19).
TOKEN_HOST = "webapi.moomoo.com"
REQUIRED_SCOPES = frozenset({"quote:read", "trade:read"})
#: Moomoo also grants one ``accid:<digits>`` scope per authorized account. Those name
#: accounts, not permissions, so they are allowed; every other extra scope is refused.
_ACCOUNT_SCOPE = re.compile(r"accid:[0-9]{1,32}")

#: Read-only tools this client may call. Every order placement, modification,
#: cancellation and real-money/crypto tool is absent on purpose.
MCP_READ_TOOLS = frozenset(
    {
        "quote_stock_quote",
        "quote_cur_kline",
        "quote_order_book",
        "quote_market_snapshot",
        "sim_trade_account_list",
        "sim_trade_position_list",
        "sim_trade_history_order_list",
        "sim_trade_cash_info",
    }
)

MAX_RESPONSE_BYTES = 8_000_000
MAX_SSE_EVENTS = 1_000
MAX_TOOL_PAGES = 100
MAX_SESSION_ID_LENGTH = 256
REFRESH_SKEW_SECONDS = 30.0


class McpError(FoundryError):
    """Base class for expected MCP failures."""


class McpConfigurationError(McpError):
    """The token file or the injected client is unusable."""


class McpAuthError(McpError):
    """The endpoint rejected the token, or renewal is unavailable."""


class McpHttpError(McpError):
    """The endpoint returned an unexpected HTTP status."""


class McpProtocolError(McpError):
    """The response is not a valid, unambiguous JSON-RPC message."""


class ToolNotAllowedError(McpError):
    """The requested tool is not on the read-only allowlist."""


@dataclass(frozen=True, slots=True, repr=False)
class _TokenState:
    access_token: str
    refresh_token: str | None
    client_id: str
    token_endpoint: str
    scope: frozenset[str]
    expires_at: float | None


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value:
        raise McpConfigurationError(f"token file {name} must be a nonblank string")
    return value


def _parse_scope(value: object) -> frozenset[str]:
    if type(value) is not str:
        raise McpConfigurationError("token scope must be a string")
    parts = value.split()
    if len(parts) != len(set(parts)):
        raise McpConfigurationError("token scope must not repeat scopes")
    scopes = frozenset(parts)
    permissions = {p for p in scopes if not _ACCOUNT_SCOPE.fullmatch(p)}
    if permissions != REQUIRED_SCOPES:
        raise McpConfigurationError(
            "token scope must be exactly quote:read trade:read (plus accid: account grants)"
        )
    return scopes


def _token_endpoint(value: object) -> str:
    if type(value) is not str or not value:
        raise McpConfigurationError("token file token_endpoint must be a nonblank string")
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or parts.hostname != TOKEN_HOST
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise McpConfigurationError("token_endpoint must be the pinned HTTPS Moomoo origin")
    return value


def _token_type(value: object) -> None:
    if value is not None and (type(value) is not str or value.lower() != "bearer"):
        raise McpConfigurationError("token_type must be Bearer")


def _load_token(path: Path) -> _TokenState:
    if not path.exists():
        raise McpConfigurationError(f"token file does not exist: {path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise McpConfigurationError("token file must not be group- or world-accessible")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise McpConfigurationError("token file is not readable JSON") from None
    if type(raw) is not dict:
        raise McpConfigurationError("token file must contain a JSON object")
    _token_type(raw.get("token_type"))
    expires_at: float | None = None
    if "expires_at" in raw:
        value = raw["expires_at"]
        if type(value) is bool or type(value) not in (int, float):
            raise McpConfigurationError("token expires_at must be a finite epoch number")
        expires_at = float(value)
        if not math.isfinite(expires_at):
            raise McpConfigurationError("token expires_at must be a finite epoch number")
    refresh = raw.get("refresh_token")
    if refresh is not None and (type(refresh) is not str or not refresh):
        raise McpConfigurationError("token refresh_token must be a nonblank string")
    return _TokenState(
        access_token=_text(raw.get("access_token"), "access_token"),
        refresh_token=refresh,
        client_id=_text(raw.get("client_id"), "client_id"),
        token_endpoint=_token_endpoint(raw.get("token_endpoint")),
        scope=_parse_scope(raw.get("scope")),
        expires_at=expires_at,
    )


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant {value}")


def _json_value(raw: bytes | str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise McpProtocolError("response body is not valid JSON") from None


def _content_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _bounded_content(response: httpx.Response) -> bytes:
    content = response.content
    if len(content) > MAX_RESPONSE_BYTES:
        raise McpProtocolError("response exceeds the size limit")
    return content


def _sse_payloads(text: str) -> list[str]:
    payloads: list[str] = []
    data: list[str] = []
    for line in text.splitlines():
        if not line:
            if data:
                payloads.append("\n".join(data))
                data = []
                if len(payloads) > MAX_SSE_EVENTS:
                    raise McpProtocolError("SSE response has too many events")
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        payloads.append("\n".join(data))
    if len(payloads) > MAX_SSE_EVENTS:
        raise McpProtocolError("SSE response has too many events")
    if not payloads:
        raise McpProtocolError("SSE response contains no data events")
    return payloads


class McpSession:
    """One MCP session over the pinned read-only Moomoo endpoint.

    Construction performs no network I/O. The first ``tools`` or ``call``
    performs ``initialize``, ``notifications/initialized`` and then the
    requested method. The token file is the only credential source.
    """

    def __init__(
        self,
        token_file: Path,
        *,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(token_file, Path):
            raise TypeError("token_file must be an explicit pathlib.Path")
        if transport is not None and client is not None:
            raise ValueError("pass either transport or client, not both")
        if client is not None and client.follow_redirects:
            raise ValueError("injected client must not follow redirects")
        self._clock = clock or _now_utc
        self._token_file = token_file
        self._token = _load_token(token_file)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            transport=transport, timeout=60.0, follow_redirects=False
        )
        self._headers = {
            "authorization": f"Bearer {self._token.access_token}",
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        }
        self._request_id = 0
        self._initialized = False
        self._closed = False

    def __repr__(self) -> str:
        return "<McpSession>"

    def __enter__(self) -> McpSession:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._owns_client:
                self._client.close()

    def _now(self) -> datetime:
        now = self._clock()
        if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
            raise McpConfigurationError("clock must return a timezone-aware datetime")
        return now

    def _expired(self) -> bool:
        expires_at = self._token.expires_at
        if expires_at is None:
            return False
        return self._now().timestamp() >= expires_at - REFRESH_SKEW_SECONDS

    def _persist(self, token: _TokenState) -> None:
        payload: dict[str, Any] = {
            "client_id": token.client_id,
            "token_endpoint": token.token_endpoint,
            "access_token": token.access_token,
            "token_type": "Bearer",
            "scope": " ".join((*sorted(REQUIRED_SCOPES), *sorted(token.scope - REQUIRED_SCOPES))),
        }
        if token.refresh_token is not None:
            payload["refresh_token"] = token.refresh_token
        if token.expires_at is not None:
            payload["expires_at"] = token.expires_at
        parent = self._token_file.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".moomoo-token-", dir=parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._token_file)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise McpConfigurationError("cannot persist the refreshed token") from None
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)

    def _refresh(self) -> None:
        refresh_token = self._token.refresh_token
        if refresh_token is None:
            raise McpAuthError("no refresh token; rerun the read-only probe login")
        try:
            response = self._client.post(
                self._token.token_endpoint,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self._token.client_id,
                    "scope": "quote:read trade:read",
                },
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise McpAuthError("token refresh transport failed") from None
        if response.is_redirect or 300 <= response.status_code < 400:
            raise McpAuthError("token refresh redirect refused")
        if response.status_code != 200:
            raise McpAuthError(f"token refresh returned HTTP {response.status_code}")
        if _content_type(response) != "application/json":
            raise McpProtocolError("token refresh response is not JSON")
        raw = _json_value(_bounded_content(response))
        if type(raw) is not dict:
            raise McpProtocolError("token refresh response is not an object")
        _token_type(raw.get("token_type"))
        access_token = _text(raw.get("access_token"), "access_token")
        scope = _parse_scope(raw.get("scope"))
        new_refresh = refresh_token
        if "refresh_token" in raw:
            value = raw["refresh_token"]
            if type(value) is not str or not value:
                raise McpProtocolError("refreshed refresh_token must be a nonblank string")
            new_refresh = value
        expires_at: float | None = None
        if "expires_in" in raw:
            value = raw["expires_in"]
            if type(value) is bool or type(value) not in (int, float):
                raise McpProtocolError("expires_in must be a finite positive number")
            seconds = float(value)
            if not math.isfinite(seconds) or seconds <= 0:
                raise McpProtocolError("expires_in must be a finite positive number")
            expires_at = self._now().timestamp() + seconds
        token = _TokenState(
            access_token=access_token,
            refresh_token=new_refresh,
            client_id=self._token.client_id,
            token_endpoint=self._token.token_endpoint,
            scope=scope,
            expires_at=expires_at,
        )
        self._persist(token)
        self._token = token
        self._headers["authorization"] = f"Bearer {token.access_token}"

    def _capture_session_id(self, response: httpx.Response) -> None:
        value = response.headers.get("mcp-session-id")
        if value is None:
            return
        if (
            not value
            or len(value) > MAX_SESSION_ID_LENGTH
            or any(not character.isprintable() for character in value)
        ):
            raise McpProtocolError("mcp-session-id header is malformed")
        self._headers["mcp-session-id"] = value

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        if self._closed:
            raise McpError("session is closed")
        refreshed = False
        if self._expired():
            self._refresh()
            refreshed = True
        try:
            response = self._client.post(MCP_ENDPOINT, headers=self._headers, json=payload)
        except httpx.HTTPError:
            raise McpHttpError("MCP transport failed") from None
        if response.status_code == 401:
            if refreshed:
                raise McpAuthError("MCP endpoint rejected the token")
            self._refresh()
            refreshed = True
            try:
                response = self._client.post(MCP_ENDPOINT, headers=self._headers, json=payload)
            except httpx.HTTPError:
                raise McpHttpError("MCP transport failed") from None
            if response.status_code == 401:
                raise McpAuthError("MCP endpoint rejected the refreshed token")
        self._capture_session_id(response)
        if response.is_redirect or 300 <= response.status_code < 400:
            raise McpAuthError("MCP redirect refused")
        if not 200 <= response.status_code < 300:
            raise McpHttpError(f"MCP request returned HTTP {response.status_code}")
        return response

    def _messages(self, response: httpx.Response) -> list[dict[str, Any]]:
        content = _bounded_content(response)
        content_type = _content_type(response)
        if content_type == "text/event-stream":
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                raise McpProtocolError("SSE response is not UTF-8") from None
            payloads = _sse_payloads(text)
        elif content_type == "application/json":
            payloads = [content]
        else:
            raise McpProtocolError("unexpected MCP content type")
        messages: list[dict[str, Any]] = []
        for payload in payloads:
            message = _json_value(payload)
            if type(message) is not dict:
                raise McpProtocolError("JSON-RPC message must be an object")
            messages.append(message)
        return messages

    def _response_message(self, response: httpx.Response, request_id: int) -> dict[str, Any]:
        matches: list[dict[str, Any]] = []
        for message in self._messages(response):
            if message.get("jsonrpc") != "2.0":
                raise McpProtocolError("JSON-RPC version must be 2.0")
            if "id" not in message:
                continue
            message_id = message["id"]
            if type(message_id) is not int:
                raise McpProtocolError("JSON-RPC id must be an integer")
            if message_id == request_id:
                matches.append(message)
        if len(matches) != 1:
            raise McpProtocolError("JSON-RPC response id does not match the request")
        message = matches[0]
        if "error" in message:
            raise McpProtocolError("JSON-RPC error response")
        return message

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._request_id += 1
        request_id = self._request_id
        response = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        message = self._response_message(response, request_id)
        result = message.get("result")
        if type(result) is not dict:
            raise McpProtocolError("JSON-RPC result must be an object")
        return result

    def _notify(self, method: str) -> None:
        self._post({"jsonrpc": "2.0", "method": method})

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "foundry-broker-reader", "version": "0"},
            },
        )
        self._notify("notifications/initialized")
        self._initialized = True

    def tools(self) -> list[dict[str, Any]]:
        """Return every catalog tool, following ``nextCursor`` to exhaustion."""

        self._ensure_initialized()
        tools: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(MAX_TOOL_PAGES):
            params = {} if cursor is None else {"cursor": cursor}
            result = self._rpc("tools/list", params)
            page = result.get("tools")
            if type(page) is not list:
                raise McpProtocolError("tools/list result is missing a tools list")
            for tool in page:
                if type(tool) is not dict:
                    raise McpProtocolError("tools/list entry must be an object")
                name = tool.get("name")
                if type(name) is not str or not name:
                    raise McpProtocolError("tools/list entry is missing a name")
                if name in seen_names:
                    raise McpProtocolError("tools/list repeated a tool name")
                seen_names.add(name)
                tools.append(tool)
            next_cursor = result.get("nextCursor")
            if next_cursor is None:
                return tools
            if type(next_cursor) is not str or not next_cursor:
                raise McpProtocolError("tools/list nextCursor must be a nonblank string")
            if next_cursor in seen_cursors:
                raise McpProtocolError("tools/list pagination repeated a cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise McpProtocolError("tools/list exceeded the pagination limit")

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call one allowlisted read tool and return its JSON object payload."""

        if type(name) is not str or name not in MCP_READ_TOOLS:
            raise ToolNotAllowedError(f"{name!r} is not on the read-only allowlist")
        if type(arguments) is not dict or any(type(key) is not str for key in arguments):
            raise TypeError("tool arguments must be a dict with string keys")
        self._ensure_initialized()
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        is_error = result.get("isError", False)
        if type(is_error) is not bool:
            raise McpProtocolError("tools/call isError must be a boolean")
        if is_error:
            raise McpProtocolError("tool reported an error result")
        if "structuredContent" in result:
            structured = result["structuredContent"]
            if type(structured) is not dict:
                raise McpProtocolError("tools/call structuredContent must be an object")
            return structured
        content = result.get("content")
        if type(content) is not list or len(content) != 1:
            raise McpProtocolError("tools/call content must be exactly one text item")
        item = content[0]
        if type(item) is not dict or item.get("type") != "text":
            raise McpProtocolError("tools/call content item must be text")
        text = item.get("text")
        if type(text) is not str:
            raise McpProtocolError("tools/call text content must be a string")
        payload = _json_value(text)
        if type(payload) is not dict:
            raise McpProtocolError("tools/call text content must be a JSON object")
        return payload


__all__ = [
    "MCP_ENDPOINT",
    "MCP_HOST",
    "MCP_READ_TOOLS",
    "REQUIRED_SCOPES",
    "TOKEN_HOST",
    "McpAuthError",
    "McpConfigurationError",
    "McpError",
    "McpHttpError",
    "McpProtocolError",
    "McpSession",
    "ToolNotAllowedError",
]
