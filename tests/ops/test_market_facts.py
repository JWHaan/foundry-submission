from __future__ import annotations

import math
from dataclasses import asdict
from typing import Any

import pytest

from foundry.ops.market_facts import (
    DEFAULT_THRESHOLDS,
    FlagThresholds,
    NameFacts,
    book_facts,
    market_regime,
    name_facts,
)

AAPL_ROW: dict[str, Any] = {
    "code": "US.AAPL",
    "last_price": 351.69,
    "prev_close_price": 349.08,
    "pre_price": 347.4,
    "pre_change_rate": -0.481,
    "volume_ratio": 1.157,
    "close_price_5day": 351.91,
    "close_price_20day": 346.836475779,
    "highest52weeks_price": 360.83,
    "sec_status": "NORMAL",
    "suspension": False,
    "update_time": 1795533890155,
}


def _row(code: str = "US.TEST", **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "code": code,
        "last_price": 100.0,
        "prev_close_price": 100.0,
        "sec_status": "NORMAL",
        "suspension": False,
    }
    row.update(overrides)
    return row


def _facts(**overrides: Any) -> NameFacts:
    facts = name_facts(_row(**overrides))
    assert facts is not None
    return facts


def _assert_no_nan(obj: Any) -> None:
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_no_nan(value)
    elif isinstance(obj, list | tuple):
        for value in obj:
            _assert_no_nan(value)
    elif isinstance(obj, float):
        assert math.isfinite(obj)


# --- symbol normalisation -------------------------------------------------


def test_bare_symbol_strips_one_us_prefix() -> None:
    facts = name_facts({"code": "US.BF.B", "last_price": 10.0})
    assert facts is not None
    assert facts.symbol == "BF.B"


def test_bare_symbol_keeps_non_us_and_index_codes() -> None:
    hk = name_facts({"code": "HK.00700", "last_price": 10.0})
    vix = name_facts({"code": "US..VIX", "last_price": 10.0})
    assert hk is not None and hk.symbol == "HK.00700"
    assert vix is not None and vix.symbol == ".VIX"


def test_missing_or_non_string_code_returns_none() -> None:
    assert name_facts({}) is None
    assert name_facts({"code": 5, "last_price": 1.0}) is None
    assert name_facts({"code": "  ", "last_price": 1.0}) is None


# --- gap and price selection ----------------------------------------------


def test_gap_uses_last_price_once_the_regular_session_traded() -> None:
    # AAPL_ROW is a post-open snapshot (last != prev close) with a stale pre_price.
    facts = name_facts(AAPL_ROW)
    assert facts is not None
    # 351.69 / 349.08 - 1 = +0.75%
    assert facts.gap_pct == pytest.approx(0.75)
    assert facts.last == 351.69
    assert facts.premarket_pct == -0.48


def test_gap_measured_against_reference_price() -> None:
    facts = name_facts(AAPL_ROW, reference_price=340.0)
    assert facts is not None
    # last 351.69 vs reference 340.0 -> +3.44%
    assert facts.gap_pct == pytest.approx(3.44)


def test_non_positive_reference_price_falls_back_to_prev_close() -> None:
    facts = name_facts(AAPL_ROW, reference_price=0)
    default = name_facts(AAPL_ROW)
    assert facts is not None and default is not None
    assert facts.gap_pct == default.gap_pct


def test_pre_price_used_before_the_regular_session_trades() -> None:
    # Pre-open: last_price still equals the previous close, so pre_price is the news.
    facts = name_facts(_row(pre_price=102.0, last_price=100.0, prev_close_price=100.0))
    assert facts is not None
    assert facts.gap_pct == 2.0
    after_open = name_facts(_row(pre_price=102.0, last_price=110.0, prev_close_price=100.0))
    assert after_open is not None and after_open.gap_pct == 10.0


def test_last_price_used_when_pre_price_missing_or_zero() -> None:
    for pre in (None, 0, "n/a"):
        facts = name_facts(_row(pre_price=pre, last_price=105.0, prev_close_price=100.0))
        assert facts is not None
        assert facts.gap_pct == 5.0


# --- flag thresholds ------------------------------------------------------


