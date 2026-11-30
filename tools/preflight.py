"""Pre-open readiness check: find what would break the 07:20 ET cycle while there is time.

    .venv/bin/python tools/preflight.py --root /var/lib/foundry/data [--offline]

Runs from ``foundry-preflight.timer`` at 06:30 ET on session days, 50 minutes before the
cycle. It is read-only towards the production root: no store is created, no session is
claimed, no cloud session is started and no order tool exists on this path. Network probes
are one authenticated Qoder ``GET /agents/{id}`` per seat and one Moomoo account/cash read.

Each check is ``ok``, ``warn``, ``fail`` or ``skip``. Exit 0 when nothing failed, 1 when
something did; the result is written to ``ops/preflight/<session>.json`` and the job log,
and a failure raises the optional push alert (``foundry.ops.alert``). The preflight does
not gate the cycle: the cycle keeps its own fail-closed guards. Its job is the early warning
the 11-20 and 11-23 sessions did not have.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from foundry.ops.schedule import ET, SessionKind, session_day  # noqa: E402

SEATS = ("researcher", "pm", "risk_auditor", "executor")
#: Where tools/run_cycle.py looks for retry signers by default.
RETRY_SIGNERS = Path("/etc/foundry/late-start.allowed_signers")
DISK_FAIL_BYTES = 1 * 1024**3
DISK_WARN_BYTES = 5 * 1024**3


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: str  # ok | warn | fail | skip
    detail: str = ""


def _live() -> dict:
    return json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))


def _registry() -> dict:
    return json.loads((REPO / "agents" / "registry.json").read_text(encoding="utf-8"))


def previous_session(session: date) -> date:
    from foundry.data.bars import sessions_before

    return sessions_before(session, 1)[-1]


# -- local checks (files only) --------------------------------------------------------


def check_code() -> Check:
    try:
        head = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(REPO), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return Check("code", "warn", f"git unavailable: {exc}")
    try:
        remote = subprocess.run(
            ["git", "-C", str(REPO), "ls-remote", "origin", "refs/heads/main"],
            capture_output=True, text=True, timeout=20, check=True,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        remote = []
    if dirty:
        return Check("code", "warn", f"HEAD {head} has uncommitted tracked changes")
    if not remote:
        return Check("code", "warn", f"HEAD {head}; origin/main unreachable")
    if not remote[0].startswith(head):
        return Check("code", "warn", f"HEAD {head} differs from origin/main {remote[0][:7]}")
    return Check("code", "ok", f"HEAD {head} = origin/main")


def check_seat_definitions() -> Check:
    from foundry.cloud.deploy import load_seat_spec

    if (REPO / "agents" / "deployment.pending.json").exists():
        return Check("seat_definitions", "fail", "pending cloud deployment journal present")
    live = _live()
    try:
        for seat in SEATS:
            load_seat_spec(
                REPO, seat, environment_id=live["environment_id"], vault_ids=live["vaults"]
            )
    except (ValueError, OSError, KeyError) as exc:
        return Check("seat_definitions", "fail", str(exc))
    return Check("seat_definitions", "ok", "all four seats match their registry pins")


def check_strategy(root: Path) -> Check:
    path = root / _live()["strategy_state"]
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Check("strategy", "fail", f"strategy state unreadable: {exc}")
    status = state.get("status")
    if status not in {"ACTIVE", "WATCH"}:
        return Check("strategy", "fail", f"strategy status {status}")
    return Check("strategy", "ok", f"{state.get('strategy_id')} {status}")


def check_kill_switch(root: Path) -> Check:
    from foundry.risk.kill_switch_store import SqliteKillSwitchStore

    path = root / "kill.sqlite"
    if not path.exists():
        return Check("kill_switch", "warn", "kill.sqlite missing (cycle will create it)")
    try:
        state = SqliteKillSwitchStore(path).load()
    except (OSError, ValueError) as exc:
        return Check("kill_switch", "fail", f"unreadable: {exc}")
    if state.active:
        return Check("kill_switch", "fail", f"ACTIVE: {state.reason} by {state.activated_by}")
    return Check("kill_switch", "ok", "inactive")


def check_session_unclaimed(root: Path, session: date) -> Check:
    path = root / "artifacts" / "cycle.sqlite"
    if not path.exists():
        return Check("session_unclaimed", "warn", "no cycle progress store yet")
    # Read-only on purpose: ProgressStore() would set WAL mode and migrate the schema of
    # the production store (the first 11-24 preflight did exactly that).
    import sqlite3
    from contextlib import closing

    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)) as db:
            attempt = db.execute(
                "SELECT COUNT(*) FROM cycle_runs WHERE session = ?", (session.isoformat(),)
            ).fetchone()[0]
    except sqlite3.Error as exc:
        return Check("session_unclaimed", "fail", f"progress store unreadable: {exc}")
    if attempt:
        return Check(
            "session_unclaimed",
            "fail",
            f"{session} already has {attempt} run(s); only a signed retry can run it",
        )
    return Check("session_unclaimed", "ok", f"{session} not yet claimed")


def check_previous_eod(root: Path, session: date) -> Check:
    prev = previous_session(session)
    path = root / "reports" / f"{prev.isoformat()}.json"
    if not path.exists():
        return Check("previous_eod", "warn", f"no EOD report for {prev}")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Check("previous_eod", "fail", f"{path.name} unreadable: {exc}")
    if "skipped" in report:
        return Check("previous_eod", "fail", f"{prev} EOD refused: {report['skipped']}")
    recon = report.get("reconciliation") or {}
    if recon.get("breaks") or recon.get("unmatched_broker_orders"):
        return Check("previous_eod", "fail", f"{prev} reconciliation has breaks")
    if not (recon.get("positions_match") and recon.get("orders_match")):
        return Check("previous_eod", "fail", f"{prev} reconciliation did not match")
    return Check("previous_eod", "ok", f"{prev} reconciled clean")


def check_rehearsal(root: Path, session: date) -> Check:
    path = root / "ops" / "rehearsal" / f"{session.isoformat()}.json"
    if not path.exists():
        return Check("rehearsal", "warn", f"no rehearsal result for {session}")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return Check("rehearsal", "fail", f"unreadable: {exc}")
    status = result.get("status")
    health = result.get("seat_health") or {}
    if status == "pass":
        return Check("rehearsal", "ok", f"real seats valid: {health}")
    return Check(
        "rehearsal",
        "fail",
        f"{status}: reason={result.get('reason')} seats={health} stop={result.get('stop')}",
    )


def check_retry_signers() -> Check:
    if RETRY_SIGNERS.is_file():
        return Check("retry_signers", "ok", str(RETRY_SIGNERS))
    return Check("retry_signers", "warn", f"{RETRY_SIGNERS} missing: no signed retry possible")


def check_disk(root: Path) -> Check:
    free = shutil.disk_usage(root).free
    gib = free / 1024**3
    if free < DISK_FAIL_BYTES:
        return Check("disk", "fail", f"{gib:.1f} GiB free")
    if free < DISK_WARN_BYTES:
        return Check("disk", "warn", f"{gib:.1f} GiB free")
    return Check("disk", "ok", f"{gib:.1f} GiB free")


# -- network checks (read-only) -------------------------------------------------------


def check_qoder() -> Check:
    if not os.environ.get("QODER_ACCESS_TOKEN"):
        return Check("qoder", "fail", "QODER_ACCESS_TOKEN not set")
    from foundry.cloud.client import HttpQoderClient

    registry = _registry()
    try:
        with HttpQoderClient() as client:
            for seat in SEATS:
                pin = registry[seat]
                remote = client.get_agent(pin["agent_id"])
                if remote.get("version") != pin["version"]:
                    return Check(
                        "qoder",
                        "fail",
                        f"{seat}: cloud version {remote.get('version')} != pin {pin['version']}",
                    )
    except Exception as exc:
        return Check("qoder", "fail", f"{type(exc).__name__}: {exc}")
    return Check("qoder", "ok", "token valid; all seat versions match pins")


def check_broker() -> Check:
    from foundry.broker.mcp import McpSession
    from foundry.broker.reader import MoomooBrokerReader
    from foundry.cloud.execution_contract import PaperAccountContext

    live = _live()
    account = PaperAccountContext(**live["account"])
    token = Path(os.environ.get("FOUNDRY_MOOMOO_TOKEN") or REPO / live["moomoo_token"])
    if not token.is_file():
        return Check("broker", "fail", "Moomoo read token file missing")
    try:
        reader = MoomooBrokerReader(McpSession(token.resolve()), account)
        if reader.account() != account:
            return Check("broker", "fail", "broker account differs from pinned paper account")
        cash = reader.cash()
        positions = reader.positions()
    except Exception as exc:
        return Check("broker", "fail", f"{type(exc).__name__}: {exc}")
    if not math.isfinite(cash):
        return Check("broker", "fail", "non-finite cash")
    detail = f"paper {account.acc_id}: cash {cash:,.2f}, {len(positions)} positions"
    return Check("broker", "ok", detail)


def check_reconciliation(root: Path, session: date) -> Check:
    """What the cycle's pre-trade guard will see: the ledger against broker truth now.

    11-27: ``previous_eod`` was clean, yet the 07:33 guard found four stale
    ``fill_missing`` claims and a cash gap that had opened over the holiday, and
    suspended the strategy. The ledger is read from a private copy (it opens its file
    for writing), so the production store is never touched and nothing is recorded.
    """

    from foundry.broker.mcp import McpSession
    from foundry.broker.reader import MoomooBrokerReader
    from foundry.broker.reconcile import BrokerView, reconcile_views
    from foundry.cloud.execution_contract import PaperAccountContext
    from foundry.ledger.store import LedgerStore
    from foundry.telemetry.reader import SourceUnavailable, _wal_snapshot

    live = _live()
    account = PaperAccountContext(**live["account"])
    path = root / "ledger.sqlite"
    if not path.is_file():
        return Check("reconciliation", "warn", "no ledger yet")
    token = Path(os.environ.get("FOUNDRY_MOOMOO_TOKEN") or REPO / live["moomoo_token"])
    if not token.is_file():
        return Check("reconciliation", "fail", "Moomoo read token file missing")
    try:
        with _wal_snapshot(path) as copy:
            view = LedgerStore(copy, account=account).view()
        reader = MoomooBrokerReader(McpSession(token.resolve()), account)
        now = datetime.now(ET)
        broker = BrokerView(
            account=reader.account(),
            positions=reader.positions(),
            orders=reader.orders(session),
            cash=reader.cash(),
            observed_at=now,
        )
        recon = reconcile_views(view, broker, now)
    except SourceUnavailable as exc:
        return Check("reconciliation", "warn", f"ledger copy unavailable: {exc}")
    except Exception as exc:
        return Check("reconciliation", "fail", f"{type(exc).__name__}: {exc}")
    if recon.clean:
        return Check("reconciliation", "ok", "ledger matches broker positions, orders and cash")
    breaks = "; ".join(f"{b.break_type.value} {b.symbol or ''} {b.detail}" for b in recon.breaks)
    return Check("reconciliation", "fail", f"the cycle guard would stop: {breaks}"[:1000])


NETWORK_CHECKS: tuple[Callable[[], Check], ...] = (check_qoder, check_broker)


def run_checks(root: Path, session: date, *, offline: bool = False) -> list[Check]:
    checks = [
        check_code() if not offline else Check("code", "skip", "offline"),
        check_seat_definitions(),
        check_strategy(root),
        check_kill_switch(root),
        check_session_unclaimed(root, session),
        check_previous_eod(root, session),
        check_rehearsal(root, session),
        check_retry_signers(),
        check_disk(root),
    ]
    for probe in NETWORK_CHECKS:
        if offline:
            checks.append(Check(probe.__name__.removeprefix("check_"), "skip", "offline"))
            continue
        try:
            checks.append(probe())
        except Exception as exc:
            checks.append(Check(probe.__name__.removeprefix("check_"), "fail", repr(exc)))
    if offline:
        checks.append(Check("reconciliation", "skip", "offline"))
    else:
        checks.append(check_reconciliation(root, session))
    return checks


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="production data root")
    parser.add_argument("--offline", action="store_true", help="skip git/Qoder/Moomoo probes")
    parser.add_argument("--no-alert", action="store_true", help="never send the push alert")
    args = parser.parse_args(argv)
    local = (now or datetime.now(ET)).astimezone(ET)
    session = local.date()
    root = args.root.resolve()
    day = session_day(session)
    if day is None or day.kind is SessionKind.CLOSED:
        print(json.dumps({"session": session.isoformat(), "status": "skipped"}))
        return 0
    checks = run_checks(root, session, offline=args.offline)
    failed = [c for c in checks if c.status == "fail"]
    result = {
        "session": session.isoformat(),
        "checked_at": local.isoformat(),
        "status": "fail" if failed else "ok",
        "checks": [asdict(c) for c in checks],
    }
    out = root / "ops" / "preflight" / f"{session.isoformat()}.json"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"preflight: could not write {out}: {exc}", file=sys.stderr)
    width = max(len(c.name) for c in checks)
    for c in checks:
        print(f"{c.status.upper():4}  {c.name:<{width}}  {c.detail}")
    print(f"preflight {session}: {result['status'].upper()}")
    if failed and not args.no_alert:
        from foundry.ops.alert import send_alert

        send_alert(
            f"Foundry preflight FAILED {session}",
            [f"{c.name}: {c.detail}" for c in failed],
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
