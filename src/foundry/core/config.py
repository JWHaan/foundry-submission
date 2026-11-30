"""Fail-closed loader for ``configs/risk.yml``.

Foundry-specific (SignalFoundry's pydantic ``Settings`` is not ported). Every
key must be present, no unknown key is accepted, and every value must have the
declared type. A config that cannot be read exactly is an error, never a
silent default.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from foundry.core.errors import ConfigurationError

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_sessions(label: str, value: Any) -> tuple[str, ...]:
    """Normalize YAML dates or ISO strings to sorted, unique ``YYYY-MM-DD`` strings."""

    if not isinstance(value, list | tuple):
        raise ConfigurationError(f"{label} must be a list of ISO dates")
    sessions: set[str] = set()
    for item in value:
        if isinstance(item, datetime) or not isinstance(item, date | str):
            raise ConfigurationError(f"{label} entries must be ISO dates (YYYY-MM-DD)")
        text = item.isoformat() if isinstance(item, date) else item
        if not _ISO_DATE.fullmatch(text):
            raise ConfigurationError(f"{label} entry {text!r} is not an ISO date (YYYY-MM-DD)")
        try:
            sessions.add(date.fromisoformat(text).isoformat())
        except ValueError as exc:
            raise ConfigurationError(f"{label} entry {text!r} is not a real date") from exc
    return tuple(sorted(sessions))


def _coerce(owner: str, name: str, annotation: str, value: Any) -> Any:
    """Validate one config value against its declared type."""

    label = f"{owner}.{name}"
    if annotation == "tuple[str, ...]":
        return _iso_sessions(label, value)
    if annotation == "bool":
        if not isinstance(value, bool):
            raise ConfigurationError(f"{label} must be true or false")
        return value
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigurationError(f"{label} must be a number")
    if not math.isfinite(float(value)):
        raise ConfigurationError(f"{label} must be finite")
    if annotation == "int":
        if isinstance(value, float) and not value.is_integer():
            raise ConfigurationError(f"{label} must be a whole number")
        return int(value)
    if annotation == "float":
        return float(value)
    raise ConfigurationError(f"{label} has an unsupported declared type: {annotation}")


class _Section:
    """Mixin: type-check every field after construction."""

    def __post_init__(self) -> None:
        owner = type(self).__name__
        for item in fields(self):  # type: ignore[arg-type]
            checked = _coerce(owner, item.name, str(item.type), getattr(self, item.name))
            object.__setattr__(self, item.name, checked)


@dataclass(frozen=True, slots=True, kw_only=True)
class RiskSettings(_Section):
    max_position_weight: float = 0.05
    max_gross_exposure: float = 1.0
    max_net_exposure: float = 0.20
    max_single_order_notional: float = 10_000.0
    max_turnover_per_cycle: float = 0.50
    max_strategy_drawdown: float = 0.10
    max_execution_errors: int = 3
    data_staleness_minutes: int = 1440
    block_on_stale_data: bool = True
    block_on_reconciliation_error: bool = True
    max_positions: int = 100
    min_price: float = 1.0
    min_market_cap: float = 500_000_000.0
    max_orders_per_day: int = 150


@dataclass(frozen=True, slots=True, kw_only=True)
class MonitoringSettings(_Section):
    min_periods: int = 20
    watch_drawdown: float = 0.07
    suspend_drawdown: float = 0.10
    watch_sharpe_ratio_to_backtest: float = 0.50
    suspend_sharpe_ratio_to_backtest: float = 0.20
    sharpe_vs_backtest_suspends: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionSettings(_Section):
    min_order_notional: float = 500.0
    max_submissions_per_minute: int = 10
    #: ISO dates forced to reduce-only (for example a Black Friday session); empty by default.
    forced_reduce_only_sessions: tuple[str, ...] = ()
    #: ISO dates the owner forces to rebalance mid-cycle (for example when the scheduled
    #: rebalance never executed and the account sits undeployed); empty by default.
    forced_rebalance_sessions: tuple[str, ...] = ()


#: Keys a section may omit; every other declared key stays mandatory.
_OPTIONAL_KEYS: Mapping[str, frozenset[str]] = {
    "execution": frozenset({"forced_reduce_only_sessions", "forced_rebalance_sessions"}),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class Settings:
    risk: RiskSettings = field(default_factory=RiskSettings)
    monitoring: MonitoringSettings = field(default_factory=MonitoringSettings)
    execution: ExecutionSettings = field(default_factory=ExecutionSettings)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> Settings:
        if not isinstance(raw, Mapping):
            raise ConfigurationError("risk configuration must be a mapping")
        sections = {
            "risk": RiskSettings,
            "monitoring": MonitoringSettings,
            "execution": ExecutionSettings,
        }
        unknown = set(raw) - set(sections)
        if unknown:
            raise ConfigurationError(f"unknown config sections: {sorted(unknown)}")
        built: dict[str, Any] = {}
        for name, section_type in sections.items():
            data = raw.get(name)
            if not isinstance(data, Mapping):
                raise ConfigurationError(f"config section '{name}' is required")
            known = {item.name for item in fields(section_type)}
            extra = set(data) - known
            missing = known - set(data) - _OPTIONAL_KEYS.get(name, frozenset())
            if extra:
                raise ConfigurationError(f"unknown keys in '{name}': {sorted(extra)}")
            if missing:
                raise ConfigurationError(f"missing keys in '{name}': {sorted(missing)}")
            built[name] = section_type(**dict(data))
        return cls(**built)

    @classmethod
    def load(cls, path: str | Path) -> Settings:
        try:
            text = Path(path).read_text(encoding="utf-8")
            raw = yaml.safe_load(text)
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigurationError(f"cannot read risk configuration: {path}") from exc
        return cls.from_mapping(raw)
