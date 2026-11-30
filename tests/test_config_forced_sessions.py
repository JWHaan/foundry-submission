"""Forced reduce-only calendar in ``execution``: optional, normalized, strictly validated."""

from __future__ import annotations

import copy
from datetime import date, datetime
from pathlib import Path

import pytest
import yaml

from foundry.core.config import Settings
from foundry.core.errors import ConfigurationError

RISK_YML = Path(__file__).resolve().parents[1] / "configs" / "risk.yml"


def _raw() -> dict:
    return copy.deepcopy(yaml.safe_load(RISK_YML.read_text(encoding="utf-8")))


def _with_sessions(value) -> dict:
    raw = _raw()
    raw["execution"]["forced_reduce_only_sessions"] = value
    return raw


def test_committed_config_has_an_empty_calendar() -> None:
    assert Settings.load(RISK_YML).execution.forced_reduce_only_sessions == ()


def test_omitting_the_new_key_is_allowed() -> None:
    assert "forced_reduce_only_sessions" not in _raw()["execution"]
    assert Settings.from_mapping(_raw()).execution.forced_reduce_only_sessions == ()


def test_yaml_dates_and_iso_strings_normalize_to_sorted_unique_strings() -> None:
    settings = Settings.from_mapping(
        _with_sessions([date(2026, 11, 27), "2026-11-20", "2026-11-27", "2026-01-02"])
    )
    assert settings.execution.forced_reduce_only_sessions == (
        "2026-01-02",
        "2026-11-20",
        "2026-11-27",
    )


def test_python_tuple_input_is_accepted_and_normalized() -> None:
    settings = Settings.from_mapping(_with_sessions(("2026-12-24", "2026-11-27")))
    assert settings.execution.forced_reduce_only_sessions == ("2026-11-27", "2026-12-24")


@pytest.mark.parametrize(
    "bad",
    [
        "2026-11-27",  # a bare string is not a list of dates
        ["11/27/2026"],
        ["2026-13-01"],
        ["2026-02-30"],
        ["20261127"],
        ["2026-11-27T13:00:00"],
        [datetime(2026, 11, 27, 13, 0)],
        [20261127],
        [None],
        7,
    ],
)
def test_malformed_session_dates_fail_closed(bad) -> None:
    with pytest.raises(ConfigurationError):
        Settings.from_mapping(_with_sessions(bad))


def test_other_execution_keys_remain_mandatory() -> None:
    for key in ("min_order_notional", "max_submissions_per_minute"):
        raw = _raw()
        del raw["execution"][key]
        with pytest.raises(ConfigurationError):
            Settings.from_mapping(raw)


def test_unknown_execution_key_is_still_rejected() -> None:
    raw = _raw()
    raw["execution"]["forced_sessions"] = []
    with pytest.raises(ConfigurationError):
        Settings.from_mapping(raw)


def test_forced_rebalance_sessions_parse_and_validate() -> None:
    raw = _raw()
    raw["execution"]["forced_rebalance_sessions"] = [date(2026, 11, 24), "2026-11-24"]
    assert Settings.from_mapping(raw).execution.forced_rebalance_sessions == ("2026-11-24",)
    raw["execution"]["forced_rebalance_sessions"] = ["11/24/2026"]
    with pytest.raises(ConfigurationError):
        Settings.from_mapping(raw)
    raw["execution"].pop("forced_rebalance_sessions")
    assert Settings.from_mapping(raw).execution.forced_rebalance_sessions == ()
