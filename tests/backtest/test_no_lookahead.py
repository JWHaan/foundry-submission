from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from legacy import legacy_template

from foundry.backtest import DailyCrossSectionalBacktester
from foundry.data.point_in_time import MembershipInterval, PointInTimeUniverse

FIXTURES = Path(__file__).parent / "fixtures"


def _engine() -> DailyCrossSectionalBacktester:
    return DailyCrossSectionalBacktester(
        legacy_template(
            long_quantile=0.25,
            short_quantile=0.25,
            max_position_weight=0.50,
        )
    )


def test_day_t_close_cannot_change_day_t_execution_weights() -> None:
    market = pd.read_csv(FIXTURES / "backtest_market.csv", parse_dates=["date"])
    baseline = _engine().run(market, {"field": "close"})
    perturbed = market.copy()
    perturbed["close"] = perturbed["close"].astype(float)
    second_session = pd.Timestamp("2024-01-03")
    mask = perturbed["date"] == second_session
    perturbed.loc[mask, "close"] = [50.0, 80.0, 120.0, 150.0]
    changed = _engine().run(perturbed, {"field": "close"})

    pd.testing.assert_series_equal(
        baseline.execution_weights.loc[second_session],
        changed.execution_weights.loc[second_session],
    )
    assert not baseline.target_weights.loc[second_session].equals(
        changed.target_weights.loc[second_session]
    )


def test_first_session_has_no_same_close_position_or_profit() -> None:
    market = pd.read_csv(FIXTURES / "backtest_market.csv", parse_dates=["date"])
    result = _engine().run(market, {"field": "close"})

    assert (result.execution_weights.iloc[0] == 0).all()
    assert result.daily.iloc[0]["gross_return"] == 0.0
    assert result.daily.iloc[0]["transaction_cost"] == 0.0


def test_point_in_time_exit_settles_at_last_close() -> None:
    sessions = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
    market = pd.DataFrame(
        [
            {"date": sessions[0], "symbol": "US.A", "open": 20.0, "close": 20.0},
            {"date": sessions[0], "symbol": "US.B", "open": 10.0, "close": 10.0},
            {"date": sessions[1], "symbol": "US.A", "open": 20.0, "close": 20.0},
            {"date": sessions[1], "symbol": "US.B", "open": 10.0, "close": 10.0},
            {"date": sessions[2], "symbol": "US.B", "open": 10.0, "close": 10.0},
            {"date": sessions[2], "symbol": "US.C", "open": 30.0, "close": 30.0},
        ]
    )
    membership = PointInTimeUniverse(
        [
            MembershipInterval("security-a", "US.A", sessions[0].date(), sessions[1].date()),
            MembershipInterval("security-b", "US.B", sessions[0].date()),
            MembershipInterval("security-c", "US.C", sessions[2].date()),
        ]
    )
    engine = DailyCrossSectionalBacktester(
        legacy_template(
            long_quantile=0.5,
            short_quantile=0.5,
            max_position_weight=0.5,
        ),
        point_in_time_universe=membership,
    )

    result = engine.run(market, {"field": "close"})
    # US.A's membership ends at sessions[1]; its position is realized at the
    # last available close and must not be carried into sessions[2].
    assert result.execution_weights.loc[sessions[2], "US.A"] == 0.0
    assert not result.daily["gross_return"].isna().any()


def test_data_hole_while_member_still_fails_closed() -> None:
    sessions = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
    market = pd.DataFrame(
        [
            {"date": sessions[0], "symbol": "US.A", "open": 20.0, "close": 20.0},
            {"date": sessions[0], "symbol": "US.B", "open": 10.0, "close": 10.0},
            {"date": sessions[1], "symbol": "US.B", "open": 10.0, "close": 10.0},
            {"date": sessions[1], "symbol": "US.C", "open": 30.0, "close": 30.0},
            {"date": sessions[2], "symbol": "US.A", "open": 20.0, "close": 20.0},
            {"date": sessions[2], "symbol": "US.B", "open": 10.0, "close": 10.0},
            {"date": sessions[2], "symbol": "US.C", "open": 30.0, "close": 30.0},
        ]
    )
    # US.A is a member throughout but its bar is missing on sessions[1] (a
    # mid-history data hole), so settling is not legitimate and the backtest
    # must fail closed rather than zero-fill.
    membership = PointInTimeUniverse(
        [
            MembershipInterval("security-a", "US.A", sessions[0].date()),
            MembershipInterval("security-b", "US.B", sessions[0].date()),
            MembershipInterval("security-c", "US.C", sessions[1].date()),
        ]
    )
    engine = DailyCrossSectionalBacktester(
        legacy_template(
            long_quantile=0.5,
            short_quantile=0.5,
            max_position_weight=0.5,
        ),
        point_in_time_universe=membership,
    )

    with pytest.raises(ValueError, match="refusing to zero-fill impossible P&L"):
        engine.run(market, {"field": "close"})