def test_gap_flag_fires_at_threshold_not_below() -> None:
    assert "gap" in _facts(pre_price=103.0, prev_close_price=100.0).flags
    assert "gap" in _facts(pre_price=97.0, prev_close_price=100.0).flags
    assert "gap" not in _facts(pre_price=102.99, prev_close_price=100.0).flags


def test_move_5d_flag_at_threshold() -> None:
    assert "move_5d" in _facts(last_price=110.0, close_price_5day=100.0).flags
    assert "move_5d" not in _facts(last_price=109.99, close_price_5day=100.0).flags


def test_move_20d_flag_at_threshold() -> None:
    at = _facts(last_price=120.0, close_price_20day=100.0, prev_close_price=120.0)
    below = _facts(last_price=119.99, close_price_20day=100.0, prev_close_price=119.99)
    assert "move_20d" in at.flags
    assert "move_20d" not in below.flags


def test_volume_flag_at_threshold() -> None:
    assert "volume" in _facts(volume_ratio=2.5).flags
    assert "volume" not in _facts(volume_ratio=2.49).flags


def test_custom_thresholds_are_honoured() -> None:
    strict = FlagThresholds(gap_pct=1.0)
    facts = name_facts(_row(pre_price=101.5, prev_close_price=100.0), thresholds=strict)
    assert facts is not None and "gap" in facts.flags
    assert "gap" not in _facts(pre_price=101.5, prev_close_price=100.0).flags


def test_halted_flag_from_suspension_or_sec_status() -> None:
    assert "halted" in _facts(suspension=True).flags
    assert "halted" in _facts(sec_status="SUSPENDED").flags
    assert "halted" not in _facts(sec_status="NORMAL").flags


def test_no_quote_flag_when_last_and_pre_unavailable() -> None:
    facts = _facts(last_price=0, pre_price=None)
    assert facts.flags == ("no_quote",)
    assert facts.status == "NORMAL"


def test_flags_are_sorted_and_unique() -> None:
    facts = _facts(
        pre_price=110.0,
        last_price=110.0,
        prev_close_price=100.0,
        close_price_5day=100.0,
        volume_ratio=3.0,
        suspension=True,
    )
    assert facts.flags == tuple(sorted(set(facts.flags)))
    assert {"gap", "move_5d", "volume", "halted"} <= set(facts.flags)


# --- garbage input --------------------------------------------------------


def test_garbage_values_become_none_without_raising() -> None:
    row = {
        "code": "US.JUNK",
        "last_price": "abc",
        "prev_close_price": float("nan"),
        "pre_price": float("inf"),
        "pre_change_rate": None,
        "volume_ratio": True,
        "close_price_5day": -5,
        "close_price_20day": [1, 2],
        "highest52weeks_price": 0,
        "sec_status": None,
        "suspension": "yes",
    }
    facts = name_facts(row)
    assert facts is not None
    assert facts.last is None
    assert facts.prev_close is None
    assert facts.gap_pct is None
    assert facts.premarket_pct is None
    assert facts.ret_5d_pct is None
    assert facts.ret_20d_pct is None
    assert facts.volume_ratio is None
    assert facts.off_52w_high_pct is None
    assert facts.status == "UNKNOWN"
    assert facts.flags == ("no_quote",)
    _assert_no_nan(facts.to_dict())


def test_numeric_string_values_are_accepted() -> None:
    facts = name_facts(_row(last_price="105.0", prev_close_price="100"))
    assert facts is not None
    assert facts.last == 105.0
    assert facts.gap_pct == 5.0


def test_extreme_values_never_produce_non_finite_output() -> None:
    facts = name_facts(_row(last_price=1e308, close_price_5day=1e-308))
    assert facts is not None
    assert facts.ret_5d_pct is None
    _assert_no_nan(facts.to_dict())


def test_to_dict_omits_none_and_lists_flags() -> None:
    facts = name_facts({"code": "US.MIN", "last_price": 50.0})
    assert facts is not None
    out = facts.to_dict()
    assert out["symbol"] == "MIN"
    assert out["last"] == 50.0
    assert "gap_pct" not in out
    assert "volume_ratio" not in out
    assert "prev_close" not in out
    assert out["flags"] == []
    assert isinstance(out["flags"], list)


# --- book_facts -----------------------------------------------------------


