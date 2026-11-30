"""Drive one Qoder session per seat into the artifact layer (CLOUD_AGENTS.md section 3).

``SeatRunner.run`` creates a session, sends the context pack as a ``user.message``,
follows the event stream (reconnecting on drops), resolves every pending action
(custom submit tool, tool confirmations), archives the transcript, and hands the
in-session submissions to the existing ``ingest_agent_output``. Validation is
deterministic, so re-running ingest reproduces exactly what happened in-session.

No LLM logic lives here and nothing touches HTTP: the runner speaks only the
``QoderAPI`` protocol, so the same code runs against the real client and the fake.

``[verify]`` readings (confirm in Spike 1 before depending on them):

- ``agent.mcp_tool_result`` references its ``agent.mcp_tool_use`` through
  ``mcp_tool_use_id`` (events schema field list). Evidence ``as_of`` and ``ref``
  come from the *use* event (it carries the name, server and input).
- ``usage.total_credits`` is the session cost snapshot (schemas.md).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from foundry.artifacts.envelope import InputRef, RunStamp
from foundry.artifacts.ingest import AgentMeta, IngestResult, ingest_agent_output, retry_prompt
from foundry.artifacts.pack import ContextPackIndex, EvidenceItem
from foundry.artifacts.store import ArtifactConflictError, ArtifactStore
from foundry.artifacts.types import ARTIFACT_SPEC, ArtifactType
from foundry.artifacts.validate import (
    MalformedArtifact,
    ValidationContext,
    parse_agent_output,
)
from foundry.cloud.api import (
    AGENT_CUSTOM_TOOL_USE,
    AGENT_MCP_TOOL_RESULT,
    AGENT_MCP_TOOL_USE,
    AGENT_MESSAGE,
    AGENT_TOOL_USE,
    REQUIRES_ACTION,
    SESSION_ERROR,
    STATUS_IDLE,
    STATUS_TERMINATED,
    Event,
    QoderAPI,
    QoderError,
    QoderUnavailable,
)
from foundry.cloud.seats import SeatSpec
from foundry.core.ids import content_hash
from foundry.domain.symbol import CanonicalSymbol, SymbolNormalizationError

_SYMBOL_TOOLS = frozenset(
    {
        "quote_cur_kline",
        "quote_capital_flow",
        "quote_option_chain",
        "quote_option_volatility",
        "quote_short_interest",
        "quote_financials_earnings_price_history",
    }
)
_KEYWORD_TOOLS = frozenset({"news_search", "quote_community_search"})

#: A dropped SSE connection is reconnected with Last-Event-ID this many times
#: before the seat is treated as unreachable.
MAX_STREAM_RECONNECTS = 5
#: Session statuses that mean the agent is still working.
_ACTIVE_STATUSES = frozenset({"running", "rescheduling"})
#: After a failed archive the session is cancelled and polled this many times
#: (``CLOSE_POLL_S`` apart) until it leaves an active status, then archived again.
CLOSE_POLLS = 20
CLOSE_POLL_S = 1.5


def _retrying(ev: Event) -> bool:
    """A ``session.error`` the platform is already retrying is not final.

    11-24: a transient 504 on one model request arrived as ``session.error`` with
    ``retry_status.type == "retrying"``; the session kept working, but treating the
    event as terminal defaulted the Researcher and froze every entry.
    """

    error = ev.get("error")
    status = error.get("retry_status") if isinstance(error, dict) else None
    return isinstance(status, dict) and status.get("type") == "retrying"


@dataclass(frozen=True, slots=True)
class SeatOutcome:
    """What one seat's session produced. ``result`` is the stored ingest result."""

    result: IngestResult
    session_id: str
    transcript_ref: str | None
    credits: float | None
    timed_out: bool
    submissions: int
    notes: tuple[str, ...] = ()


