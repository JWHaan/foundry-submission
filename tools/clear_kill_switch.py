"""Clear the sticky kill switch on a human owner's explicit instruction.

Only a named human may clear (``KillSwitch.clear`` refuses without confirmation).
The command prints the active state first and refuses unless ``--i-am-the-owner``
is passed together with ``--actor`` and a ``--reason`` for the audit record.

    uv run python tools/clear_kill_switch.py --root /var/lib/foundry/data \\
        --actor <owner> --reason "<why it is safe>" --i-am-the-owner
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from foundry.risk.kill_switch import KillSwitch
from foundry.risk.kill_switch_store import SqliteKillSwitchStore


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--actor", required=True, help="the human owner clearing the switch")
    ap.add_argument("--reason", required=True, help="why clearing is safe (audit record)")
    ap.add_argument("--i-am-the-owner", action="store_true", dest="confirmed")
    args = ap.parse_args(argv)
    path = args.root / "kill.sqlite"
    if not path.exists():
        print(f"no kill-switch store at {path}", file=sys.stderr)
        return 1
    switch = KillSwitch(SqliteKillSwitchStore(path))
    before = switch.state
    print("before:", json.dumps(asdict(before), default=str))
    if not before.active:
        print("kill switch is not active; nothing to clear")
        return 0
    if not args.confirmed or not args.reason.strip():
        print("refused: pass --i-am-the-owner and a non-empty --reason", file=sys.stderr)
        return 2
    after = switch.clear(
        actor=f"{args.actor.strip()} ({args.reason.strip()})"[:200],
        human_confirmed=True,
        occurred_at=datetime.now(UTC),
    )
    print("after:", json.dumps(asdict(after), default=str))
    return 0 if not after.active else 1


if __name__ == "__main__":
    raise SystemExit(main())
