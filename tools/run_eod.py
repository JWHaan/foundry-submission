"""End-of-day job (module 05e): reconcile, record NAV, monitor drawdown, write the report.

    .venv/bin/python tools/run_eod.py --root /var/lib/foundry/data

Runs after the close (systemd ``foundry-eod.timer``; ``foundry.ops.schedule eod``
guards the window). Steps, each from durable sources:

1. Broker read and S8-style reconciliation (``LedgerSync`` + ``LedgerReconciler``),
   which also records inferred fee events. Any break suspends the strategy (sticky;
   only a human clears it) and activates nothing else.
2. NAV = broker economic cash + positions at their broker marks, recorded once per
   session in the ledger.
3. Drawdown from peak recorded NAV: >= ``monitoring.watch_drawdown`` (7%) moves ACTIVE
   to WATCH; >= ``monitoring.suspend_drawdown`` (10%) suspends. Recovery from WATCH back
   to ACTIVE happens when drawdown falls below the watch line.
4. ``reports/<session>.json``: NAV, daily return, drawdown, positions, fills, fees,
   reconciliation and strategy status, for the module 08 report.

Exit codes: 0 clean, 2 reconciliation break or suspension, 1 error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import record_to_json
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType
from foundry.broker.fills import LedgerSync
from foundry.broker.mcp import McpSession
from foundry.broker.reader import MoomooBrokerReader
from foundry.broker.reconcile import LedgerReconciler
from foundry.cloud.execution_contract import PaperAccountContext
from foundry.core.config import Settings
from foundry.core.enums import StrategyStatus
from foundry.data.bars import sessions_before
from foundry.domain.strategy import StrategyStateMachine
from foundry.ledger import LedgerStore
from foundry.ops.runtime import LiveRuntimeControls
from foundry.ops.schedule import ET, Job, SessionKind, eod_anchor, session_day, should_run
from foundry.risk.kill_switch import KillSwitch
from foundry.risk.kill_switch_store import SqliteKillSwitchStore

REPO = Path(__file__).resolve().parents[1]


def _skipped(session: date, reason: str) -> tuple[int, dict]:
    """An intentional no-run: exit clean, record nothing, demand no baseline."""

    return 0, {"session": session.isoformat(), "skipped": reason}


def _refused(root: Path, session: date, reason: str, **extra: object) -> tuple[int, dict]:
    """A run durable safety state has blocked: report the refusal, exit non-zero.

    Unlike ``_skipped`` this is not a clean no-run — the session still gets a
    ``reports/<session>.json`` record and the caller exits with the
    reconciliation/suspension code so the refusal cannot pass silently.
    """

    report = {
        "session": session.isoformat(),
        "generated_at": datetime.now(ET).isoformat(),
        "skipped": reason,
        **extra,
    }
    reports = root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / f"{session.isoformat()}.json"
    # A refusal stub must not overwrite a complete report already recorded for
    # the session — the earlier record carries the real nav/drawdown.
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = None
        if existing is not None and "skipped" not in existing:
            print(
                f"run_eod: refused ({reason}) for {session.isoformat()}; "
                "keeping existing report",
                file=sys.stderr,
            )
            return 2, report
    path.write_text(
        json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8"
    )
    print(f"run_eod: refused ({reason}) for {session.isoformat()}", file=sys.stderr)
    return 2, report


def _gate(session: date, local: datetime) -> tuple[int, dict] | None:
    """Refuse the run for a date with no live session state to close out.

    A market holiday or off-calendar date has no NAV to take, so EOD must not
    demand a ledger baseline or touch the broker. On an early-close session the
    EOD anchor is a hard deadline: past it the day's marks are stale post-close
    state, and recording them would corrupt the final scoring snapshot. A run
    for today's session must also sit inside the published EOD slot.
    """

    day = session_day(session)
    if day is None:
        return _skipped(session, "not_a_session")
    if day.kind is SessionKind.CLOSED:
        return _skipped(session, "market_holiday_skip")
    if local.date() < session:
        return _skipped(session, "session_not_started")
    if day.kind is SessionKind.EARLY_CLOSE and local >= eod_anchor(session):
        return _skipped(session, "eod_anchor_passed")
    if session == local.date():
        decision = should_run(Job.EOD, local)
        if not decision.run:
            return _skipped(session, decision.skip.value if decision.skip else "outside_slot")
    return None


def _transition(runtime: LiveRuntimeControls, target: StrategyStatus, reason: str) -> str:
    strategy = runtime.strategy()
    if strategy.status is target:
        return target.value
    moved, transition = StrategyStateMachine.transition(
        strategy, target, actor="monitor", reason=reason
    )
    runtime.save_strategy(moved, transition)
    return moved.status.value


def run(root: Path, session: date, *, now: datetime | None = None) -> tuple[int, dict]:
    local = now if now is not None else datetime.now(ET)
    if local.tzinfo is None or local.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    gate = _gate(session, local.astimezone(ET))
    if gate is not None:
        return gate
    live = json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))
    settings = Settings.load(REPO / "configs" / "risk.yml")
    account = PaperAccountContext(**live["account"])
    state = json.loads((root / live["strategy_state"]).read_text(encoding="utf-8"))
    token = Path(os.environ.get("FOUNDRY_MOOMOO_TOKEN") or REPO / live["moomoo_token"])
    mcp = McpSession(token.resolve())
    try:
        broker = MoomooBrokerReader(mcp, account)
        store = ArtifactStore(root / "artifacts")
        ledger = LedgerStore((root / "ledger.sqlite").resolve(), account=account)
        if not ledger.has_baseline:
            raise SystemExit("ledger has no baseline: run a cycle first")
        kill_path = root / "kill.sqlite"
        if not kill_path.exists():
            # A missing kill store after a baseline exists is not a fresh start —
            # recreating it would silently clear an active kill switch.
            return _refused(
                root,
                session,
                "kill_store_missing",
                detail="kill.sqlite is absent; refusing to recreate safety state",
            )
        kill_store = SqliteKillSwitchStore(kill_path)
        kill_switch = KillSwitch(kill_store)
        if kill_switch.active:
            switch = kill_switch.state
            return _refused(
                root,
                session,
                "kill_switch_active",
                kill_switch={
                    "activated_by": switch.activated_by,
                    "reason": switch.reason,
                },
            )
        runtime = LiveRuntimeControls(
            repo=REPO,
            state_path=root / live["strategy_state"],
            prepared=None,
            broker=broker,
            quotes_session=mcp,
            limiter=None,
            settings=settings,
            clock=lambda: datetime.now(ET),
        )
        run_stamp = RunStamp(
            run_id=f"eod-{session.isoformat()}",
            cycle_date=session,
            strategy_id=state["strategy_id"],
            strategy_hash=state["strategy_hash"],
            data_cutoff=sessions_before(session, 1)[-1],
        )
        execution_path = store.root / "execution.sqlite"
        recon = LedgerReconciler(
            ledger,
            account=account,
            now=lambda: datetime.now(ET),
            sync=LedgerSync(ledger, store, execution_path=execution_path, account=account),
            # The EOD run id owns no claims; match the session's cycle-run claims.
            session_scope=True,
        ).reconcile(run=run_stamp, broker=broker)
        if recon.requires_kill_switch:
            kill_switch.activate(
                actor="eod",
                reason="unmatched broker order",
                occurred_at=datetime.now(ET),
            )
            return _refused(
                root,
                session,
                "kill_switch_activated",
                reconciliation=record_to_json(recon, ArtifactType.RECONCILIATION),
            )

        positions, cash = broker.positions(), broker.cash()
        nav = round(cash + sum(p.quantity * p.market_price for p in positions), 2)
        if nav < 0:
            # The worst possible drawdown: record_nav would raise on a negative
            # amount and produce no report and no suspension, so handle it first.
            status = StrategyStatus(
                _transition(
                    runtime, StrategyStatus.SUSPENDED, f"nav non-positive ({nav})"
                )
            )
            return _refused(
                root,
                session,
                "nav_non_positive",
                nav=nav,
                cash=round(cash, 2),
                strategy_status=status.value,
                reconciliation=record_to_json(recon, ArtifactType.RECONCILIATION),
            )
        ledger.record_nav(session=session, nav=nav, observed_at=datetime.now(ET))
        history = ledger.navs()
        peak = max(v for _, v in history)
        prior = [v for d, v in history if d < session]
        daily_return = (nav / prior[-1] - 1) if prior and prior[-1] > 0 else None
        drawdown = 1 - nav / peak if peak > 0 else 0.0

        status = runtime.strategy().status
        monitoring = settings.monitoring
        if not recon.clean:
            if status in (StrategyStatus.ACTIVE, StrategyStatus.WATCH):
                status = StrategyStatus(
                    _transition(runtime, StrategyStatus.SUSPENDED, "recon_break")
                )
        elif drawdown >= monitoring.suspend_drawdown:
            if status in (StrategyStatus.ACTIVE, StrategyStatus.WATCH):
                status = StrategyStatus(
                    _transition(runtime, StrategyStatus.SUSPENDED, f"drawdown {drawdown:.2%}")
                )
        elif drawdown >= monitoring.watch_drawdown and status is StrategyStatus.ACTIVE:
            status = StrategyStatus(
                _transition(runtime, StrategyStatus.WATCH, f"drawdown {drawdown:.2%}")
            )
        elif drawdown < monitoring.watch_drawdown and status is StrategyStatus.WATCH:
            status = StrategyStatus(
                _transition(runtime, StrategyStatus.ACTIVE, f"drawdown {drawdown:.2%} recovered")
            )

        view = ledger.view()
        gross = sum(abs(p.quantity * p.market_price) for p in positions)
        net = sum(p.quantity * p.market_price for p in positions)
        report = {
            "session": session.isoformat(),
            "generated_at": datetime.now(ET).isoformat(),
            "nav": nav,
            "cash": round(cash, 2),
            "daily_return": daily_return,
            "peak_nav": peak,
            "drawdown": round(drawdown, 6),
            "strategy_status": status.value,
            "gross_exposure": gross / nav if nav > 0 else None,
            "net_exposure": net / nav if nav > 0 else None,
            "positions": [
                {"symbol": p.symbol, "qty": p.quantity, "mark": p.market_price}
                for p in sorted(positions, key=lambda p: p.symbol)
            ],
            "fills": [
                {
                    "broker_order_id": f.broker_order_id,
                    "intent_id": f.intent_id,
                    "qty": f.cumulative_quantity,
                    "notional": f.cumulative_notional,
                }
                for f in view.fills
            ],
            "fees": [
                {"broker_order_ids": list(f.broker_order_ids), "amount": f.amount}
                for f in view.fees
            ],
            "financing": [
                {
                    "as_of": f.as_of.isoformat(),
                    "amount": f.amount,
                    "short_notional": f.short_notional,
                    "days": f.days,
                }
                for f in view.financing
            ],
            "reconciliation": record_to_json(recon, ArtifactType.RECONCILIATION),
        }
        reports = root / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"{session.isoformat()}.json").write_text(
            json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8"
        )
        code = 0 if recon.clean and status is not StrategyStatus.SUSPENDED else 2
        return code, report
    finally:
        mcp.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--session", type=date.fromisoformat, default=datetime.now(ET).date())
    args = ap.parse_args(argv)
    try:
        code, report = run(args.root.resolve(), args.session)
    except Exception as exc:
        print(f"run_eod: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if report.get("skipped"):
        print(json.dumps(report, sort_keys=True))
        return code
    print(
        json.dumps(
            {
                k: report[k]
                for k in ("session", "nav", "daily_return", "drawdown", "strategy_status")
            }
        )
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