class SeatSlotConflict(ArtifactConflictError):
    """A later session's output for a run whose artifact slot is already written.

    The slot is write-once, so this session's output was *not* stored and the first
    artifact is unchanged. The session's transcript is archived under its own path.
    """

    def __init__(
        self,
        detail: str,
        *,
        seat: str,
        run_id: str,
        artifact_type: ArtifactType,
        session_id: str,
        transcript_ref: str | None,
        transcript_sha256: str | None,
        credits: float | None,
        timed_out: bool,
        submissions: int,
        notes: tuple[str, ...],
    ) -> None:
        super().__init__(
            f"{seat} session {session_id} output was not stored (transcript "
            f"{transcript_ref}): {detail}"
        )
        self.seat = seat
        self.run_id = run_id
        self.artifact_type = artifact_type
        self.session_id = session_id
        self.transcript_ref = transcript_ref
        self.transcript_sha256 = transcript_sha256
        self.credits = credits
        self.timed_out = timed_out
        self.submissions = submissions
        self.notes = notes


@dataclass
class _Submission:
    raw: Any
    evidence: tuple[EvidenceItem, ...]
    ctx: ValidationContext


class _ReplayContext:
    """Stands in for ``ValidationContext`` while ingest replays the session's attempts.

    Ingest takes one context, but each attempt was judged in-session against the evidence
    present at that moment. This reads through to the context of the attempt being
    replayed; ``advance`` is called when ingest asks for the retry.
    """

    def __init__(self, contexts: Sequence[ValidationContext]) -> None:
        self._contexts = tuple(contexts)
        self._attempt = 0

    def advance(self) -> None:
        self._attempt = min(self._attempt + 1, len(self._contexts) - 1)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._contexts[self._attempt], name)


@dataclass
class _State:
    submissions: list[_Submission] = field(default_factory=list)
    evidence: list[EvidenceItem] = field(default_factory=list)
    accepted: bool = False
    cancel_turn: bool = False
    deadline_hit: bool = False
    notes: list[str] = field(default_factory=list)


def _normalise_symbol(value: Any) -> str | None:
    """The canonical bare form of a symbol a seat looked up, or None when malformed."""

    try:
        return CanonicalSymbol.parse(value).bare
    except SymbolNormalizationError:
        return None


def _symbol_of(use: Event) -> str | None:
    if use.get("mcp_server_name") != "moomoo":
        return None
    tool_input = use.get("input")
    if not isinstance(tool_input, dict):
        return None
    tool = use.get("name")
    if tool in _SYMBOL_TOOLS:
        return _normalise_symbol(tool_input.get("symbol"))
    if tool in _KEYWORD_TOOLS:
        return _normalise_symbol(tool_input.get("keyword"))
    if tool == "quote_stock_quote":
        codes = tool_input.get("code_list")
        if isinstance(codes, list) and len(codes) == 1:
            return _normalise_symbol(codes[0])
    return None


def citation_handle(tool: str, symbol: str) -> str:
    """The ref a seat cites for its own MCP lookup: ``mcp:<tool>:<SYMBOL>``.

    Qoder does not show the agent the platform event IDs, so the harness also indexes
    each successful symbol-scoped call under this handle. The first such call wins.
    """

    return f"mcp:{tool}:{symbol}"


def _failed(result: Event) -> bool:
    """A tool error, or a Moomoo body whose ``ret_code`` is not 0, is not evidence."""

    if result.get("is_error"):
        return True
    for block in result.get("content") or ():
        if not (isinstance(block, dict) and block.get("type") == "text"):
            continue
        try:
            body = json.loads(block.get("text") or "")
        except ValueError:
            continue
        if isinstance(body, dict) and "ret_code" in body and body["ret_code"] != 0:
            return True
    return False


def _parse_ts(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, str) and value:
        text = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return fallback
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return fallback


def _message_text(event: Event) -> str:
    return "\n".join(
        b.get("text", "")
        for b in (event.get("content") or ())
        if isinstance(b, dict) and b.get("type") == "text"
    )


