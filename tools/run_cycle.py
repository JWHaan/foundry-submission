"""Run one durable, fail-closed Foundry cycle."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from foundry.cloud.gate_confirm import SubmissionLimiter, UnlimitedLimiter
from foundry.ops.interfaces import Clock, CycleConfig
from foundry.ops.schedule import ET, SessionKind, Skip, execution_window, session_day

REPO = Path(__file__).resolve().parents[1]

if TYPE_CHECKING:
    from foundry.ops.cycle import CycleRunner
    from foundry.ops.retry import RetryGrant


def _skip(root: Path, session: date, reason: str, now: datetime) -> dict:
    """Record an intentional no-run day in the durable progress store.

    A date with no market session never reaches ``build_runner``: no token file
    is read, no broker or feed is polled, no seat is invoked. The skip is
    recorded in ``cycle.sqlite`` (the same store a real run would use) so the
    day reads as a deliberate skip, not an error stop.
    """

    from foundry.ops.progress import ProgressStore

    store = ProgressStore(root / "artifacts" / "cycle.sqlite")
    store.record_skip(session=session, reason=reason, now=now)
    return {"session": session.isoformat(), "status": "skipped", "reason": reason}


def validate_limiter(limiter: SubmissionLimiter, *, dry_run: bool) -> None:
    if isinstance(limiter, UnlimitedLimiter) and not dry_run:
        raise ValueError(
            "UnlimitedLimiter requires --dry-run; production needs a persisted limiter"
        )


def build_runner(
    root: Path,
    config: CycleConfig,
    *,
    clock: Clock | None = None,
    retry_grant: RetryGrant | None = None,
) -> CycleRunner:
    """Wire the live cycle from configs/live.json, the data root and the secrets.

    ``clock`` is for the dry-run rehearsal only (``scripts/rehearse_cycle.py``), which
    refuses to run without ``dry_run``; production always uses the system clock.
    ``retry_grant`` is an already-parsed owner-signed authorization for one extra
    attempt on a sealed session; ``main`` verifies it before the runner starts.
    """

    from foundry.artifacts.envelope import RunStamp
    from foundry.artifacts.pack import ContextPackIndex
    from foundry.artifacts.store import ArtifactStore
    from foundry.broker.fills import LedgerSync, bootstrap_ledger
    from foundry.broker.mcp import McpSession
    from foundry.broker.reader import MoomooBrokerReader
    from foundry.broker.reconcile import LedgerReconciler
    from foundry.cloud.client import HttpQoderClient
    from foundry.cloud.deploy import load_seat_spec
    from foundry.cloud.execution_contract import PaperAccountContext
    from foundry.cloud.runner import SeatRunner
    from foundry.core.config import Settings
    from foundry.core.ids import content_hash
    from foundry.data.bars import sessions_before
    from foundry.ledger import LedgerStore
    from foundry.ops.cycle import CycleRunner
    from foundry.ops.limiter import SqliteSubmissionLimiter
    from foundry.ops.runtime import CachedBrokerReader, LiveRuntimeControls
    from foundry.portfolio.planner import SettingsOrderPlanner
    from foundry.risk.kill_switch import KillSwitch
    from foundry.risk.kill_switch_store import SqliteKillSwitchStore
    from foundry.signals.book import LiveSignalBookBuilder, MarketDataInputs, PreparedDataStore
    from foundry.strategy.live import LiveStrategyLoader

    if clock is not None and not config.dry_run:
        raise ValueError("a substitute clock is only allowed for dry runs")
    if retry_grant is not None:
        # Local import keeps tools/* importable without the retry module's deps.
        from foundry.ops.retry import RetryGrant

        if not isinstance(retry_grant, RetryGrant):
            raise TypeError("retry_grant must be a foundry.ops.retry.RetryGrant")
    clock = clock or SystemClock()
    root = root.resolve()
    live = json.loads((REPO / "configs" / "live.json").read_text(encoding="utf-8"))
    settings = Settings.load(REPO / "configs" / "risk.yml")
    account = PaperAccountContext(**live["account"])
    state_path = root / live["strategy_state"]
    state = json.loads(state_path.read_text(encoding="utf-8"))

    token = Path(os.environ.get("FOUNDRY_MOOMOO_TOKEN") or REPO / live["moomoo_token"])
    session = McpSession(token.resolve())
    # Each read is reused for a few seconds so S7's per-confirmation checks stay inside
    # Moomoo's rate limit (foundry.ops.runtime.READ_TTL_S).
    broker = CachedBrokerReader(MoomooBrokerReader(session, account, clock=clock.now_et))
    store = ArtifactStore(root / "artifacts")
    ledger = LedgerStore(root / "ledger.sqlite", account=account)
    limiter = SqliteSubmissionLimiter(root / "limiter.sqlite")
    kill_path = root / "kill.sqlite"
    kill_store = (
        SqliteKillSwitchStore(kill_path)
        if kill_path.exists()
        else SqliteKillSwitchStore.create(kill_path)
    )
    prepared = PreparedDataStore(root)
    cycle_date = clock.now_et().date()
    data_cutoff = sessions_before(cycle_date, 1)[-1]
    if not ledger.has_baseline:
        bootstrap_ledger(
            ledger,
            broker=broker,
            account=account,
            execution_path=store.root / "execution.sqlite",
            run=RunStamp(
                run_id="ledger-baseline",
                cycle_date=cycle_date,
                strategy_id=state["strategy_id"],
                strategy_hash=state["strategy_hash"],
                data_cutoff=data_cutoff,
            ),
            now=clock.now_et(),
        )
    runtime = LiveRuntimeControls(
        repo=REPO,
        state_path=state_path,
        prepared=prepared,
        broker=broker,
        quotes_session=session,
        limiter=limiter,
        settings=settings,
        clock=clock.now_et,
    )
    seats = {
        seat: load_seat_spec(
            REPO, seat, environment_id=live["environment_id"], vault_ids=live["vaults"]
        )
        for seat in ("researcher", "pm", "risk_auditor", "executor")
    }
    pack = ContextPackIndex(pack_sha256=content_hash([]), built_at=clock.now_et(), evidence=())
    return CycleRunner(
        store=store,
        builder=LiveSignalBookBuilder(
            prepared=prepared,
            inputs=MarketDataInputs(
                membership_file=REPO / "data/universe/sp500_membership_available_5y.csv",
                overrides_file=REPO / "configs/membership_overrides.csv",
                settings=settings,
            ),
            store=store,
            strategy_loader=LiveStrategyLoader(REPO),
            frozen_file=state["frozen_file"],
            clock=clock.now_et,
        ),
        planner=SettingsOrderPlanner(settings, clock),
        broker=broker,
        reconciler=LedgerReconciler(
            ledger,
            account=account,
            now=clock.now_et,
            sync=LedgerSync(
                ledger, store, execution_path=store.root / "execution.sqlite", account=account
            ),
        ),
        runtime=runtime,
        clock=clock,
        kill_switch=KillSwitch(kill_store),
        account=account,
        limiter=limiter,
        seat_runner=SeatRunner(HttpQoderClient(), store),
        seats=seats,
        pack=pack,
        data_cutoff=data_cutoff,
        settings=settings,
        config=config,
        retry_grant=retry_grant,
    )


class SystemClock:
    def now_et(self) -> datetime:
        return datetime.now(ET)


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Foundry data root")
    parser.add_argument("--dry-run", action="store_true", help="deny all order confirmations")
    parser.add_argument("--no-executor", action="store_true", help="stop after S6")
    parser.add_argument(
        "--retry-token",
        type=Path,
        default=None,
        help="owner-signed single-use grant JSON authorizing one extra attempt",
    )
    parser.add_argument(
        "--retry-signers",
        type=Path,
        default=Path("/etc/foundry/late-start.allowed_signers"),
        help="ssh allowed_signers file trusted to sign retry grants",
    )
    args = parser.parse_args(argv)
    config = CycleConfig(dry_run=args.dry_run, no_executor=args.no_executor)
    local = now if now is not None else datetime.now(ET)
    if local.tzinfo is None or local.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    local = local.astimezone(ET)
    day = session_day(local.date())
    if day is None or day.kind is SessionKind.CLOSED:
        reason = Skip.NOT_A_SESSION.value if day is None else Skip.MARKET_HOLIDAY_SKIP.value
        summary = _skip(args.root.resolve(), local.date(), reason, local)
        print(json.dumps(summary, sort_keys=True))
        return 0
    try:
        grant = None
        if args.retry_token is not None:
            from foundry.ops.retry import load_grant

            grant = load_grant(args.retry_token)
        # The keyword is only sent when a grant exists, so wrappers built against
        # the original ``build_runner(root, config, *, clock=None)`` still work.
        runner = (
            build_runner(args.root, config, retry_grant=grant)
            if grant is not None
            else build_runner(args.root, config)
        )
        validate_limiter(runner.limiter, dry_run=config.dry_run)
        if grant is not None:
            # Verified here, after the runner wired its real seat deadlines and
            # bound account but before any stage runs: the grant must name this
            # session and account, be unexpired, still be inside the hard
            # execution window, and carry a signature from a trusted owner key.
            from foundry.ops.retry import verify_grant

            _, deadline = execution_window(
                local.date(), execution_seconds=runner.seats["executor"].deadline_s
            )
            verify_grant(
                grant,
                allowed_signers=args.retry_signers,
                now=local,
                session=local.date(),
                account_id=runner.account.acc_id,
                executor_deadline=deadline,
            )
        summary = runner.run()
    except Exception as exc:
        print(f"run_cycle: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return cycle_exit_code(summary)


#: Exit codes for the host job log (infra/bin/foundry-job -> ops/jobs.jsonl -> dashboard).
EXIT_OK = 0
EXIT_STOPPED = 3
#: The cycle completed, but at least one cloud seat did not return a valid review, so the
#: day ran on conservative defaults (11-23: a defaulted Researcher froze entries and the
#: session sealed with no orders while exiting 0). Distinct so it is never silent.
EXIT_DEGRADED = 4


#: Seat states that produced a usable review. "retried" is a valid review on the second
#: submission (11-24 07:20: exiting 4 for it raised a false alarm on a healthy cycle).
HEALTHY_SEAT_STATES = frozenset({"valid", "retried"})


def degraded_seats(summary: dict) -> list[str]:
    health = summary.get("seat_health") or {}
    return sorted(seat for seat, state in health.items() if state not in HEALTHY_SEAT_STATES)


def cycle_exit_code(summary: dict) -> int:
    if not (summary.get("status") == "completed" or summary.get("reason") == "no_executor"):
        return EXIT_STOPPED
    seats = degraded_seats(summary)
    if seats:
        retry = (
            " A no_orders session is retryable with an owner-signed grant"
            " (tools/run_cycle.py --retry-token) before the executor deadline."
            if summary.get("reason") == "no_orders"
            else ""
        )
        print(
            f"run_cycle: DEGRADED seats={','.join(seats)} reason={summary.get('reason')}.{retry}",
            file=sys.stderr,
        )
        return EXIT_DEGRADED
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