def test_rebrand_interior_hole_settles_at_last_close() -> None:
    """The FISV->FI rebrand class: a held symbol's series has an INTERIOR hole
    (bars resume later under the old ticker) exactly while membership has
    moved to the successor ticker. The position must settle at the last real
    close instead of failing the whole backtest: the security was always
    tradable, the ticker string changed, and inventing a boundary exit at the
    last real price is not fabricated P&L. Reproduces C012's 4x
    "no finite execution-session open-to-close return" infra death.
    """
    sessions = pd.to_datetime(
        [
            "2024-01-02",
            "2024-01-03",
            "2024-01-04",
            "2024-01-05",
            "2024-01-08",
            "2024-01-09",
        ]
    )
    # US.OLD trades sessions 0-1, vanishes during sessions 2-4 (the FI-era
    # hole while the successor owns membership), then reappears on session 5
    # (the re-rebrand). Membership: OLD owns 0-1, NEW owns 2-4, OLD again 5.
    market = pd.DataFrame(
        [
            {"date": sessions[0], "symbol": "US.OLD", "open": 40.0, "close": 40.0},
            {"date": sessions[0], "symbol": "US.NEW", "open": 10.0, "close": 10.0},
            {"date": sessions[0], "symbol": "US.BYST", "open": 30.0, "close": 30.0},
            {"date": sessions[1], "symbol": "US.OLD", "open": 40.0, "close": 40.0},
            {"date": sessions[1], "symbol": "US.NEW", "open": 10.0, "close": 10.0},
            {"date": sessions[1], "symbol": "US.BYST", "open": 30.0, "close": 30.0},
            {"date": sessions[2], "symbol": "US.NEW", "open": 10.0, "close": 10.0},
            {"date": sessions[2], "symbol": "US.BYST", "open": 30.0, "close": 30.0},
            {"date": sessions[3], "symbol": "US.NEW", "open": 10.0, "close": 10.0},
            {"date": sessions[3], "symbol": "US.BYST", "open": 30.0, "close": 30.0},
            {"date": sessions[4], "symbol": "US.NEW", "open": 10.0, "close": 10.0},
            {"date": sessions[4], "symbol": "US.BYST", "open": 30.0, "close": 30.0},
            {"date": sessions[5], "symbol": "US.OLD", "open": 40.0, "close": 40.0},
            {"date": sessions[5], "symbol": "US.NEW", "open": 10.0, "close": 10.0},
            {"date": sessions[5], "symbol": "US.BYST", "open": 30.0, "close": 30.0},
        ]
    )
    membership = PointInTimeUniverse(
        [
            MembershipInterval("security-old", "US.OLD", sessions[0].date(), sessions[1].date()),
            MembershipInterval("security-new", "US.NEW", sessions[2].date(), sessions[4].date()),
            MembershipInterval("security-old-2", "US.OLD", sessions[5].date()),
            MembershipInterval("security-byst", "US.BYST", sessions[0].date()),
        ]
    )
    engine = DailyCrossSectionalBacktester(
        legacy_template(
            long_quantile=0.5,
            short_quantile=0.5,
            max_position_weight=0.5,
        ),
        point_in_time_universe=membership,
    )

    result = engine.run(market, {"field": "close"})
    # The fixture must hold OLD into the hole: sessions[0] execution weight
    # is zero (no prior signal) but sessions[1] carries the lagged long.
    # Guard against silent fixture regression back to a vacuous hold:
    assert result.execution_weights.loc[sessions[1], "US.OLD"] > 0.0
    # OLD is realized at sessions[1]'s close (the last real price before the
    # hole) and must not be carried, at any weight, through the hole where
    # the successor owns membership.
    for hole_session in sessions[2:5]:
        assert result.execution_weights.loc[hole_session, "US.OLD"] == 0.0
    assert not result.daily["gross_return"].isna().any()
