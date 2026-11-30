"""Tests for live strategy loading and validation."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from foundry.artifacts.envelope import RunStamp
from foundry.core.enums import CandidateStatus, StrategyStatus
from foundry.core.ids import new_id
from foundry.domain._immutability import jsonable
from foundry.domain.strategy import FrozenStrategy, StrategyCandidate
from foundry.ops.cycle import CycleStop
from foundry.risk.policy import RiskPolicy
from foundry.strategy.freezer import StrategyFreezer
from foundry.strategy.live import LiveStrategyLoader


@pytest.fixture
def test_policy() -> RiskPolicy:
    """Minimal risk policy for testing."""
    from foundry.core.config import Settings

    policy = RiskPolicy.from_settings(Settings(), policy_id="test_policy")
    return policy


@pytest.fixture
def test_candidate(test_policy: RiskPolicy) -> StrategyCandidate:
    """Create a test strategy candidate."""
    return StrategyCandidate(
        candidate_id=new_id("cand"),
        experiment_id="test_experiment",
        strategy_spec={
            "signal_dsl": {"type": "test", "params": {}},
            "canonical_signal": "test_signal",
            "universe_spec": {"members": 500},
            "portfolio_spec": {"selection": {"long_quantile": 0.25, "short_quantile": 0.25}},
            "rebalance_spec": {"frequency": "monthly"},
            "execution_spec": {"timing": "open"},
            "cost_spec": {"transaction_cost_bps": 5.0},
            "risk_policy_id": "test_policy",
            "risk_policy_spec": test_policy.spec,
            "data_cutoff": "2026-11-18",
        },
        candidate_metrics={"source": "test"},
        status=CandidateStatus.CANDIDATE,
    )


@pytest.fixture
def frozen_strategy(test_candidate: StrategyCandidate) -> FrozenStrategy:
    """Freeze a test strategy using StrategyFreezer."""
    freezer = StrategyFreezer()
    frozen, _ = freezer.freeze(
        test_candidate,
        approved_by="test_approver",
        confirmed=True,
        strategy_id=new_id("strat"),
        approved_at=datetime.now(UTC),
    )
    return frozen


@pytest.fixture
def run_stamp(frozen_strategy: FrozenStrategy) -> RunStamp:
    """Create a RunStamp with the frozen strategy's hash."""
    return RunStamp.new(
        cycle_date=date(2026, 11, 19),
        strategy_id=frozen_strategy.strategy_id,
        strategy_hash=frozen_strategy.strategy_hash,
        data_cutoff=frozen_strategy.data_cutoff,
    )


@pytest.fixture
def temp_frozen_file(tmp_path: Path, frozen_strategy: FrozenStrategy) -> Path:
    """Write a frozen strategy to a temporary JSON file."""
    import json

    frozen_json = {
        "strategy_id": frozen_strategy.strategy_id,
        "status": frozen_strategy.status.value,
        "version": frozen_strategy.version,
        "source_candidate_id": frozen_strategy.source_candidate_id,
        "frozen_spec": {
            "signal_dsl": jsonable(frozen_strategy.signal_dsl),
            "canonical_signal": frozen_strategy.canonical_signal,
            "universe_spec": jsonable(frozen_strategy.universe_spec),
            "portfolio_spec": jsonable(frozen_strategy.portfolio_spec),
            "rebalance_spec": jsonable(frozen_strategy.rebalance_spec),
            "execution_spec": jsonable(frozen_strategy.execution_spec),
            "cost_spec": jsonable(frozen_strategy.cost_spec),
            "risk_policy_id": frozen_strategy.risk_policy_id,
            "risk_policy_spec": jsonable(frozen_strategy.risk_policy_spec),
            "data_cutoff": frozen_strategy.data_cutoff.isoformat(),
        },
        "approved_by": frozen_strategy.approved_by,
        "approved_at": frozen_strategy.approved_at.isoformat(),
        "frozen_at": frozen_strategy.frozen_at.isoformat(),
        "strategy_hash": frozen_strategy.strategy_hash,
        "config_hash": frozen_strategy.config_hash,
        "code_version": frozen_strategy.code_version,
    }
    file_path = tmp_path / "frozen_strategy.json"
    file_path.write_text(json.dumps(frozen_json), encoding="utf-8")
    return file_path


@pytest.fixture
def loader(tmp_path: Path) -> LiveStrategyLoader:
    """Create a LiveStrategyLoader with a temporary root."""
    return LiveStrategyLoader(tmp_path)


