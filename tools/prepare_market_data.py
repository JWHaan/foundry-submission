from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime
from pathlib import Path

from foundry.broker.mcp import McpSession
from foundry.core.config import Settings
from foundry.data.bars import ET, BarCache, YahooBarSource
from foundry.data.eligibility import MoomooMarketCapSource
from foundry.ops.cycle import CycleStop
from foundry.ops.schedule import SessionKind, session_day
from foundry.signals.book import MarketDataInputs, MarketDataJob, PreparedDataStore


def main(argv: list[str] | None = None) -> None:
    repository = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Prepare daily data separately from offline S1")
    parser.add_argument("--root", required=True, type=Path, help="Runtime output root")
    parser.add_argument("--session", type=date.fromisoformat, default=datetime.now(ET).date())
    parser.add_argument(
        "--membership",
        type=Path,
        default=repository / "data/universe/sp500_membership_available_5y.csv",
    )
    parser.add_argument(
        "--overrides", type=Path, default=repository / "configs/membership_overrides.csv"
    )
    parser.add_argument("--risk-config", type=Path, default=repository / "configs/risk.yml")
    args = parser.parse_args(argv)
    day = session_day(args.session)
    if day is not None and day.kind is SessionKind.CLOSED:
        # A market holiday has no bars to prepare: skip before the token file is
        # read or any feed is polled, and write no ``prepared`` row at all.
        print(
            json.dumps(
                {"session": args.session.isoformat(), "skipped": "market_holiday_skip"},
                sort_keys=True,
            )
        )
        return
    token = Path(
        os.environ.get("FOUNDRY_MOOMOO_TOKEN") or repository / "data/secrets/moomoo_read.json"
    )
    try:
        job = MarketDataJob(
            source=YahooBarSource(),
            cache=BarCache(db_path=args.root / "bars.sqlite"),
            market_cap_source=MoomooMarketCapSource(McpSession(token.resolve())),
            prepared=PreparedDataStore(args.root),
            inputs=MarketDataInputs(
                membership_file=args.membership,
                overrides_file=args.overrides,
                settings=Settings.load(args.risk_config),
            ),
        )
        result = job.prepare(args.session)
    except (CycleStop, OSError, ValueError) as exc:
        print(
            json.dumps(
                {"session": args.session.isoformat(), "error": str(exc), "data_quality_ok": False},
                sort_keys=True,
            )
        )
        raise SystemExit(1) from exc
    print(json.dumps(result.summary(), sort_keys=True))
    if not result.data_quality_ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
