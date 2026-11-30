from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from foundry.core.enums import StrategyStatus
from foundry.domain.errors import StrategyFreezeError
from foundry.domain.strategy import FrozenStrategy
from foundry.ops.cycle import CycleStop
from foundry.strategy.importer import load_signalfoundry_export

if TYPE_CHECKING:
    from foundry.artifacts.envelope import RunStamp


class StrategyInputError(CycleStop):
    def __init__(self, detail: str, *, reason: str = "data_quality") -> None:
        super().__init__(reason, detail)


class LiveStrategyLoader:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def load(self, *, run: RunStamp, frozen_file: Path | str | None = None) -> FrozenStrategy:
        if frozen_file is None:
            raise StrategyInputError("no frozen strategy available; explicit frozen_file required")
        path = self.root / frozen_file
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("frozen strategy must be a JSON object")
            status = StrategyStatus(raw["status"])
            if status in {
                StrategyStatus.SUSPENDED,
                StrategyStatus.RESEARCH_REQUIRED,
                StrategyStatus.RETIRED,
            }:
                raise StrategyInputError("strategy is not executable", reason="suspended")
            if status not in {
                StrategyStatus.FROZEN,
                StrategyStatus.PAPER_TRADING,
                StrategyStatus.ACTIVE,
                StrategyStatus.WATCH,
            }:
                raise StrategyInputError("strategy is not frozen")
            for name in ("approved_by", "strategy_id", "source_candidate_id", "strategy_hash"):
                if not isinstance(raw[name], str) or not raw[name].strip():
                    raise ValueError(f"{name} must be a nonempty string")
            for name in ("config_hash", "code_version"):
                if not isinstance(raw[name], str):
                    raise ValueError(f"{name} must be a string")
            strategy = load_signalfoundry_export(path).with_status(status)
        except StrategyInputError:
            raise
        except (OSError, ValueError, TypeError, KeyError, StrategyFreezeError) as exc:
            raise StrategyInputError(f"failed to load frozen strategy from {path}: {exc}") from exc

        if not strategy.hash_is_valid() or strategy.strategy_hash != raw["strategy_hash"]:
            raise StrategyInputError("frozen strategy hash mismatch")
        if strategy.strategy_hash != run.strategy_hash:
            raise StrategyInputError("strategy hash does not match run stamp")
        if strategy.strategy_id != run.strategy_id:
            raise StrategyInputError("strategy ID does not match run stamp")
        return strategy
