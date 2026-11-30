"""Print the reasoning ledger for a run, a seat or a symbol.

    uv run python tools/reasoning_log.py --root /tmp/foundry-stub --run <run_id>
    uv run python tools/reasoning_log.py --root /tmp/foundry-stub --symbol TSLA

This reads the same ``reasoning`` table the dashboard's decision view uses.
"""

from __future__ import annotations

import argparse
import textwrap

from foundry.artifacts.store import ArtifactStore


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/tmp/foundry-stub")
    ap.add_argument("--run")
    ap.add_argument("--seat")
    ap.add_argument("--symbol")
    args = ap.parse_args()

    rows = ArtifactStore(args.root).reasoning(run_id=args.run, seat=args.seat, symbol=args.symbol)
    for r in rows:
        subject = r["symbol"] or r["subject"]
        head = f"{r['cycle_date']} {r['stage']} {r['seat']:12s} {subject:12s} {r['action']}"
        extras = []
        if r["codes"]:
            extras.append("codes=" + ",".join(r["codes"]))
        if r["confidence"]:
            extras.append(f"confidence={r['confidence']}")
        if r["evidence_refs"]:
            extras.append("evidence=" + ",".join(r["evidence_refs"]))
        if r["outcome"] and r["outcome"] != "valid":
            extras.append(f"outcome={r['outcome']}")
        print(head + (f"  [{' '.join(extras)}]" if extras else ""))
        for label in ("note", "rationale"):
            if r[label]:
                lead = f"    {label}: "
                print(textwrap.fill(r[label], 96, initial_indent=lead, subsequent_indent=" " * 15))
    print(f"\n{len(rows)} rows")


if __name__ == "__main__":
    main()
