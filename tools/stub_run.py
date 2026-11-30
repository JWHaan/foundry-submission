"""Run the stub-agent harness for every scenario and verify the store.

    uv run python tools/stub_run.py --root /tmp/foundry-stub

Each scenario is its own run_id. After the runs, ``verify_all`` re-hashes
every stored artifact against the index, which is the same startup check the
live pipeline uses.
"""

from __future__ import annotations

import argparse

from foundry.artifacts.schema_export import write_schemas
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.stub import SCENARIOS, run_stub_cycle


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/tmp/foundry-stub")
    args = ap.parse_args()

    store = ArtifactStore(args.root)
    write_schemas(f"{args.root}/schemas")

    for scenario in SCENARIOS:
        result = run_stub_cycle(store, scenario)
        print(f"\n[{scenario}] run {result.run.run_id}")
        for row in store.rows(result.run.run_id):
            seat = f" {row['outcome']} ({row['attempts']} attempt)" if row["outcome"] else ""
            print(f"  {row['stage']} {row['artifact_type']:18s} {row['artifact_id']}{seat}")
        if result.approved is not None:
            sent = ", ".join(
                f"{o.order.symbol} {o.order.quantity:g}" for o in result.approved.orders
            )
            held = ", ".join(f"{b.symbol} ({b.reason.value})" for b in result.approved.blocked)
            print(f"  orders: {sent or 'none'}; blocked: {held or 'none'}")
        print(f"  kill switch active: {result.kill_switch_active}")

    print(f"\nverified {store.verify_all()} artifacts in {args.root}")


if __name__ == "__main__":
    main()
