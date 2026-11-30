"""The Qoder Cloud Agents surface the orchestrator depends on (CLOUD_AGENTS.md section 3).

This module is the contract between three parts that are built separately:

- ``client.HttpQoderClient`` implements ``QoderAPI`` over HTTPS;
- ``fake.FakeQoder`` implements it in memory for tests, with scripted agents;
- ``runner.SeatRunner`` uses only this protocol, never HTTP directly.

Events are plain dicts exactly as the API returns them (``id``, ``type`` and the
type-specific fields). Docs: https://docs.qoder.com/cloud-agents/sessions.md and
https://docs.qoder.com/cloud-agents/api/sessions/events/overview.md
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Protocol

DEFAULT_BASE_URL = "https://api.qoder.com/api/v1/cloud"

Event = dict[str, Any]

# Event types the runner reacts to. Anything else is archived and otherwise ignored.
STATUS_IDLE = "session.status_idle"
STATUS_RUNNING = "session.status_running"
STATUS_RESCHEDULED = "session.status_rescheduled"
STATUS_TERMINATED = "session.status_terminated"
SESSION_ERROR = "session.error"
AGENT_MESSAGE = "agent.message"
AGENT_THINKING = "agent.thinking"  # marker only; content is never exposed
AGENT_TOOL_USE = "agent.tool_use"
AGENT_MCP_TOOL_USE = "agent.mcp_tool_use"
AGENT_MCP_TOOL_RESULT = "agent.mcp_tool_result"  # [verify] exact name in Spike 1
AGENT_CUSTOM_TOOL_USE = "agent.custom_tool_use"
MODEL_REQUEST_END = "span.model_request_end"

#: ``session.status_idle`` stop reason when the turn is paused waiting for us.
REQUIRES_ACTION = "requires_action"


class QoderError(Exception):
    """Any API failure the caller cannot fix by retrying."""

    def __init__(self, status: int, error_type: str, message: str) -> None:
        super().__init__(f"{status} {error_type}: {message}")
        self.status = status
        self.error_type = error_type
        self.message = message


class SessionBusy(QoderError):
    """409: a message was sent while the session was processing a turn."""


class QoderUnavailable(QoderError):
    """429 or 5xx that persisted through the client's retries."""


class QoderAPI(Protocol):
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
        """``POST /sessions``. Returns the Session object (``id``, ``status``, ``usage``...)."""

    def get_session(self, session_id: str) -> dict[str, Any]:
        """``GET /sessions/{id}``. ``usage.total_credits`` is the cost so far."""

    def send_events(self, session_id: str, events: Sequence[Event]) -> list[Event]:
        """``POST /sessions/{id}/events``. Raises ``SessionBusy`` on 409."""

    def stream_events(
        self, session_id: str, *, last_event_id: str | None = None
    ) -> Iterator[Event]:
        """``GET /sessions/{id}/events/stream`` (SSE). Yields each buffered event's ``data``
        as a dict; skips heartbeats and delta frames. Resumes after ``last_event_id``.
        The iterator ends when the server closes the connection; callers reconnect."""

    def list_events(self, session_id: str) -> list[Event]:
        """``GET /sessions/{id}/events``, every page, oldest first. The full transcript."""

    def cancel(self, session_id: str) -> None:
        """``POST /sessions/{id}/cancel``. No-op if idle."""

    def archive(self, session_id: str) -> None:
        """``POST /sessions/{id}/archive``."""


__all__ = [
    "AGENT_CUSTOM_TOOL_USE",
    "AGENT_MCP_TOOL_RESULT",
    "AGENT_MCP_TOOL_USE",
    "AGENT_MESSAGE",
    "AGENT_THINKING",
    "AGENT_TOOL_USE",
    "DEFAULT_BASE_URL",
    "MODEL_REQUEST_END",
    "REQUIRES_ACTION",
    "SESSION_ERROR",
    "STATUS_IDLE",
    "STATUS_RESCHEDULED",
    "STATUS_RUNNING",
    "STATUS_TERMINATED",
    "Event",
    "QoderAPI",
    "QoderError",
    "QoderUnavailable",
    "SessionBusy",
]
