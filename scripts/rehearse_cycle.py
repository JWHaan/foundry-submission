"""Dry-run rehearsal of the full live cycle with a shifted clock. Places no orders.

Nightly form (``foundry-rehearsal.timer``, 00:40 ET on session days)::

    .venv/bin/python scripts/rehearse_cycle.py --root /var/lib/foundry/rehearsal/2026-11-24 \\
        --start 2026-11-24T07:25 --prepare --seed-from /var/lib/foundry/data \\
        --result /var/lib/foundry/data/ops/rehearsal/2026-11-24.json

Builds the production runner (``tools/run_cycle.build_runner``) with
``CycleConfig(dry_run=True, no_executor=True)`` and a clock that starts at ``--start``
(America/New_York) and advances in real time. The real Researcher, PM and Risk Auditor
cloud seats run on the real book and real Moomoo reads, so a seat that defaults (the
11-23 failure) shows up hours before the 07:20 ET production cycle. ``build_runner``
refuses a substitute clock unless the run is a dry run, and ``--no-executor`` stops after
S6, so nothing can reach the broker. Use a root separate from the production data root:
the rehearsal creates its own ledger baseline, artifacts and progress.

``--prepare`` runs the market-data preparation for the start's session into the
rehearsal root, which must happen after 00:00 ET of that session (market caps are dated
to it) and before ``--start`` (a preparation later than the shifted clock is rejected as
"invalid preparation timestamp", which is what stopped the 11-23 08:04 rehearsal).
``--prepared-from`` instead copies an existing preparation and is only valid when that
preparation predates ``--start``.

Result (also written to ``--result``): ``pass`` (exit 0) when S1-S6 completed and every
seat returned a valid review, ``degraded`` (exit 4) when a seat defaulted or timed out,
``fail`` (exit 3) otherwise, ``skipped`` (exit 0) on non-session days.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

from foundry.ops.interfaces import CycleConfig
from foundry.ops.schedule import ET, SessionKind, session_day

REPO = Path(__file__).resolve().parents[1]


class ShiftedClock:
    def __init__(self, start: datetime) -> None:
        self._offset = start - datetime.now(ET)

    def now_et(self) -> datetime:
        return datetime.now(ET) + self._offset


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: The rehearsal's own seats; it stops after S6, so the Executor never runs.
REHEARSED_SEATS = frozenset({"researcher", "pm", "risk_auditor"})


def shifted_clock_quote_stop(summary: dict) -> bool:
    """S6 re-checks quote age against the cycle clock (5 min). With the clock shifted
    hours ahead of real time every live quote looks stale, so S6 always stops on
    ``stale_data`` here; production checks the same guard on the real clock (11-20 S6
    passed at 07:28 ET). This is the only stop the rehearsal treats as expected."""
    stop = summary.get("stop") or {}
    return summary.get("reason") == "stale_data" and stop.get("stage") == "S6"


def classify(summary: dict) -> tuple[str, int]:
    health = summary.get("seat_health") or {}
    reached_s6 = summary.get("reason") == "no_executor" or shifted_clock_quote_stop(summary)
    if not reached_s6:
        return "fail", 3
    healthy = ("valid", "retried")
    if set(health) != REHEARSED_SEATS or any(s not in healthy for s in health.values()):
        return "degraded", 4
    return "pass", 0


def result_record(summary: dict, status: str, start: datetime) -> dict:
    details = summary.get("seat_details") or {}
    return {
        "session": start.date().isoformat(),
        "rehearsed_at": datetime.now(ET).isoformat(),
        "clock_start": start.isoformat(),
        "status": status,
        "reason": summary.get("reason"),
        "stop": summary.get("stop"),
        "note": (
            "S6 quote-age guard not testable with a shifted clock; S1-S5 seats rehearsed"
            if shifted_clock_quote_stop(summary)
            else None
        ),
        "run_id": summary.get("run_id"),
        "seat_health": summary.get("seat_health") or {},
        "seat_details": {
            seat: {k: d.get(k) for k in ("outcome", "credits", "timed_out", "notes")}
            for seat, d in details.items()
            if isinstance(d, dict)
        },
    }


def _write(path: Path | None, record: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, required=True, help="rehearsal root (not production)")
    ap.add_argument("--start", required=True, help="ET wall time to start at, ISO format")
    source = ap.add_mutually_exclusive_group()
    source.add_argument(
        "--prepared-from",
        type=Path,
        help="copy market-data.sqlite and strategy_state.json from this data root",
    )
    source.add_argument(
        "--prepare",
        action="store_true",
        help="prepare the start session's market data into --root (needs --seed-from)",
    )
    ap.add_argument(
        "--seed-from",
        type=Path,
        help="production data root: copies strategy_state.json and warms bars.sqlite",
    )
    ap.add_argument("--result", type=Path, help="write the rehearsal result JSON here")
    args = ap.parse_args(argv)
    start = datetime.fromisoformat(args.start).replace(tzinfo=ET)
    day = session_day(start.date())
    if day is None or day.kind is SessionKind.CLOSED:
        record = {"session": start.date().isoformat(), "status": "skipped"}
        print(json.dumps(record))
        return 0
    if args.root.exists() and any(args.root.iterdir()):
        print(f"rehearse_cycle: {args.root} is not empty; use a fresh root", file=sys.stderr)
        return 2
    if args.prepare and args.seed_from is None:
        ap.error("--prepare needs --seed-from")
    args.root.mkdir(parents=True, exist_ok=True)
    if args.prepared_from:
        for name in ("market-data.sqlite", "strategy_state.json"):
            shutil.copy2(args.prepared_from / name, args.root / name)
    if args.seed_from:
        shutil.copy2(args.seed_from / "strategy_state.json", args.root / "strategy_state.json")
        bars = args.seed_from / "bars.sqlite"
        if bars.exists():
            shutil.copy2(bars, args.root / "bars.sqlite")
    if args.prepare:
        if datetime.now(ET) >= start:
            print("rehearse_cycle: --prepare must run before --start", file=sys.stderr)
            return 2
        try:
            _load_tool("prepare_market_data").main(
                ["--root", str(args.root), "--session", start.date().isoformat()]
            )
        except SystemExit as exc:
            if exc.code not in (0, None):
                record = {
                    "session": start.date().isoformat(),
                    "rehearsed_at": datetime.now(ET).isoformat(),
                    "status": "fail",
                    "reason": "data_preparation",
                    "stop": None,
                    "seat_health": {},
                }
                _write(args.result, record)
                print(json.dumps(record))
                return 3

    run_cycle = _load_tool("run_cycle")
    config = CycleConfig(dry_run=True, no_executor=True)
    try:
        runner = run_cycle.build_runner(args.root, config, clock=ShiftedClock(start))
        summary = runner.run()
    except Exception as exc:
        summary = {"reason": "exception", "stop": {"error": f"{type(exc).__name__}: {exc}"}}
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    status, code = classify(summary)
    record = result_record(summary, status, start)
    _write(args.result, record)
    print(f"rehearsal {record['session']}: {status.upper()} seats={record['seat_health']}")
    return code


if __name__ == "__main__":
    sys.exit(main())
