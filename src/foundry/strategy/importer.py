"""Rebuild a frozen strategy export and refuse it unless its recomputed hash matches.

The competition parameters and adaptation step are withheld from the public repository.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

from foundry.domain.errors import StrategyFreezeError
from foundry.domain.strategy import FrozenStrategy


def _aware(value: str, name: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StrategyFreezeError(f"{name} must be timezone-aware")
    return parsed


def load_signalfoundry_export(path: str | Path) -> FrozenStrategy:
    """Rebuild the exported version and verify its hash."""

    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    spec = raw["frozen_spec"]
    strategy = FrozenStrategy(
        strategy_id=str(raw["strategy_id"]),
        version=int(raw["version"]),
        source_candidate_id=str(raw["source_candidate_id"]),
        signal_dsl=spec["signal_dsl"],
        canonical_signal=str(spec["canonical_signal"]),
        universe_spec=spec["universe_spec"],
        portfolio_spec=spec["portfolio_spec"],
        rebalance_spec=spec["rebalance_spec"],
        execution_spec=spec["execution_spec"],
        cost_spec=spec["cost_spec"],
        risk_policy_id=str(spec["risk_policy_id"]),
        risk_policy_spec=spec["risk_policy_spec"],
        data_cutoff=date.fromisoformat(spec["data_cutoff"]),
        approved_by=str(raw["approved_by"]),
        approved_at=_aware(raw["approved_at"], "approved_at"),
        frozen_at=_aware(raw["frozen_at"], "frozen_at"),
        config_hash=str(raw.get("config_hash") or ""),
        code_version=str(raw.get("code_version") or ""),
    )
    expected = str(raw["strategy_hash"])
    if strategy.strategy_hash != expected:
        raise StrategyFreezeError(
            f"exported strategy hash {expected} does not match recomputed "
            f"{strategy.strategy_hash}; the export was altered or is incomplete"
        )
    return strategy
