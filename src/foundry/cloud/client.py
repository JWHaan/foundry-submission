"""HTTPS client for Qoder Cloud Agents (Managed mode), implementing ``api.QoderAPI``.

Docs: https://docs.qoder.com/cloud-agents/api/conventions/overview.md and the per-endpoint
pages under https://docs.qoder.com/cloud-agents/api/sessions/.

Retry policy
------------
Retryable failures are 429, 5xx (except ``503 feature_not_available``, which is a
permanent account state) and transport errors. They are retried with exponential backoff
(``backoff_base * 2**attempt``, or the server's ``Retry-After`` seconds when present, each
wait capped at 30 s) up to ``max_attempts`` attempts in total, then ``QoderUnavailable``
is raised.

GET requests retry on every retryable failure. POST requests are not idempotent: replaying
``POST /sessions/{id}/events`` after the server may already have accepted it could deliver
a ``user.message`` twice and start a second turn. POSTs therefore retry only when the
request provably did not take effect:

- 429 (the gateway rejected it before processing);
- transport errors raised before the request was sent (``httpx.ConnectError``,
  ``httpx.ConnectTimeout``, ``httpx.PoolTimeout``).

A POST that hits 5xx, a read/write timeout or a dropped connection raises
``QoderUnavailable`` immediately; the caller must inspect state (``list_events``,
``get_session``) before deciding to resend.

409 raises ``SessionBusy``; any other 4xx raises ``QoderError`` without retry.

The access token is never placed in exception messages, log lines or ``repr``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import httpx

from foundry.cloud.api import (
    DEFAULT_BASE_URL,
    Event,
    QoderError,
    QoderUnavailable,
    SessionBusy,
)

log = logging.getLogger(__name__)

TOKEN_ENV = "QODER_ACCESS_TOKEN"
MAX_WAIT_SECONDS = 30.0
PAGE_LIMIT = 100  # documented maximum for ``limit``
_SKIPPED_STREAM_EVENTS = frozenset({"event_start", "event_delta"})
# Transport errors raised before any byte of the request reached the server.
_PRE_SEND_ERRORS: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)


class _Retryable(Exception):
    """Internal: one attempt failed in a way that may succeed on retry."""

    def __init__(self, error: QoderError, retry_after: float | None = None) -> None:
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


class HttpQoderClient:
    """``QoderAPI`` over HTTPS with ``httpx``. One ``httpx.Client`` per instance.

    See the module docstring for the retry policy, in particular why POSTs are only
    retried on 429 and pre-send connection errors.
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        max_attempts: int = 4,
        backoff_base: float = 0.5,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        token = token or os.environ.get(TOKEN_ENV)
        if not token:
            raise ValueError(f"Qoder access token missing: pass token= or set {TOKEN_ENV}")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self._base_url = base_url.rstrip("/")
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=self._base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"HttpQoderClient(base_url={self._base_url!r})"

    # -- lifecycle ---------------------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> HttpQoderClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def list_models(self) -> list[dict[str, Any]]:
        return list(self._request("GET", "/models").get("data") or [])

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        return self._request("GET", f"/agents/{agent_id}")

    def create_agent(
        self, definition: Mapping[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]:
        return self._request(
            "POST", "/agents", json_body=dict(definition),
            headers={"Idempotency-Key": idempotency_key},
        )

    def update_agent(
        self, agent_id: str, version: int, definition: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST", f"/agents/{agent_id}",
            json_body={**definition, "multiagent": None, "version": version},
        )

    # -- QoderAPI ----------------------------------------------------------------

    def create_session(
        self,
        *,
        agent_id: str,
        agent_version: int,
        environment_id: str,
        vault_ids: Sequence[str] = (),
        title: str = "",
        metadata: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "agent": {"type": "agent", "id": agent_id, "version": agent_version},
            "environment_id": environment_id,
        }
        if vault_ids:
            body["vault_ids"] = list(vault_ids)
        if title:
            body["title"] = title
        if metadata:
            body["metadata"] = dict(metadata)
        return self._request("POST", "/sessions", json_body=body)

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._request("GET", f"/sessions/{session_id}")

    def send_events(self, session_id: str, events: Sequence[Event]) -> list[Event]:
        payload = self._request(
            "POST", f"/sessions/{session_id}/events", json_body={"events": list(events)}
        )
        return list(payload.get("data") or [])

    def list_events(self, session_id: str) -> list[Event]:
        events: list[Event] = []
        page: str | None = None
        while True:
            # The list endpoint's documented default is ``asc``; send it explicitly anyway
            # because the generic pagination page says lists default to newest first.
            params: dict[str, Any] = {"limit": PAGE_LIMIT, "order": "asc"}
            if page:
                params["page"] = page
            payload = self._request(
                "GET",
                f"/sessions/{session_id}/events",
                params=params,
                headers={"Accept": "application/json"},
            )
            events.extend(payload.get("data") or [])
            page = payload.get("next_page")
            # [verify] stop on either signal: docs show `next_page: null` at the end and
            # also a `has_more` flag; trust whichever says "done" first.
            # https://docs.qoder.com/cloud-agents/api/conventions/pagination.md
            if not page or payload.get("has_more") is False:
                return events

    def stream_events(
        self, session_id: str, *, last_event_id: str | None = None
    ) -> Iterator[Event]:
        headers = {"Accept": "text/event-stream"}
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        request = self._http.build_request(
            "GET", f"/sessions/{session_id}/events/stream", headers=headers
        )
        response = self._with_retries("GET", lambda: self._open_stream(request))
        try:
            yield from _parse_sse(response.iter_lines())
        except httpx.TransportError as exc:
            # [verify] a mid-stream drop is surfaced as QoderUnavailable (not a silent end)
            # so the runner can tell it apart from a clean server close; it reconnects
            # either way with Last-Event-ID.
            # https://docs.qoder.com/cloud-agents/api/sessions/events/overview.md
            raise QoderUnavailable(0, "transport_error", _describe(exc)) from exc
        finally:
            response.close()

    def cancel(self, session_id: str) -> None:
        # 200 (idle no-op) and 202 (applied) are both success.
        self._request("POST", f"/sessions/{session_id}/cancel")

    def archive(self, session_id: str) -> None:
        self._request("POST", f"/sessions/{session_id}/archive")

    # -- plumbing ----------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        hdrs = dict(headers or {})
        content: bytes | None = None
        if json_body is not None:
            hdrs["Content-Type"] = "application/json"
            content = json.dumps(json_body).encode()
        request = self._http.build_request(
            method, path, params=params, headers=hdrs, content=content
        )

        def attempt() -> httpx.Response:
            response = self._send(request, method, stream=False)
            self._check(response, method)
            return response

        response = self._with_retries(method, attempt)
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError as exc:
            raise QoderError(response.status_code, "invalid_response", "body is not JSON") from exc
        return data if isinstance(data, dict) else {"data": data}

    def _open_stream(self, request: httpx.Request) -> httpx.Response:
        response = self._send(request, "GET", stream=True)
        if response.is_success:
            return response
        try:
            response.read()
        finally:
            response.close()
        self._check(response, "GET")
        return response  # unreachable: _check raises on non-2xx

    def _send(self, request: httpx.Request, method: str, *, stream: bool) -> httpx.Response:
        try:
            return self._http.send(request, stream=stream)
        except _PRE_SEND_ERRORS as exc:
            raise _Retryable(QoderUnavailable(0, "transport_error", _describe(exc))) from exc
        except httpx.TransportError as exc:
            error = QoderUnavailable(0, "transport_error", _describe(exc))
            if method == "GET":
                raise _Retryable(error) from exc
            raise error from exc

    def _check(self, response: httpx.Response, method: str) -> None:
        status = response.status_code
        if response.is_success:
            return
        error_type, message = _parse_error(response)
        if status == 409:
            raise SessionBusy(status, error_type, message)
        if status == 429:
            raise _Retryable(QoderUnavailable(status, error_type, message), _retry_after(response))
        if status >= 500:
            if error_type == "feature_not_available":
                # [verify] documented as "Beta not enabled for this account": permanent.
                # https://docs.qoder.com/cloud-agents/api/conventions/errors.md
                raise QoderError(status, error_type, message)
            error = QoderUnavailable(status, error_type, message)
            if method == "GET":
                raise _Retryable(error, _retry_after(response))
            raise error
        raise QoderError(status, error_type, message)

    def _with_retries(self, method: str, attempt: Callable[[], httpx.Response]) -> httpx.Response:
        for n in range(self._max_attempts):
            try:
                return attempt()
            except _Retryable as retry:
                if n + 1 >= self._max_attempts:
                    raise retry.error from retry.__cause__
                wait = retry.retry_after
                if wait is None:
                    wait = self._backoff_base * 2**n
                wait = min(max(wait, 0.0), MAX_WAIT_SECONDS)
                log.warning(
                    "qoder %s attempt %d/%d failed (%s); retrying in %.2fs",
                    method,
                    n + 1,
                    self._max_attempts,
                    retry.error,
                    wait,
                )
                self._sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover


def _parse_sse(lines: Iterator[str]) -> Iterator[Event]:
    """Minimal SSE parser (WHATWG event-stream rules) yielding JSON ``data`` dicts."""
    event_name = ""
    data_lines: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data_lines:
                event = _decode_frame(event_name, "\n".join(data_lines))
                if event is not None:
                    yield event
            event_name, data_lines = "", []
            continue
        if line.startswith(":"):
            continue  # comment, e.g. ": heartbeat"
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "data":
            data_lines.append(value)
        elif field == "event":
            event_name = value
        # `id:` is the SSE cursor; buffered events repeat it as data["id"], which is what
        # the runner keeps for Last-Event-ID. `retry:` and unknown fields are ignored.
    # A frame without its terminating blank line is incomplete and is dropped (per spec).


def _decode_frame(event_name: str, data: str) -> Event | None:
    if event_name in _SKIPPED_STREAM_EVENTS:
        return None
    try:
        payload = json.loads(data)
    except ValueError:
        log.warning("qoder stream: dropping non-JSON frame (event=%r)", event_name)
        return None
    if not isinstance(payload, dict) or payload.get("type") in _SKIPPED_STREAM_EVENTS:
        return None
    return payload


def _parse_error(response: httpx.Response) -> tuple[str, str]:
    """Return ``(error_type, message)`` from the documented error envelope.

    ``{"type": "error", "request_id": ..., "error": {"type", "message", "param"?}}``
    """
    error_type, message, request_id = "http_error", "", None
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            error_type = str(err.get("type") or error_type)
            message = str(err.get("message") or "")
        request_id = body.get("request_id")
    if not message:
        message = response.reason_phrase or "request failed"
    request_id = request_id or response.headers.get("x-request-id")
    if request_id:
        message = f"{message} (request_id={request_id})"
    return error_type, message


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None  # HTTP-date form is not supported; fall back to backoff


def _describe(exc: Exception) -> str:
    # httpx transport errors carry the URL and cause, never request headers.
    return f"{type(exc).__name__}: {exc}"


__all__ = ["HttpQoderClient"]
