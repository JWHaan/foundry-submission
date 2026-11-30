"""Frozen risk-policy identifiers, limits, and monitoring thresholds.

Ported from SignalFoundry ``risk/policy.py``. The hash now also covers the
competition limits and the ``sharpe_vs_backtest_suspends`` monitoring flag,
so none of them can change under an approved strategy.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

from foundry.core.config import Settings
from foundry.core.ids import content_hash
from foundry.domain.risk import RiskLimits

_LIMIT_FIELDS: tuple[str, ...] = tuple(item.name for item in fields(RiskLimits))


def _limits_payload(limits: RiskLimits) -> dict[str, Any]:
    return {name: getattr(limits, name) for name in _LIMIT_FIELDS}


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskPolicy:
    """The effective policy snapshot attached to one executable strategy version."""

    policy_id: str
    limits: RiskLimits
    monitoring: Mapping[str, Any]
    quote_max_age_minutes: float
    config_hash: str

    def __post_init__(self) -> None:
        if not self.policy_id.strip():
            raise ValueError("risk policy ID is required")
        if self.quote_max_age_minutes <= 0:
            raise ValueError("quote maximum age must be positive")

    @classmethod
    def from_settings(cls, settings: Settings, *, policy_id: str = "foundry-v1") -> RiskPolicy:
        """Build the exact effective policy used by a new frozen strategy."""

        limits = RiskLimits(
            max_position_weight=settings.risk.max_position_weight,
            max_gross_exposure=settings.risk.max_gross_exposure,
            max_net_exposure=settings.risk.max_net_exposure,
            max_single_order_notional=settings.risk.max_single_order_notional,
            max_turnover_per_cycle=settings.risk.max_turnover_per_cycle,
            block_on_stale_data=settings.risk.block_on_stale_data,
            block_on_reconciliation_error=settings.risk.block_on_reconciliation_error,
            max_positions=settings.risk.max_positions,
            min_price=settings.risk.min_price,
            min_market_cap=settings.risk.min_market_cap,
            max_orders_per_day=settings.risk.max_orders_per_day,
        )
        monitoring = {
            "min_periods": settings.monitoring.min_periods,
            "watch_drawdown": min(
                settings.monitoring.watch_drawdown,
                settings.risk.max_strategy_drawdown,
            ),
            "suspend_drawdown": min(
                settings.monitoring.suspend_drawdown,
                settings.risk.max_strategy_drawdown,
            ),
            "watch_sharpe_ratio_to_backtest": settings.monitoring.watch_sharpe_ratio_to_backtest,
            "suspend_sharpe_ratio_to_backtest": (
                settings.monitoring.suspend_sharpe_ratio_to_backtest
            ),
            "sharpe_vs_backtest_suspends": settings.monitoring.sharpe_vs_backtest_suspends,
            "max_execution_errors": settings.risk.max_execution_errors,
        }
        age = float(min(5, settings.risk.data_staleness_minutes))
        canonical = {
            "version": 1,
            "policy_id": policy_id,
            "limits": _limits_payload(limits),
            "monitoring": monitoring,
            "quote_max_age_minutes": age,
        }
        return cls(
            policy_id=policy_id,
            limits=limits,
            monitoring=monitoring,
            quote_max_age_minutes=age,
            config_hash=content_hash(canonical),
        )

    @property
    def spec(self) -> dict[str, Any]:
        """Canonical hash-covered representation persisted in a frozen strategy."""

        return {
            "version": 1,
            "policy_id": self.policy_id,
            "limits": _limits_payload(self.limits),
            "monitoring": dict(self.monitoring),
            "quote_max_age_minutes": self.quote_max_age_minutes,
            "config_hash": self.config_hash,
        }

    @classmethod
    def from_spec(cls, spec: Mapping[str, Any], *, policy_id: str | None = None) -> RiskPolicy:
        """Validate and reconstruct a persisted policy; reject tampering or legacy data."""

        if not isinstance(spec, Mapping) or spec.get("version") != 1:
            raise ValueError("frozen risk policy must be version 1")
        required = {"policy_id", "limits", "monitoring", "quote_max_age_minutes", "config_hash"}
        if not required.issubset(spec):
            raise ValueError("frozen risk policy is incomplete")
        actual_id = str(spec["policy_id"])
        if policy_id is not None and actual_id != policy_id:
            raise ValueError("frozen risk policy ID does not match strategy")
        limits_raw = spec["limits"]
        monitoring_raw = spec["monitoring"]
        if not isinstance(limits_raw, Mapping) or not isinstance(monitoring_raw, Mapping):
            raise ValueError("frozen risk policy sections must be mappings")
        if set(limits_raw) != set(_LIMIT_FIELDS):
            raise ValueError("frozen risk policy limits do not match the current limit set")
        try:
            age = float(spec["quote_max_age_minutes"])
        except (TypeError, ValueError) as exc:
            raise ValueError("frozen risk policy quote age is invalid") from exc
        canonical = {
            "version": 1,
            "policy_id": actual_id,
            "limits": dict(limits_raw),
            "monitoring": dict(monitoring_raw),
            "quote_max_age_minutes": age,
        }
        expected_hash = content_hash(canonical)
        if str(spec["config_hash"]) != expected_hash:
            raise ValueError("frozen risk policy hash is invalid")
        try:
            limits = RiskLimits(**dict(limits_raw))
        except (TypeError, ValueError) as exc:
            raise ValueError("frozen risk policy limits are invalid") from exc
        return cls(
            policy_id=actual_id,
            limits=limits,
            monitoring=dict(monitoring_raw),
            quote_max_age_minutes=age,
            config_hash=expected_hash,
        )

    @classmethod
    def from_strategy(cls, strategy: Any) -> RiskPolicy:
        return cls.from_spec(strategy.risk_policy_spec, policy_id=strategy.risk_policy_id)
