"""Generation-2 backtest semantics: buy-and-hold drift, delisting terminal
returns, and walk-forward fold construction."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from legacy import legacy_template

from foundry.backtest import DailyCrossSectionalBacktester
from foundry.data.point_in_time import MembershipInterval, PointInTimeUniverse


def _drift_market(days: int = 45) -> pd.DataFrame:
    """Stable cross-sectional ordering; per-name returns differ daily."""

    dates = pd.bdate_range("2024-01-01", periods=days)
    rows = []
    for position, session in enumerate(dates):
        for index in range(4):
            base = 100.0 + index * 10.0
            day_return = 0.001 * ((index + 1) * (position + 1) % 5 - 2)
            close = base * (1.0 + day_return)
            rows.append(
                {
                    "symbol": f"S{index}",
                    "date": session,
                    "open": base,
                    "close": close,
                    "high": close * 1.001,
                    "low": close * 0.999,
                    "volume": 1_000_000.0,
                }
            )
    return pd.DataFrame(rows)


def test_holdings_drift_between_monthly_rebalances() -> None:
    result = DailyCrossSectionalBacktester(
        legacy_template(
            rebalance="monthly",
            long_quantile=0.25,
            short_quantile=0.25,
            max_position_weight=0.50,
        )
    ).run(_drift_market(), {"field": "close"})

    weights = result.execution_weights
    sessions = list(weights.index)
    # sessions[1] is the first monthly rebalance execution; sessions[2] and
    # [3] are buy-and-hold sessions whose holdings must drift apart.
    drifted_a = weights.loc[sessions[2]]
    drifted_b = weights.loc[sessions[3]]
    assert not drifted_a.equals(drifted_b), (
        "weights must drift with returns between monthly rebalances"
    )

    # Non-rebalance sessions are buy-and-hold: no trades, zero turnover.
    turnover = result.daily["turnover"]
    between = result.daily.index[2:20]
    assert (turnover.loc[between] < 1e-12).all(), turnover.loc[between].to_list()


def test_drifted_weight_matches_buy_and_hold_math() -> None:
    market = _drift_market(days=10)
    result = DailyCrossSectionalBacktester(
        legacy_template(
            rebalance="monthly",
            long_quantile=0.25,
            short_quantile=0.25,
            max_position_weight=0.50,
        )
    ).run(market, {"field": "close"})

    # Manually recompute one held weight through one drifted session.
    exec_w = result.execution_weights
    session_a, session_b = list(exec_w.index)[1], list(exec_w.index)[2]
    symbol = "S3"  # highest close -> long leg
    post = float(exec_w.loc[session_a, symbol])
    assert post != 0.0
    row = market[(market["date"] == session_a) & (market["symbol"] == symbol)].iloc[0]
    asset_return = float(row["close"]) / float(row["open"]) - 1.0
    gross = float(result.daily.loc[session_a, "gross_return"])
    expected = post * (1.0 + asset_return) / (1.0 + gross)
    assert float(exec_w.loc[session_b, symbol]) == pytest.approx(expected, rel=1e-12)


def _pit_market() -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", "2024-01-12")
    rows = []
    for session in dates:
        for index, symbol in enumerate(("US.A", "US.B", "US.C", "US.D")):
            if symbol == "US.A" and session > pd.Timestamp("2024-01-10"):
                continue  # delisted: no bars after membership end
            base = 200.0 - index * 10.0  # US.A highest -> long leg
            close = base * (1.0 + 0.001 * index)
            rows.append(
                {
                    "symbol": symbol,
                    "date": session,
                    "open": base,
                    "close": close,
                    "high": close * 1.001,
                    "low": close * 0.999,
                    "volume": 1_000_000.0,
                }
            )
    return pd.DataFrame(rows)


def _pit_universe() -> PointInTimeUniverse:
    return PointInTimeUniverse(
        [
            MembershipInterval(
                canonical_security_id="sec-a",
                symbol="US.A",
                effective_from=date(2024, 1, 1),
                effective_to=date(2024, 1, 10),
                delisting_date=date(2024, 1, 10),
            ),
            *[
                MembershipInterval(
                    canonical_security_id=f"sec-{symbol.lower()}",
                    symbol=symbol,
                    effective_from=date(2024, 1, 1),
                )
                for symbol in ("US.B", "US.C", "US.D")
            ],
        ]
    )


def test_delisting_realizes_terminal_return() -> None:
    template = legacy_template(
        long_quantile=0.25,
        short_quantile=0.25,
        max_position_weight=0.50,
        delisting_terminal_return=-0.30,
    )
    result = DailyCrossSectionalBacktester(template, point_in_time_universe=_pit_universe()).run(
        _pit_market(), {"field": "close"}
    )

    daily = result.daily
    assert (daily["delisting_terminal_pnl"] != 0.0).any()
    delist_session = daily.index[daily["delisting_terminal_pnl"] != 0.0][0]
    assert delist_session == pd.Timestamp("2024-01-11")

    # Recompute the expected terminal P&L from observable state: the drifted
    # pre-trade weight is the prior hold weight grown by that session's asset
    # return over the portfolio return.
    prior = pd.Timestamp("2024-01-10")
    post = float(result.execution_weights.loc[prior, "US.A"])
    row = _pit_market()
    row = row[(row["date"] == prior) & (row["symbol"] == "US.A")].iloc[0]
    asset_return = float(row["close"]) / float(row["open"]) - 1.0
    gross = float(daily.loc[prior, "gross_return"])
    pre_weight = post * (1.0 + asset_return) / (1.0 + gross)
    expected_pnl = pre_weight * -0.30
    assert float(daily.loc[delist_session, "delisting_terminal_pnl"]) == pytest.approx(
        expected_pnl, rel=1e-12
    )
    assert float(result.execution_weights.loc[delist_session, "US.A"]) == 0.0


def test_delisting_terminal_return_validates_bounds() -> None:
    with pytest.raises(ValueError, match="delisting_terminal_return"):
        legacy_template(delisting_terminal_return=-1.5)
