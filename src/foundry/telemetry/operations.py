"""Read-only operations feed: what happened on the host, as closed vocabularies only.

Sources under the runtime root, each optional:

- ``ops/jobs.jsonl``: one line per scheduled job start/finish, appended by
  ``infra/bin/foundry-job`` and ``infra/bin/backup.sh`` (job name, timestamps, exit code).
- ``market-data.sqlite`` (``prepared`` table): each session's data preparation result.
- ``strategy_state.json``: lifecycle status and recorded transitions.
- ``reports/<session>.json``: end-of-day reports written by ``tools/run_eod.py``.

Nothing free-form is projected: reasons, actors, symbols in errors and exception text are
mapped onto fixed codes or dropped. Files are opened read-only with size limits; SQLite goes
through the same guarded read-only connection as the other telemetry sources.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from foundry.core.ids import content_hash
from foundry.telemetry.reader import SourceUnavailable, _read_transaction

JOB_LOG = Path("ops") / "jobs.jsonl"
#: Newest job events read; the log is append-only and small (a few lines per job run).
JOB_READ_LIMIT = 400
MAX_FILE_BYTES = 4 * 1024 * 1024
REPORT_LIMIT = 30
PREP_LIMIT = 30

JOBS = frozenset({"prepare", "cycle", "eod", "backup", "preflight", "rehearsal"})
STRATEGY_STATUSES = frozenset(
    {
        "CANDIDATE",
        "REJECTED",
        "APPROVED",
        "FROZEN",
        "PAPER_TRADING",
        "ACTIVE",
        "WATCH",
        "SUSPENDED",
        "RESEARCH_REQUIRED",
        "RETIRED",
    }
)


@dataclass(frozen=True, slots=True)
class JobEvent:
    job: str
    event: str  # "start" | "finish"
    run: str
    at: datetime
    exit_code: int | None


@dataclass(frozen=True, slots=True)
class PrepRow:
    session: str
    prepared_at: datetime | None
    quality_ok: bool
    eligible_count: int | None
    total_members: int | None
    excluded_count: int | None
    issue: str | None


@dataclass(frozen=True, slots=True)
class TransitionRow:
    from_status: str
    to_status: str
    at: datetime
    cause: str


@dataclass(frozen=True, slots=True)
class ReportRow:
    session: str
    generated_at: datetime | None
    nav: float
    daily_return: float | None
    drawdown: float
    strategy_status: str
    reconciliation_clean: bool | None
    fills: int
    fees: float


@dataclass(frozen=True, slots=True)
class OperationsData:
    observed_at: datetime | None
    jobs: tuple[JobEvent, ...]
    preparations: tuple[PrepRow, ...]
    strategy_status: str | None
    transitions: tuple[TransitionRow, ...]
    reports: tuple[ReportRow, ...]


def _aware(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None and stamp.utcoffset() is not None else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if number == number and abs(number) != float("inf") else None


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _read_text(path: Path) -> str | None:
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _jobs(root: Path) -> tuple[JobEvent, ...]:
    text = _read_text(root / JOB_LOG)
    if text is None:
        return ()
    out: list[JobEvent] = []
    for line in text.splitlines()[-JOB_READ_LIMIT:]:
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        at = _aware(raw.get("at"))
        job, event, run = raw.get("job"), raw.get("event"), raw.get("run")
        if (
            job not in JOBS
            or event not in ("start", "finish")
            or at is None
            or not isinstance(run, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", run)
        ):
            continue
        code = raw.get("exit_code")
        exit_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        out.append(JobEvent(job, event, run, at, exit_code))
    return tuple(out)


def _prep_issue(error: object) -> str | None:
    if error is None:
        return None
    text = str(error)
    if text.startswith("quality failures"):
        return "quality_failures"
    if text.startswith("stale bars") or "stale" in text:
        return "stale_data"
    if "fetch" in text:
        return "fetch_error"
    return "other"


def _preparations(root: Path) -> tuple[PrepRow, ...]:
    path = root / "market-data.sqlite"
    if not path.exists():
        return ()
    try:
        with _read_transaction(path) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
            if "prepared" not in tables:
                return ()
            rows = conn.execute(
                "SELECT session, payload, sha256 FROM prepared ORDER BY session DESC LIMIT ?",
                (PREP_LIMIT,),
            ).fetchall()
    except SourceUnavailable:
        return ()
    out: list[PrepRow] = []
    for session, payload_text, sha256 in rows:
        try:
            date.fromisoformat(session)
        except (TypeError, ValueError):
            continue
        if payload_text is None:  # begun, never completed: an attempt that did not finish
            out.append(PrepRow(session, None, False, None, None, None, "incomplete"))
            continue
        try:
            payload = json.loads(payload_text)
        except ValueError:
            continue
        if not isinstance(payload, dict) or content_hash(payload) != sha256:
            continue
        report = payload.get("report") if isinstance(payload.get("report"), dict) else {}
        eligible = payload.get("eligible")
        exclusions = report.get("exclusions") if isinstance(report, dict) else None
        excluded = (
            sum(1 for v in exclusions.values() if v is not None)
            if isinstance(exclusions, dict)
            else None
        )
        error = payload.get("error")
        out.append(
            PrepRow(
                session=session,
                prepared_at=_aware(payload.get("prepared_at")),
                quality_ok=error is None,
                eligible_count=len(eligible) if isinstance(eligible, list) else None,
                total_members=_count(report.get("total_members")),
                excluded_count=excluded,
                issue=_prep_issue(error),
            )
        )
    return tuple(out)


def _cause(reason: object, to_status: str) -> str:
    text = str(reason or "").lower()
    if "recon" in text:
        return "reconciliation_break"
    if "recovered" in text:
        return "drawdown_recovery"
    if "drawdown" in text:
        return "drawdown"
    if "kill" in text:
        return "kill_switch"
    if to_status in ("PAPER_TRADING", "ACTIVE") and ("approv" in text or "verified" in text):
        return "owner_approval"
    return "other"


def _strategy(root: Path) -> tuple[str | None, tuple[TransitionRow, ...]]:
    text = _read_text(root / "strategy_state.json")
    if text is None:
        return None, ()
    try:
        raw = json.loads(text)
    except ValueError:
        return None, ()
    if not isinstance(raw, dict):
        return None, ()
    status = raw.get("status") if raw.get("status") in STRATEGY_STATUSES else None
    rows: list[TransitionRow] = []
    for item in raw.get("transitions") or ():
        if not isinstance(item, dict):
            continue
        at = _aware(item.get("occurred_at"))
        source, target = item.get("from_status"), item.get("to_status")
        if at is None or source not in STRATEGY_STATUSES or target not in STRATEGY_STATUSES:
            continue
        rows.append(TransitionRow(source, target, at, _cause(item.get("reason"), target)))
    return status, tuple(rows)


def _reports(root: Path) -> tuple[ReportRow, ...]:
    folder = root / "reports"
    if not folder.is_dir():
        return ()
    names = sorted(
        (p for p in folder.glob("*.json") if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name)),
        reverse=True,
    )[:REPORT_LIMIT]
    out: list[ReportRow] = []
    for path in names:
        text = _read_text(path)
        if text is None:
            continue
        try:
            raw = json.loads(text)
            date.fromisoformat(path.stem)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        nav, drawdown = _number(raw.get("nav")), _number(raw.get("drawdown"))
        status = raw.get("strategy_status")
        if nav is None or drawdown is None or status not in STRATEGY_STATUSES:
            continue
        recon = raw.get("reconciliation")
        clean = recon.get("clean") if isinstance(recon, dict) else None
        fees = raw.get("fees") if isinstance(raw.get("fees"), list) else []
        out.append(
            ReportRow(
                session=path.stem,
                generated_at=_aware(raw.get("generated_at")),
                nav=nav,
                daily_return=_number(raw.get("daily_return")),
                drawdown=max(drawdown, 0.0),
                strategy_status=status,
                reconciliation_clean=clean if isinstance(clean, bool) else None,
                fills=len(raw["fills"]) if isinstance(raw.get("fills"), list) else 0,
                fees=sum(
                    max(_number(f.get("amount")) or 0.0, 0.0) for f in fees if isinstance(f, dict)
                ),
            )
        )
    return tuple(out)


def read_operations(root: Path) -> OperationsData:
    jobs = _jobs(root)
    preparations = _preparations(root)
    status, transitions = _strategy(root)
    reports = _reports(root)
    if not jobs and not preparations and status is None and not reports:
        raise SourceUnavailable("empty")
    stamps: list[datetime] = [j.at for j in jobs] + [t.at for t in transitions]
    stamps += [p.prepared_at for p in preparations if p.prepared_at is not None]
    stamps += [r.generated_at for r in reports if r.generated_at is not None]
    return OperationsData(
        observed_at=max(stamps) if stamps else None,
        jobs=jobs,
        preparations=preparations,
        strategy_status=status,
        transitions=transitions,
        reports=reports,
    )


__all__ = ["JOB_LOG", "OperationsData", "read_operations"]