class SeatRunner:
    def __init__(
        self,
        api: QoderAPI,
        store: ArtifactStore,
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        watchdog: bool = True,
    ) -> None:
        self.api = api
        self.store = store
        self.clock = clock
        self.now = now
        self.sleep = sleep
        # A real SSE stream blocks while it sends heartbeats, so the deadline is also
        # enforced by a wall-clock timer that cancels the turn. Tests turn it off.
        self.watchdog = watchdog

    def run(
        self,
        spec: SeatSpec,
        *,
        message: str,
        ctx: ValidationContext,
        run: RunStamp,
        inputs: Sequence[InputRef] = (),
        pack: ContextPackIndex | None = None,
        confirm: Callable[[Event], tuple[bool, str]] | None = None,
    ) -> SeatOutcome:
        stage = ARTIFACT_SPEC[spec.artifact_type][0]
        state = _State()
        timed_out = False

        session = self.api.create_session(
            agent_id=spec.agent_id,
            agent_version=spec.agent_version,
            environment_id=spec.environment_id,
            vault_ids=spec.vault_ids,
            title=f"{spec.seat} {run.run_id}",
            metadata={
                "run_id": run.run_id,
                "stage": stage.value,
                "seat": spec.seat,
                "cycle_date": run.cycle_date.isoformat(),
            },
        )
        session_id = session["id"]
        collected: list[Event] = []

        timer: threading.Timer | None = None
        if self.watchdog:

            def fire() -> None:
                state.deadline_hit = True
                state.notes.append("deadline watchdog cancelled the turn")
                self._best_effort(self.api.cancel, session_id)

            timer = threading.Timer(spec.deadline_s, fire)
            timer.daemon = True
            timer.start()

        try:
            self.api.send_events(
                session_id,
                [{"type": "user.message", "content": [{"type": "text", "text": message}]}],
            )
            timed_out = self._drive(session_id, spec, ctx, pack, confirm, state, collected)
        except QoderError as exc:  # mid-session outage: default with whatever we have
            state.notes.append(f"api error mid-session: {exc}")
            self._best_effort(self.api.cancel, session_id)
        finally:
            if timer is not None:
                timer.cancel()
        timed_out = timed_out or state.deadline_hit

        transcript_ref, transcript_sha, credits = self._archive_transcript(
            session_id, spec, run, collected, state
        )
        try:
            result = self._ingest(
                spec,
                run=run,
                ctx=ctx,
                pack=pack,
                inputs=tuple(inputs),
                message=message,
                session_id=session_id,
                transcript_ref=transcript_ref,
                transcript_sha=transcript_sha,
                credits=credits,
                collected=collected,
                state=state,
            )
        except ArtifactConflictError as exc:
            self._close(session_id, state)
            raise SeatSlotConflict(
                str(exc),
                seat=spec.seat,
                run_id=run.run_id,
                artifact_type=spec.artifact_type,
                session_id=session_id,
                transcript_ref=transcript_ref,
                transcript_sha256=transcript_sha,
                credits=credits,
                timed_out=timed_out,
                submissions=len(state.submissions),
                notes=tuple(state.notes),
            ) from exc
        self._close(session_id, state)

        return SeatOutcome(
            result=result,
            session_id=session_id,
            transcript_ref=transcript_ref,
            credits=credits,
            timed_out=timed_out,
            submissions=len(state.submissions),
            notes=tuple(state.notes),
        )

    # ------------------------------------------------------ event loop

    def _drive(
        self,
        session_id: str,
        spec: Any,
        ctx: ValidationContext,
        pack: ContextPackIndex | None,
        confirm: Callable[[Event], tuple[bool, str]] | None,
        state: _State,
        collected: list[Event],
    ) -> bool:
        """Follow the stream to a final state. Returns ``True`` on a deadline cancel."""

        deadline = self.clock() + spec.deadline_s
        seen: set[str] = set()
        last_id: str | None = None
        by_id: dict[str, Event] = {}

        drops = 0
        while True:
            if state.deadline_hit:
                return True
            if self.clock() >= deadline:
                self._best_effort(self.api.cancel, session_id)
                state.notes.append("deadline passed; session cancelled")
                return True

            requires: Event | None = None
            terminal = False
            new_in_pass = 0
            try:
                stream = self.api.stream_events(session_id, last_event_id=last_id)
                events = self._take_until_final(stream)
            except QoderUnavailable as exc:
                # A dropped connection is normal for SSE: reconnect after the last id.
                drops += 1
                if drops > MAX_STREAM_RECONNECTS:
                    raise
                state.notes.append(f"stream dropped ({exc.error_type}); reconnect {drops}")
                self.sleep(min(2.0**drops, 10.0))
                continue
            for ev in events:
                eid = ev.get("id")
                if eid is not None:
                    last_id = eid
                    if eid in seen:
                        continue
                    seen.add(eid)
                    by_id[eid] = ev
                collected.append(ev)
                new_in_pass += 1
                self._record_mcp(ev, by_id, state)
                etype = ev.get("type")
                if etype == STATUS_IDLE:
                    if (ev.get("stop_reason") or {}).get("type") == REQUIRES_ACTION:
                        requires = ev
                    else:
                        terminal = True
                    break
                if etype == STATUS_TERMINATED or (
                    etype == SESSION_ERROR and not _retrying(ev)
                ):
                    terminal = True
                    break

            if terminal:
                return False
            if requires is not None:
                self._answer(session_id, requires, by_id, spec, ctx, pack, confirm, state)
                if state.cancel_turn:
                    self._best_effort(self.api.cancel, session_id)
                    return False
                if state.accepted:
                    # The seat's job ends with an accepted submission. Waiting for the
                    # model to go idle let a post-submit "no usable text" retry loop run
                    # to the deadline (11-25 rehearsal: a valid PM marked timed-out) or
                    # for hours after it (the 11-20..11-24 leaks).
                    # A submission accepted only after the deadline still counts as late.
                    self._best_effort(self.api.cancel, session_id, note=state.notes)
                    return state.deadline_hit or self.clock() >= deadline
                continue
            if new_in_pass == 0:
                # The server closed the stream without a final state. Ask the session
                # whether the agent is still working before giving up on it.
                status = self.api.get_session(session_id).get("status")
                if status not in _ACTIVE_STATUSES:
                    state.notes.append(f"stream closed with session {status}; no final event")
                    return False
                self.sleep(1.0)

    @staticmethod
    def _take_until_final(stream: Any) -> list[Event]:
        """Read events up to and including the first idle/terminal one.

        Reading stops there so the caller can answer pending actions; the stream
        is closed so a real SSE connection does not stay open in the background.
        """

        out: list[Event] = []
        try:
            for ev in stream:
                out.append(ev)
                if ev.get("type") in (STATUS_IDLE, STATUS_TERMINATED) or (
                    ev.get("type") == SESSION_ERROR and not _retrying(ev)
                ):
                    break
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()
        return out

    def _record_mcp(self, ev: Event, by_id: dict[str, Event], state: _State) -> None:
        if ev.get("type") != AGENT_MCP_TOOL_RESULT:
            return
        use = by_id.get(ev.get("mcp_tool_use_id"))
        if use is None:
            return
        if _failed(ev):
            return
        ref = use["id"]
        known = {e.ref for e in state.evidence}
        if ref in known:
            return
        as_of = _parse_ts(use.get("processed_at") or ev.get("processed_at"), self.now())
        tool = use.get("name", "")
        symbol = _symbol_of(use)
        server = use.get("mcp_server_name") or "mcp"
        state.evidence.append(
            EvidenceItem(ref=ref, kind=f"mcp:{tool}", symbol=symbol, source=server, as_of=as_of)
        )
        if symbol is not None and citation_handle(tool, symbol) not in known:
            state.evidence.append(
                EvidenceItem(
                    ref=citation_handle(tool, symbol),
                    kind=f"mcp:{tool}",
                    symbol=symbol,
                    # Provenance: the platform event the handle resolves to.
                    source=f"{server}:{ref}",
                    as_of=as_of,
                )
            )

    # ------------------------------------------------- pending actions

    def _answer(
        self,
        session_id: str,
        idle: Event,
        by_id: dict[str, Event],
        spec: Any,
        ctx: ValidationContext,
        pack: ContextPackIndex | None,
        confirm: Callable[[Event], tuple[bool, str]] | None,
        state: _State,
    ) -> None:
        replies: list[Event] = []
        for eid in idle["stop_reason"]["event_ids"]:
            ev = by_id.get(eid)
            etype = ev.get("type") if ev else None
            if etype == AGENT_CUSTOM_TOOL_USE:
                replies.append(self._answer_submit(ev, spec, ctx, pack, state))
            elif etype in (AGENT_TOOL_USE, AGENT_MCP_TOOL_USE):
                replies.append(self._answer_confirm(ev, confirm, state))
            else:
                replies.append(
                    {
                        "type": "user.tool_confirmation",
                        "tool_use_id": eid,
                        "result": "deny",
                        "deny_message": "unsupported pending action",
                    }
                )
        self.api.send_events(session_id, replies)

    def _answer_submit(
        self,
        ev: Event,
        spec: Any,
        ctx: ValidationContext,
        pack: ContextPackIndex | None,
        state: _State,
    ) -> Event:
        cuid = ev["id"]

        def result(text: str, *, is_error: bool = False) -> Event:
            out: Event = {
                "type": "user.custom_tool_result",
                "custom_tool_use_id": cuid,
                "content": [{"type": "text", "text": text}],
            }
            if is_error:
                out["is_error"] = True
            return out

        if ev.get("name") != spec.submit_tool:
            return result("unknown tool", is_error=True)
        if state.accepted:
            return result("already accepted", is_error=True)

        raw = ev.get("input")
        snapshot = tuple(state.evidence)
        submit_ctx = self._ctx_for(spec, ctx, pack, snapshot)
        state.submissions.append(_Submission(raw=raw, evidence=snapshot, ctx=submit_ctx))
        index = len(state.submissions)
        try:
            parse_agent_output(spec.artifact_type, raw, submit_ctx)
        except MalformedArtifact as bad:
            if index == 1:
                return result(retry_prompt(bad.errors, scope=ctx.scope), is_error=True)
            state.cancel_turn = True
            state.notes.append("second submit malformed; safe default applied")
            return result("rejected; safe default applied", is_error=True)
        state.accepted = True
        return result("accepted")

    def _answer_confirm(
        self,
        ev: Event,
        confirm: Callable[[Event], tuple[bool, str]] | None,
        state: _State,
    ) -> Event:
        tuid = ev["id"]
        if confirm is None:
            state.notes.append(f"denied {ev.get('name')}: no confirmer for this seat")
            return {
                "type": "user.tool_confirmation",
                "tool_use_id": tuid,
                "result": "deny",
                "deny_message": "not permitted for this seat",
            }
        allow, detail = confirm(ev)
        if allow:
            state.notes.append(f"allowed {ev.get('name')}")
            return {"type": "user.tool_confirmation", "tool_use_id": tuid, "result": "allow"}
        state.notes.append(f"denied {ev.get('name')}: {detail}")
        return {
            "type": "user.tool_confirmation",
            "tool_use_id": tuid,
            "result": "deny",
            "deny_message": detail,
        }

    # ------------------------------------------------- pack / ingest

    def _ctx_for(
        self,
        spec: Any,
        ctx: ValidationContext,
        pack: ContextPackIndex | None,
        evidence: tuple[EvidenceItem, ...],
    ) -> ValidationContext:
        if spec.artifact_type is not ArtifactType.RESEARCHER_REVIEW:
            return ctx
        base = tuple(pack.evidence) if pack is not None else ()
        merged: list[EvidenceItem] = []
        seen: set[str] = set()
        for item in (*base, *evidence):
            if item.ref in seen:
                continue
            seen.add(item.ref)
            merged.append(item)
        body = [e.model_dump(mode="json") for e in merged]
        new_pack = ContextPackIndex(
            pack_sha256=content_hash(body), built_at=self.now(), evidence=tuple(merged)
        )
        return replace(ctx, pack=new_pack)

    def _archive_transcript(
        self,
        session_id: str,
        spec: Any,
        run: RunStamp,
        collected: list[Event],
        state: _State,
    ) -> tuple[str | None, str | None, float | None]:
        events = collected
        try:
            events = self.api.list_events(session_id)
        except QoderError as exc:
            state.notes.append(f"list_events failed: {exc}")
        transcript_ref: str | None = None
        transcript_sha: str | None = None
        try:
            transcript_ref, transcript_sha = self.store.write_transcript(
                run, spec.artifact_type, events
            )
        except QoderError as exc:  # pragma: no cover - store does not raise QoderError
            state.notes.append(f"write_transcript failed: {exc}")
        credits: float | None = None
        try:
            credits = self.api.get_session(session_id).get("usage", {}).get("total_credits")
        except QoderError as exc:
            state.notes.append(f"get_session failed: {exc}")
        return transcript_ref, transcript_sha, credits

    def _ingest(
        self,
        spec: Any,
        *,
        run: RunStamp,
        ctx: ValidationContext,
        pack: ContextPackIndex | None,
        inputs: tuple[InputRef, ...],
        message: str,
        session_id: str,
        transcript_ref: str | None,
        transcript_sha: str | None,
        credits: float | None,
        collected: list[Event],
        state: _State,
    ) -> IngestResult:
        subs = state.submissions
        ingest_ctx: Any
        retry: Callable[[tuple[str, ...]], Any]
        if len(subs) >= 2:
            # Each attempt is replayed against the context it was judged with in-session.
            first = subs[0].raw
            replay = _ReplayContext((subs[0].ctx, subs[1].ctx))
            ingest_ctx = replay

            def retry(_errors: tuple[str, ...]) -> Any:
                replay.advance()
                return subs[1].raw

        elif subs:
            first = subs[0].raw
            ingest_ctx = subs[0].ctx
            retry = lambda _e: None  # noqa: E731
        else:
            first = self._chat_fallback(collected)
            ingest_ctx = self._ctx_for(spec, ctx, pack, tuple(state.evidence))
            retry = lambda _e: None  # noqa: E731

        meta = AgentMeta(
            agent_id=spec.agent_id,
            prompt_version=spec.prompt_version,
            model=spec.model,
            session_id=session_id,
            context_pack_sha256=content_hash(message),
            tokens_in=None,
            tokens_out=None,
            cost_credits=credits,
            transcript_ref=transcript_ref,
            transcript_sha256=transcript_sha,
        )
        return ingest_agent_output(
            self.store,
            spec.artifact_type,
            first,
            ctx=ingest_ctx,
            run=run,
            meta=meta,
            inputs=inputs,
            retry=retry,
        )

    @staticmethod
    def _chat_fallback(collected: list[Event]) -> str | None:
        for ev in reversed(collected):
            if ev.get("type") == AGENT_MESSAGE:
                text = _message_text(ev)
                if text:
                    return text
        return None

    def _close(self, session_id: str, state: _State) -> None:
        """Archive the session; if it is still mid-turn, cancel it first.

        11-20..11-24: archiving right after the submission often raced a turn that
        was still running (409 "Version or state conflict"). The unarchived session
        then retried "no usable text" for up to 2.7 hours after the seat was done,
        doubling the real cloud cost. A seat's session must never outlive its stage.
        """

        try:
            self.api.archive(session_id)
            return
        except QoderError as exc:
            state.notes.append(f"archive failed: {exc}; cancelling before retry")
        self._best_effort(self.api.cancel, session_id, note=state.notes)
        for _ in range(CLOSE_POLLS):
            try:
                status = self.api.get_session(session_id).get("status")
            except QoderError:
                status = None
            if status not in _ACTIVE_STATUSES:
                break
            self.sleep(CLOSE_POLL_S)
        try:
            self.api.archive(session_id)
            state.notes.append("archived after cancel")
        except QoderError as exc:
            state.notes.append(f"archive after cancel failed: {exc}; session may still run")

    @staticmethod
    def _best_effort(
        fn: Callable[[str], None], session_id: str, *, note: list[str] | None = None
    ) -> None:
        try:
            fn(session_id)
        except QoderError as exc:
            if note is not None:
                note.append(f"{getattr(fn, '__name__', 'call')} failed: {exc}")


__all__ = ["SeatOutcome", "SeatRunner", "SeatSlotConflict"]