class TestValidFrozenStrategy:
    """Test loading and validating a valid frozen strategy."""

    def test_load_from_file(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Load a valid frozen strategy from an explicit file."""
        loaded = loader.load(run=run_stamp, frozen_file=temp_frozen_file)
        assert loaded.strategy_id == frozen_strategy.strategy_id
        assert loaded.strategy_hash == frozen_strategy.strategy_hash
        assert loaded.status in {
            StrategyStatus.FROZEN,
            StrategyStatus.ACTIVE,
            StrategyStatus.WATCH,
            StrategyStatus.PAPER_TRADING,
        }

    def test_hash_is_valid(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Verify hash_is_valid() passes for valid frozen strategy."""
        assert frozen_strategy.hash_is_valid()
        loaded = loader.load(run=run_stamp, frozen_file=temp_frozen_file)
        assert loaded.hash_is_valid()

    def test_hash_matches_run_stamp(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Verify loaded strategy hash matches run stamp."""
        loaded = loader.load(run=run_stamp, frozen_file=temp_frozen_file)
        assert loaded.strategy_hash == run_stamp.strategy_hash


class TestValidStatusValues:
    """Test acceptance of valid strategy statuses."""

    def test_accepts_frozen_status(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Accept strategy with FROZEN status."""
        assert frozen_strategy.status == StrategyStatus.FROZEN
        loaded = loader.load(run=run_stamp, frozen_file=temp_frozen_file)
        assert loaded.status == StrategyStatus.FROZEN


class TestTamperedStrategy:
    """Test rejection of tampered or invalid strategies."""

    def test_refuses_tampered_signal_dsl(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Refuse strategy with tampered signal_dsl."""
        import json

        frozen_json = json.loads(temp_frozen_file.read_text(encoding="utf-8"))
        # Tamper with the signal DSL
        frozen_json["frozen_spec"]["signal_dsl"]["tampered"] = True
        temp_frozen_file.write_text(json.dumps(frozen_json), encoding="utf-8")

        # Hash will be invalid
        with pytest.raises(CycleStop) as exc_info:
            loader.load(run=run_stamp, frozen_file=temp_frozen_file)
        assert exc_info.value.reason == "data_quality"
        assert "altered" in str(exc_info.value) or "hash" in str(exc_info.value)

    def test_refuses_wrong_expected_hash(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        temp_frozen_file: Path,
    ) -> None:
        """Refuse strategy when hash doesn't match run stamp."""
        # Create run stamp with different hash
        wrong_run_stamp = RunStamp.new(
            cycle_date=date(2026, 11, 19),
            strategy_id=frozen_strategy.strategy_id,
            strategy_hash="0" * 64,  # Wrong hash
            data_cutoff=frozen_strategy.data_cutoff,
        )

        with pytest.raises(CycleStop) as exc_info:
            loader.load(run=wrong_run_stamp, frozen_file=temp_frozen_file)
        assert exc_info.value.reason == "data_quality"
        assert "does not match run stamp" in str(exc_info.value)


class TestMissingOrInvalidFile:
    """Test handling of missing or invalid files."""

    def test_refuses_missing_file(
        self, loader: LiveStrategyLoader, frozen_strategy: FrozenStrategy
    ) -> None:
        """Refuse to load from a missing file."""
        run_stamp = RunStamp.new(
            cycle_date=date(2026, 11, 19),
            strategy_id=frozen_strategy.strategy_id,
            strategy_hash=frozen_strategy.strategy_hash,
            data_cutoff=frozen_strategy.data_cutoff,
        )

        with pytest.raises(CycleStop) as exc_info:
            loader.load(run=run_stamp, frozen_file="/nonexistent/strategy.json")
        assert exc_info.value.reason == "data_quality"
        assert "failed to load" in str(exc_info.value)

    def test_refuses_invalid_json(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        tmp_path: Path,
    ) -> None:
        """Refuse to load from invalid JSON file."""
        run_stamp = RunStamp.new(
            cycle_date=date(2026, 11, 19),
            strategy_id=frozen_strategy.strategy_id,
            strategy_hash=frozen_strategy.strategy_hash,
            data_cutoff=frozen_strategy.data_cutoff,
        )

        bad_file = tmp_path / "bad.json"
        bad_file.write_text("not valid json {", encoding="utf-8")

        with pytest.raises(CycleStop) as exc_info:
            loader.load(run=run_stamp, frozen_file=bad_file)
        assert exc_info.value.reason == "data_quality"
        assert "failed to load" in str(exc_info.value)

    def test_no_frozen_file_no_store(
        self, loader: LiveStrategyLoader, frozen_strategy: FrozenStrategy
    ) -> None:
        """Refuse when no frozen file provided and store is empty."""
        run_stamp = RunStamp.new(
            cycle_date=date(2026, 11, 19),
            strategy_id=frozen_strategy.strategy_id,
            strategy_hash=frozen_strategy.strategy_hash,
            data_cutoff=frozen_strategy.data_cutoff,
        )

        with pytest.raises(CycleStop) as exc_info:
            loader.load(run=run_stamp)  # No frozen_file argument
        assert exc_info.value.reason == "data_quality"
        assert "no frozen strategy available" in str(exc_info.value)


class TestStrategyValidationDetails:
    """Test specific validation details."""

    def test_validates_all_checks_before_return(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Ensure all validation checks pass before returning strategy."""
        # Load and validate
        loaded = loader.load(run=run_stamp, frozen_file=temp_frozen_file)

        # Verify all checks passed
        assert loaded.status in {
            StrategyStatus.FROZEN,
            StrategyStatus.ACTIVE,
            StrategyStatus.WATCH,
            StrategyStatus.PAPER_TRADING,
        }
        assert loaded.hash_is_valid()
        assert loaded.strategy_hash == run_stamp.strategy_hash

    def test_no_side_effects(
        self,
        loader: LiveStrategyLoader,
        frozen_strategy: FrozenStrategy,
        run_stamp: RunStamp,
        temp_frozen_file: Path,
    ) -> None:
        """Verify no side effects on successful load."""
        original_content = temp_frozen_file.read_text(encoding="utf-8")

        loader.load(run=run_stamp, frozen_file=temp_frozen_file)

        # File should be unchanged
        assert temp_frozen_file.read_text(encoding="utf-8") == original_content


@pytest.mark.parametrize("status", ["CANDIDATE", "APPROVED", "SUSPENDED", "RETIRED"])
def test_rejects_non_executable_persisted_status(
    loader: LiveStrategyLoader, run_stamp: RunStamp, temp_frozen_file: Path, status: str
) -> None:
    import json

    raw = json.loads(temp_frozen_file.read_text())
    raw["status"] = StrategyStatus[status].value
    temp_frozen_file.write_text(json.dumps(raw))
    with pytest.raises(CycleStop):
        loader.load(run=run_stamp, frozen_file=temp_frozen_file)


@pytest.mark.parametrize("payload", [[], {}, {"status": "FROZEN"}])
def test_malformed_structure_has_typed_stop(
    loader: LiveStrategyLoader, run_stamp: RunStamp, tmp_path: Path, payload: object
) -> None:
    import json

    path = tmp_path / "malformed.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(CycleStop) as stopped:
        loader.load(run=run_stamp, frozen_file=path)
    assert stopped.value.reason == "data_quality"


@pytest.mark.parametrize("field", ["status", "strategy_hash", "approved_by", "config_hash"])
def test_missing_required_field_is_refused(
    loader: LiveStrategyLoader, run_stamp: RunStamp, temp_frozen_file: Path, field: str
) -> None:
    import json

    raw = json.loads(temp_frozen_file.read_text())
    del raw[field]
    temp_frozen_file.write_text(json.dumps(raw))
    with pytest.raises(CycleStop):
        loader.load(run=run_stamp, frozen_file=temp_frozen_file)


def test_wrong_strategy_id_is_refused(
    loader: LiveStrategyLoader, run_stamp: RunStamp, temp_frozen_file: Path
) -> None:
    with pytest.raises(CycleStop, match="ID does not match"):
        loader.load(
            run=run_stamp.model_copy(update={"strategy_id": "other"}),
            frozen_file=temp_frozen_file,
        )


def test_invalid_persisted_hash_is_refused(
    loader: LiveStrategyLoader, run_stamp: RunStamp, temp_frozen_file: Path
) -> None:
    import json

    raw = json.loads(temp_frozen_file.read_text())
    raw["strategy_hash"] = "0" * 64
    temp_frozen_file.write_text(json.dumps(raw))
    with pytest.raises(CycleStop, match="hash"):
        loader.load(run=run_stamp, frozen_file=temp_frozen_file)
