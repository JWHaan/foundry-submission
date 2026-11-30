"""An in-memory ``QoderAPI`` with scripted agents, for runner tests (no HTTP).

A ``ScriptedAgent`` is a list of *steps*, one per incoming user event
(``user.message``, ``user.custom_tool_result`` or ``user.tool_confirmation``).
Each step is the flat list of events the agent emits next; build them by
concatenating the helper constructors::

    FakeQoder({"researcher": [
        thinking() + mcp_call("news_search", {"symbol": "US.TSLA"}, {"headline": "..."}),
        submit("submit_researcher_review", {"decisions": [...]}),
    ]})

When a step is emitted the fake wraps it in ``session.status_running`` ... the
events ... ``session.status_idle``. The idle carries ``requires_action`` with
the pending event ids when the step contains a custom tool use or an MCP tool
use whose ``evaluated_permission`` is ``ask``; otherwise it is a plain
``end_turn`` idle. Ids are ``evt_<n>`` and timestamps come from an injectable
clock, so transcripts are deterministic.

The event names and shapes follow ``api.py`` and the Qoder docs
(permission-policies.md, events/overview.md, schemas.md). ``[verify]`` notes in
``runner.py`` list the readings that await Spike 1.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from foundry.cloud.api import (
    AGENT_CUSTOM_TOOL_USE,
    AGENT_MCP_TOOL_RESULT,
    AGENT_MCP_TOOL_USE,
    AGENT_MESSAGE,
    AGENT_THINKING,
    REQUIRES_ACTION,
    STATUS_IDLE,
    STATUS_RUNNING,
    Event,
    QoderError,
    SessionBusy,
)

Step = list[Event]
ScriptedAgent = Sequence[Step]

_CLIENT_TOOL_RESULTS = frozenset(
    {"user.custom_tool_result", "user.tool_confirmation", "user.tool_result"}
)


# --------------------------------------------------------------- step helpers


def message(text: str) -> Step:
    """One ``agent.message`` with a single text block."""

    return [{"type": AGENT_MESSAGE, "content": [{"type": "text", "text": text}]}]


def thinking() -> Step:
    """One ``agent.thinking`` marker (never carries reasoning content)."""

    return [{"type": AGENT_THINKING}]


def submit(tool_name: str, input_dict: Mapping[str, Any]) -> Step:
    """One client-side custom tool call the orchestrator must resolve."""

    return [{"type": AGENT_CUSTOM_TOOL_USE, "name": tool_name, "input": dict(input_dict)}]


def mcp_call(
    tool: str,
    input: Mapping[str, Any],
    result: Any,
    *,
    permission: str = "allow",
    server: str = "moomoo",
) -> Step:
    """An MCP tool use, plus its result when ``permission`` is ``allow``.

    An ``ask`` call pauses the turn and emits no result until confirmed; the
    confirmed result is whatever the next scripted step provides.
    """

    use: Event = {
        "type": AGENT_MCP_TOOL_USE,
        "name": tool,
        "input": dict(input),
        "mcp_server_name": server,
        "evaluated_permission": permission,
    }
    if permission == "allow":
        # ``mcp_tool_use_id`` is wired to the use event's id at emission time.
        return [use, {"type": AGENT_MCP_TOOL_RESULT, "mcp_tool_use_id": None, "result": result}]
    return [use]


# ------------------------------------------------------------- session state


@dataclass
class _Session:
    session_id: str
    agent_id: str
    agent_version: int
    environment_id: str
    vault_ids: tuple[str, ...]
    title: str
    metadata: dict[str, str]
    script: ScriptedAgent
    log: list[Event] = field(default_factory=list)
    sent_events: list[Event] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    cursor: int = 0
    credits: float = 0.0
    cancels: int = 0
    archives: int = 0


def _default_clock() -> Callable[[], datetime]:
    base = datetime(2026, 11, 18, 11, 0, tzinfo=UTC)
    counter = itertools.count()
    return lambda: base + timedelta(seconds=next(counter))


class FakeQoder:
    """Scripted, in-memory implementation of :class:`foundry.cloud.api.QoderAPI`."""

    def __init__(
        self,
        agents: Mapping[str, ScriptedAgent],
        *,
        now: Callable[[], datetime] | None = None,
        credits_per_step: float = 1.0,
        drop_stream_after: int | None = None,
    ) -> None:
        self._agents = {k: list(v) for k, v in agents.items()}
        self._now = now or _default_clock()
        self.credits_per_step = credits_per_step
        self._drop_after = drop_stream_after
        self._sessions: dict[str, _Session] = {}
        self._ids = itertools.count(1)
        self._session_ids = itertools.count(1)
        #: Set to raise once on the next ``stream_events`` call (SSE outage test).
        self.raise_on_stream: QoderError | None = None

    # ---------------------------------------------------------- QoderAPI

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
        if agent_id not in self._agents:
            raise QoderError(404, "not_found", f"no scripted agent {agent_id!r}")
        sid = f"sess_{next(self._session_ids)}"
        self._sessions[sid] = _Session(
            session_id=sid,
            agent_id=agent_id,
            agent_version=agent_version,
            environment_id=environment_id,
            vault_ids=tuple(vault_ids),
            title=title,
            metadata=dict(metadata or {}),
            script=self._agents[agent_id],
        )
        return self.get_session(sid)

    def get_session(self, session_id: str) -> dict[str, Any]:
        s = self._require(session_id)
        return {
            "id": s.session_id,
            "status": "idle",
            "metadata": dict(s.metadata),
            "usage": {
                "model_credits": s.credits,
                "sandbox_runtime_credits": 0.0,
                "total_credits": s.credits,
            },
        }

    def send_events(self, session_id: str, events: Sequence[Event]) -> list[Event]:
        s = self._require(session_id)
        echoed: list[Event] = []
        resolved_any = False
        for raw in events:
            ev = self._append(s, dict(raw))
            s.sent_events.append(ev)
            echoed.append(ev)
            etype = ev.get("type")
            if etype == "user.message":
                if s.pending:
                    raise SessionBusy(409, "session_busy", "a turn is already in progress")
                self._emit_step(s)
            elif etype in _CLIENT_TOOL_RESULTS:
                ref = ev.get("custom_tool_use_id") or ev.get("tool_use_id")
                if ref in s.pending:
                    s.pending.remove(ref)
                    resolved_any = True
        if resolved_any and not s.pending:
            self._emit_step(s)
        return echoed

    def stream_events(
        self, session_id: str, *, last_event_id: str | None = None
    ) -> Iterator[Event]:
        if self.raise_on_stream is not None:
            exc, self.raise_on_stream = self.raise_on_stream, None
            raise exc
        s = self._require(session_id)
        snapshot = [dict(e) for e in s.log]
        start = 0
        if last_event_id is not None:
            for i, e in enumerate(snapshot):
                if e.get("id") == last_event_id:
                    start = i + 1
                    break
        limit = self._drop_after
        self._drop_after = None
        for count, ev in enumerate(snapshot[start:]):
            if limit is not None and count >= limit:
                return  # simulate an SSE disconnect mid-stream
            yield ev

    def list_events(self, session_id: str) -> list[Event]:
        return [dict(e) for e in self._require(session_id).log]

    def cancel(self, session_id: str) -> None:
        s = self._require(session_id)
        s.cancels += 1
        s.pending.clear()

    def archive(self, session_id: str) -> None:
        self._require(session_id).archives += 1

    # ---------------------------------------------------------- internals

    def _require(self, session_id: str) -> _Session:
        try:
            return self._sessions[session_id]
        except KeyError:
            raise QoderError(404, "not_found", f"no session {session_id!r}") from None

    def _append(self, s: _Session, ev: Event) -> Event:
        if "id" not in ev:
            ev["id"] = f"evt_{next(self._ids)}"
        if "processed_at" not in ev:
            ev["processed_at"] = self._now().isoformat()
        s.log.append(ev)
        return ev

    def _emit_step(self, s: _Session) -> None:
        self._append(s, {"type": STATUS_RUNNING})
        if s.cursor >= len(s.script):
            self._append(s, {"type": STATUS_IDLE, "status": "idle", "stop_reason": _END_TURN})
            return
        step = s.script[s.cursor]
        s.cursor += 1
        pending: list[str] = []
        last_mcp_use_id: str | None = None
        for template in step:
            ev = dict(template)
            if ev.get("type") == AGENT_MCP_TOOL_RESULT and ev.get("mcp_tool_use_id") is None:
                ev["mcp_tool_use_id"] = last_mcp_use_id
            ev = self._append(s, ev)
            etype = ev.get("type")
            if etype == AGENT_MCP_TOOL_USE:
                last_mcp_use_id = ev["id"]
                if ev.get("evaluated_permission") == "ask":
                    pending.append(ev["id"])
            elif etype == AGENT_CUSTOM_TOOL_USE:
                pending.append(ev["id"])
        s.credits += self.credits_per_step
        if pending:
            s.pending.extend(pending)
            stop = {"type": REQUIRES_ACTION, "event_ids": list(pending)}
        else:
            stop = dict(_END_TURN)
        self._append(s, {"type": STATUS_IDLE, "status": "idle", "stop_reason": stop})

    # ------------------------------------------------------- test helpers

    def session(self, session_id: str) -> _Session:
        """The mutable session record, for assertions on sends, cancels, archives."""

        return self._require(session_id)


_END_TURN = {"type": "end_turn"}


__all__ = [
    "FakeQoder",
    "ScriptedAgent",
    "Step",
    "mcp_call",
    "message",
    "submit",
    "thinking",
]