def test_book_facts_filters_scope_and_lists_missing() -> None:
    rows = [
        {"code": "US.AAPL", "last_price": 100.0, "prev_close_price": 100.0, "volume_ratio": 3.0},
        {"code": "US.MSFT", "last_price": 100.0, "prev_close_price": 100.0},
        {"code": "US.BF.B", "last_price": 50.0, "prev_close_price": 50.0},
    ]
    book = book_facts(rows, ["AAPL", "BF.B", "NVDA"])
    assert set(book["names"]) == {"AAPL", "BF.B"}
    assert book["missing"] == ["NVDA"]
    assert book["flagged"] == ["AAPL"]
    assert book["thresholds"] == asdict(DEFAULT_THRESHOLDS)


def test_book_facts_applies_reference_prices_by_bare_symbol() -> None:
    rows = [{"code": "US.AAPL", "last_price": 103.0, "prev_close_price": 100.0}]
    book = book_facts(rows, ["AAPL"], reference_prices={"AAPL": 103.0})
    assert book["names"]["AAPL"]["gap_pct"] == 0.0
    assert "gap" not in book["names"]["AAPL"]["flags"]


def test_book_facts_empty_scope_and_rows() -> None:
    book = book_facts([], ["AAPL"])
    assert book["names"] == {}
    assert book["flagged"] == []
    assert book["missing"] == ["AAPL"]


# --- market_regime --------------------------------------------------------


def _index(code: str, **fields: Any) -> dict[str, Any]:
    return {"code": code, **fields}


def test_vix_key_is_normalised() -> None:
    regime = market_regime([_index("US..VIX", last_price=18.0, prev_close_price=17.0)])
    assert set(regime["indices"]) == {"VIX"}
    assert regime["indices"]["VIX"]["last"] == 18.0
    assert regime["indices"]["VIX"]["change_pct"] == pytest.approx(5.88)


def test_index_entries_omit_unavailable_values() -> None:
    regime = market_regime([_index("US.SPY", last_price=500.0)])
    assert regime["indices"] == {"SPY": {"last": 500.0}}


def test_breadth_absent_without_book() -> None:
    assert "breadth" not in market_regime([])
    assert market_regime([])["stress"] is False


def test_stress_on_vix_at_level() -> None:
    assert market_regime([_index("US..VIX", last_price=25.0)])["stress"] is True
    assert market_regime([_index("US..VIX", last_price=24.99)])["stress"] is False


def test_stress_on_spy_drop_at_threshold() -> None:
    down = _index("US.SPY", last_price=98.5, prev_close_price=100.0)
    near = _index("US.SPY", last_price=98.51, prev_close_price=100.0)
    assert market_regime([down])["stress"] is True
    assert market_regime([near])["stress"] is False


def test_stress_on_spy_premarket_when_change_missing() -> None:
    assert market_regime([_index("US.SPY", pre_change_rate=-1.6)])["stress"] is True
    assert market_regime([_index("US.SPY", pre_change_rate=-1.4)])["stress"] is False


def _breadth_book(down: int, total: int) -> dict[str, Any]:
    rows = [
        {"code": f"US.N{i}", "last_price": 98.0 if i < down else 100.0, "prev_close_price": 100.0}
        for i in range(total)
    ]
    return book_facts(rows, [f"N{i}" for i in range(total)])


def test_stress_on_breadth_at_quarter_of_names() -> None:
    regime = market_regime([], _breadth_book(down=1, total=4))
    assert regime["breadth"] == {"names": 4, "down_2pct": 1, "up_2pct": 0, "flagged": 0}
    assert regime["stress"] is True
    assert market_regime([], _breadth_book(down=1, total=5))["stress"] is False


def test_breadth_counts_up_moves_and_flags() -> None:
    rows = [
        {"code": "US.UP", "last_price": 103.0, "prev_close_price": 100.0},
        {"code": "US.FLAT", "last_price": 100.5, "prev_close_price": 100.0},
    ]
    regime = market_regime([], book_facts(rows, ["UP", "FLAT"]))
    assert regime["breadth"]["up_2pct"] == 1
    assert regime["breadth"]["down_2pct"] == 0
    assert regime["breadth"]["flagged"] == 1
    assert regime["stress"] is False
