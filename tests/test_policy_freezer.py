"""Config loader, hash-covered risk policy, and the freeze boundary."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from foundry.core.config import Settings
from foundry.core.enums import CandidateStatus, StrategyStatus
from foundry.core.errors import ConfigurationError
from foundry.domain.errors import InvalidStateTransition, StrategyFreezeError
from foundry.domain.strategy import StrategyCandidate, StrategyStateMachine
from foundry.risk.policy import RiskPolicy
from foundry.strategy.freezer import StrategyFreezer

REPO_ROOT = Path(__file__).resolve().parents[1]
WHEN = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def raw_config() -> dict[str, Any]:
    import yaml

    return yaml.safe_load((REPO_ROOT / "configs" / "risk.yml").read_text(encoding="utf-8"))


# --- config -----------------------------------------------------------------


def test_shipped_config_matches_build_plan_section_5() -> None:
    settings = Settings.load(REPO_ROOT / "configs" / "risk.yml")
    # The file and the code defaults agree, apart from dated owner rebalance overrides.
    shipped = replace(
        settings, execution=replace(settings.execution, forced_rebalance_sessions=())
    )
    assert shipped == Settings()
    assert settings.risk.max_position_weight == 0.05
    assert settings.risk.max_gross_exposure == 1.0
    assert settings.risk.max_net_exposure == 0.20
    assert settings.risk.max_single_order_notional == 10_000.0
    assert settings.risk.max_turnover_per_cycle == 0.50
    assert settings.risk.max_strategy_drawdown == 0.10
    assert settings.risk.max_execution_errors == 3
    assert settings.risk.max_orders_per_day == 150
    assert settings.monitoring.sharpe_vs_backtest_suspends is False
    assert settings.execution.min_order_notional == 500.0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw["risk"].pop("max_net_exposure"),
        lambda raw: raw["risk"].update(max_leverage=3.0),
        lambda raw: raw.pop("monitoring"),
        lambda raw: raw.update(extra_section={}),
        lambda raw: raw["risk"].update(block_on_stale_data="yes"),
        lambda raw: raw["risk"].update(max_positions=99.5),
        lambda raw: raw["risk"].update(max_gross_exposure="1.0"),
        lambda raw: raw["risk"].update(max_gross_exposure=float("nan")),
    ],
)
def test_config_loader_fails_closed(mutate: Any) -> None:
    raw = raw_config()
    mutate(raw)
    with pytest.raises(ConfigurationError):
        Settings.from_mapping(raw)


def test_unreadable_config_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        Settings.load(tmp_path / "missing.yml")


# --- policy -----------------------------------------------------------------


def test_policy_round_trips_through_json() -> None:
    policy = RiskPolicy.from_settings(Settings())
    restored = RiskPolicy.from_spec(json.loads(json.dumps(policy.spec)))
    assert restored == policy
    assert restored.quote_max_age_minutes == 5.0
    assert restored.limits.max_orders_per_day == 150
    assert restored.monitoring["sharpe_vs_backtest_suspends"] is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda spec: spec["limits"].update(max_position_weight=0.10),
        lambda spec: spec["limits"].update(max_orders_per_day=200),
        lambda spec: spec["monitoring"].update(suspend_drawdown=0.50),
        lambda spec: spec["monitoring"].update(sharpe_vs_backtest_suspends=True),
        lambda spec: spec.update(quote_max_age_minutes=60.0),
        lambda spec: spec["limits"].pop("min_market_cap"),
        lambda spec: spec.update(version=2),
    ],
)
def test_tampered_policy_is_rejected(mutate: Any) -> None:
    spec = copy.deepcopy(RiskPolicy.from_settings(Settings()).spec)
    mutate(spec)
    with pytest.raises(ValueError):
        RiskPolicy.from_spec(spec)


def test_policy_id_must_match_the_strategy() -> None:
    spec = RiskPolicy.from_settings(Settings()).spec
    with pytest.raises(ValueError):
        RiskPolicy.from_spec(spec, policy_id="another-policy")


# --- freezer ----------------------------------------------------------------


def strategy_spec() -> dict[str, Any]:
    policy = RiskPolicy.from_settings(Settings())
    return {
        "signal_dsl": {"op": "rank", "args": [{"field": "close"}]},
        "canonical_signal": '{"args":[{"field":"close"}],"op":"rank"}',
        "universe_spec": {"symbols": ["AAPL", "MSFT"]},
        "portfolio_spec": {
            "selection": {"long_quantile": 0.25, "short_quantile": 0.25},
            "weighting": "equal",
            "max_position_weight": 0.05,
            "gross_exposure": 1.0,
        },
        "rebalance_spec": {"frequency": "weekly"},
        "execution_spec": {"session": "regular", "min_order_notional": 500.0},
        "cost_spec": {"per_order_fee": 0.99, "borrow_bps_annual": 600.0},
        "risk_policy_id": policy.policy_id,
        "risk_policy_spec": policy.spec,
        "data_cutoff": "2026-11-17",
    }


def candidate(spec: dict[str, Any] | None = None, **overrides: Any) -> StrategyCandidate:
    return StrategyCandidate(
        candidate_id="candidate_1",
        experiment_id="experiment_1",
        strategy_spec=spec if spec is not None else strategy_spec(),
        candidate_metrics={"validation_sharpe": 0.9},
        **overrides,
    )


def test_freeze_produces_a_hash_covered_strategy() -> None:
    frozen, approval = StrategyFreezer().freeze(
        candidate(), approved_by="han", confirmed=True, approved_at=WHEN, strategy_id="strategy_1"
    )
    assert frozen.status is StrategyStatus.FROZEN
    assert frozen.data_cutoff == date(2026, 11, 17)
    assert frozen.hash_is_valid()
    assert approval.strategy_hash == frozen.strategy_hash
    assert approval.actor == "han" and approval.confirmed
    assert RiskPolicy.from_strategy(frozen).limits.max_position_weight == 0.05


def test_freeze_is_deterministic_and_parameter_sensitive() -> None:
    freezer = StrategyFreezer()
    kwargs = {"approved_by": "han", "confirmed": True, "approved_at": WHEN, "strategy_id": "s"}
    first, _ = freezer.freeze(candidate(), **kwargs)
    second, _ = freezer.freeze(candidate(), **kwargs)
    assert first.strategy_hash == second.strategy_hash
    changed = strategy_spec()
    changed["portfolio_spec"]["selection"]["long_quantile"] = 0.20
    third, _ = freezer.freeze(candidate(changed), **kwargs)
    assert third.strategy_hash != first.strategy_hash


def test_frozen_fields_cannot_be_mutated() -> None:
    frozen, _ = StrategyFreezer().freeze(candidate(), approved_by="han", confirmed=True)
    with pytest.raises(TypeError):
        frozen.portfolio_spec["gross_exposure"] = 2.0  # type: ignore[index]
    with pytest.raises(AttributeError):
        frozen.canonical_signal = "other"  # type: ignore[misc]


def test_freeze_requires_confirmation_and_an_actor() -> None:
    freezer = StrategyFreezer()
    with pytest.raises(StrategyFreezeError):
        freezer.freeze(candidate(), approved_by="han", confirmed=False)
    with pytest.raises(StrategyFreezeError):
        freezer.freeze(candidate(), approved_by="  ", confirmed=True)


def test_only_an_undecided_candidate_can_be_frozen() -> None:
    rejected = candidate(status=CandidateStatus.REJECTED)
    with pytest.raises(StrategyFreezeError):
        StrategyFreezer().freeze(rejected, approved_by="han", confirmed=True)


@pytest.mark.parametrize(
    "missing",
    [
        "signal_dsl",
        "canonical_signal",
        "universe_spec",
        "portfolio_spec",
        "rebalance_spec",
        "execution_spec",
        "cost_spec",
        "risk_policy_id",
        "risk_policy_spec",
        "data_cutoff",
    ],
)
def test_each_of_the_ten_frozen_fields_is_required(missing: str) -> None:
    spec = strategy_spec()
    del spec[missing]
    with pytest.raises(StrategyFreezeError):
        StrategyFreezer().freeze(candidate(spec), approved_by="han", confirmed=True)


def test_freeze_rejects_a_loosened_risk_policy() -> None:
    spec = strategy_spec()
    spec["risk_policy_spec"] = copy.deepcopy(spec["risk_policy_spec"])
    spec["risk_policy_spec"]["limits"]["max_gross_exposure"] = 2.0
    with pytest.raises(StrategyFreezeError):
        StrategyFreezer().freeze(candidate(spec), approved_by="han", confirmed=True)


def test_suspended_is_sticky_without_a_human() -> None:
    frozen, _ = StrategyFreezer().freeze(candidate(), approved_by="han", confirmed=True)
    paper, _ = StrategyStateMachine.transition(
        frozen, StrategyStatus.PAPER_TRADING, actor="han", reason="start"
    )
    active, _ = StrategyStateMachine.transition(
        paper, StrategyStatus.ACTIVE, actor="han", reason="first book"
    )
    suspended, record = StrategyStateMachine.transition(
        active, StrategyStatus.SUSPENDED, actor="monitor", reason="drawdown 10%"
    )
    assert suspended.strategy_hash == frozen.strategy_hash
    assert record.from_status is StrategyStatus.ACTIVE
    with pytest.raises(InvalidStateTransition):
        StrategyStateMachine.transition(
            suspended, StrategyStatus.ACTIVE, actor="pm-agent", reason="looks fine"
        )
    resumed, _ = StrategyStateMachine.transition(
        suspended, StrategyStatus.ACTIVE, actor="han", reason="reviewed", human_approved=True
    )
    assert resumed.status is StrategyStatus.ACTIVE
