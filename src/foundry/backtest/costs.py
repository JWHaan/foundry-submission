"""Deterministic one-way transaction-cost, borrow, and impact model.

FillModel v2 (docs/logic/FILL_MODEL.md): one model feeds research PnL, gate
inputs, and paper reconciliation (invariant I7). Commission, spread
(half-spread), and slippage are proportional to traded notional; borrow is a
daily carry cost on the held short book; impact is participation-aware:

- linear leftover: ``c * |dw| * p``
- temporary (Almgren-style square root): ``k * sigma * sqrt(p) * |dw|``

where ``p = q / ADV`` is the participation rate, ``q = |dw| * N`` is traded
notional from ``paper/order_planner.py`` quantities, and ``sigma`` / ADV are
trailing as-of-bar estimates from ``data/features.py`` under the same PIT
rules as everything else. Callers may pass ``participation_rate`` explicitly
(paper intents) instead of deriving it from weights and ``gross_notional``.

Foundry adds the Moomoo per-order fee schedule (BUILD.md §4 Costs), charged on
top of the bps terms:

- ``per_order_fee`` dollars for every name whose traded notional is at least
  ``min_order_notional`` (one order per name per rebalance);
- ``per_share_sell_fee`` dollars per share sold, capped at
  ``sell_fee_cap_per_order`` per order. Shares come from traded notional and
  the execution price, so ``prices`` is required whenever a sell is charged.

Dollar fees are divided by ``gross_notional``, which is the account NAV the
weights are fractions of ($100k for the competition). Defaults are the
competition values; there is deliberately no $1M default left anywhere.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    traded_fraction: float
    turnover: float
    commission_cost: float
    spread_cost: float
    slippage_cost: float
    transaction_cost: float
    borrow_cost: float = 0.0
    impact_cost: float = 0.0
    temp_impact_cost: float = 0.0
    linear_impact_cost: float = 0.0
    fee_cost: float = 0.0
    order_count: int = 0

    @property
    def total_cost(self) -> float:
        return self.transaction_cost + self.borrow_cost + self.impact_cost + self.fee_cost


def participation_for_notional(order_notional: pd.Series, adv_notional: pd.Series) -> pd.Series:
    """Shared participation helper for backtest and paper (invariant I7).

    ``order_notional`` is ``|delta_qty| * price`` per symbol (from
    ``OrderPlanner`` intents in paper, from ``|dw| * N`` in research).
    Returns ``q / ADV`` floored at zero where ADV is tradable, zero where
    ADV is zero/missing so missing volume means no fabricated impact.
    """

    order, adv = order_notional.astype(float).align(
        adv_notional.astype(float), join="outer", fill_value=0.0
    )
    if not np.isfinite(order).all() or not np.isfinite(adv.where(adv != 0).fillna(0.0)).all():
        raise ValueError("order and ADV notionals must be finite")
    if ((order < 0.0) & np.isfinite(order)).any():
        raise ValueError("order notional must be non-negative")
    tradable = adv > 0.0
    participation = order.div(adv.where(tradable)).fillna(0.0)
    return participation.clip(lower=0.0).astype(float)


@dataclass(frozen=True, slots=True)
class CostModel:
    transaction_cost_bps: float = 5.0
    commission_bps: float = 0.0
    spread_bps: float | None = 2.0
    slippage_bps: float | None = 3.0
    borrow_bps_annual: float = 600.0
    impact_coefficient: float = 0.10
    sqrt_impact_coefficient: float = 0.0
    gross_notional: float = 100_000.0
    per_order_fee: float = 0.99
    per_share_sell_fee: float = 0.000166
    sell_fee_cap_per_order: float = 8.30
    min_order_notional: float = 500.0

    def __post_init__(self) -> None:
        fee_terms = (
            self.per_order_fee,
            self.per_share_sell_fee,
            self.sell_fee_cap_per_order,
            self.min_order_notional,
        )
        if any(not math.isfinite(value) or value < 0 for value in fee_terms):
            raise ValueError("fee assumptions must be finite and non-negative")
        supplied = (self.spread_bps, self.slippage_bps)
        if (
            self.transaction_cost_bps < 0
            or self.commission_bps < 0
            or self.borrow_bps_annual < 0
            or self.impact_coefficient < 0
            or self.sqrt_impact_coefficient < 0
            or self.gross_notional <= 0
            or any(value is not None and value < 0 for value in supplied)
        ):
            raise ValueError("cost assumptions cannot be negative")
        if not math.isclose(
            self.resolved_spread_bps + self.resolved_slippage_bps,
            self.transaction_cost_bps,
            abs_tol=1e-12,
        ):
            raise ValueError("spread_bps + slippage_bps must equal transaction_cost_bps")

    @property
    def resolved_spread_bps(self) -> float:
        if self.spread_bps is not None:
            return self.spread_bps
        if self.slippage_bps is not None:
            return self.transaction_cost_bps - self.slippage_bps
        return self.transaction_cost_bps / 2.0

    @property
    def resolved_slippage_bps(self) -> float:
        if self.slippage_bps is not None:
            return self.slippage_bps
        if self.spread_bps is not None:
            return self.transaction_cost_bps - self.spread_bps
        return self.transaction_cost_bps / 2.0

    @property
    def total_one_way_bps(self) -> float:
        return self.resolved_spread_bps + self.resolved_slippage_bps + self.commission_bps

    def evaluate(
        self,
        current_weights: pd.Series,
        previous_weights: pd.Series | None = None,
        *,
        adv_notional: pd.Series | None = None,
        sigma: pd.Series | None = None,
        participation_rate: pd.Series | None = None,
        prices: pd.Series | None = None,
    ) -> CostBreakdown:
        """Cost of moving from ``previous_weights`` to ``current_weights``.

        ``adv_notional`` supplies each symbol's average daily notional volume
        (price x volume). Without it — and without ``participation_rate`` —
        the impact term is skipped. ``sigma`` is the trailing as-of-bar daily
        volatility (fraction, e.g. 0.02) used only by the sqrt temporary term.
        ``participation_rate`` (``q / ADV`` per symbol, e.g. from
        :func:`participation_for_notional`) overrides the internally derived
        ``|dw| * N / ADV`` so paper fills use the same function as the
        backtest with planner quantities. ``prices`` is the per-symbol
        execution price, required when any sell is charged the per-share fee.
        """

        previous = (
            pd.Series(0.0, index=current_weights.index, dtype=float)
            if previous_weights is None
            else previous_weights
        )
        current, previous = current_weights.astype(float).align(
            previous.astype(float), join="outer", fill_value=0.0
        )
        if not np.isfinite(current).all() or not np.isfinite(previous).all():
            raise ValueError("portfolio weights must be finite")
        delta = (current - previous).abs()
        traded_fraction = float(delta.sum())
        turnover = traded_fraction / 2.0
        commission_cost = traded_fraction * self.commission_bps / 10_000.0
        spread_cost = traded_fraction * self.resolved_spread_bps / 10_000.0
        slippage_cost = traded_fraction * self.resolved_slippage_bps / 10_000.0
        transaction_cost = commission_cost + spread_cost + slippage_cost

        short_notional = float(-current[current < 0.0].sum())
        borrow_cost = short_notional * self.borrow_bps_annual / 10_000.0 / 252.0

        participation: pd.Series | None = None
        if participation_rate is not None:
            participation = participation_rate.reindex(delta.index).astype(float)
            if not np.isfinite(participation).all():
                raise ValueError("participation_rate must be finite where a portfolio is traded")
            if bool((participation < 0.0).any()):
                raise ValueError("participation_rate cannot be negative")
        elif adv_notional is not None and (
            self.impact_coefficient > 0.0 or self.sqrt_impact_coefficient > 0.0
        ):
            adv = adv_notional.reindex(delta.index).astype(float)
            if not np.isfinite(adv).all():
                raise ValueError("ADV notional must be finite where a portfolio is traded")
            tradable = (adv > 0.0).fillna(False)
            participation = (delta * self.gross_notional).div(adv.where(tradable))
            participation = participation.fillna(0.0).clip(lower=0.0)
            participation = participation.where(tradable, 0.0)

        linear_impact = 0.0
        temp_impact = 0.0
        if participation is not None:
            weights = delta.astype(float)
            part = participation.astype(float).clip(lower=0.0).fillna(0.0)
            if self.impact_coefficient > 0.0:
                linear_impact = float((weights * part).sum() * self.impact_coefficient)
            if self.sqrt_impact_coefficient > 0.0:
                if sigma is None:
                    raise ValueError("sigma is required when sqrt_impact_coefficient > 0")
                vol = sigma.reindex(delta.index).astype(float)
                if not np.isfinite(vol).all():
                    raise ValueError("sigma must be finite where sqrt impact is charged")
                if bool((vol < 0.0).any()):
                    raise ValueError("sigma cannot be negative")
                sqrt_part = np.sqrt(part.to_numpy(dtype=float))
                temp_impact = float(
                    (weights.to_numpy(dtype=float) * vol.to_numpy(dtype=float) * sqrt_part).sum()
                    * self.sqrt_impact_coefficient
                )
        impact_cost = linear_impact + temp_impact

        fees = self.fees_many(
            current.to_frame().T,
            previous.to_frame().T,
            prices=None if prices is None else prices.to_frame().T,
        )

        return CostBreakdown(
            traded_fraction=traded_fraction,
            turnover=turnover,
            commission_cost=commission_cost,
            spread_cost=spread_cost,
            slippage_cost=slippage_cost,
            transaction_cost=transaction_cost,
            borrow_cost=borrow_cost,
            impact_cost=impact_cost,
            temp_impact_cost=temp_impact,
            linear_impact_cost=linear_impact,
            fee_cost=float(fees["fee_cost"].iloc[0]),
            order_count=int(fees["order_count"].iloc[0]),
        )

    def fees_many(
        self,
        current: pd.DataFrame,
        previous: pd.DataFrame,
        *,
        prices: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """Per-session Moomoo fee as a fraction of NAV, plus the order count.

        ``current`` and ``previous`` must already share index and columns.
        Fails closed: a charged sell without a finite positive price raises
        rather than pricing the per-share fee at zero.
        """

        trade_dollars = (current - previous).abs() * self.gross_notional
        is_order = trade_dollars > 1e-9
        if self.min_order_notional > 0.0:
            is_order &= trade_dollars >= self.min_order_notional - 1e-9
        order_count = is_order.sum(axis=1).astype("int64")
        fee_dollars = order_count.astype(float) * self.per_order_fee

        sold_dollars = ((previous - current).clip(lower=0.0) * self.gross_notional).where(
            is_order, 0.0
        )
        charged = sold_dollars > 0.0
        if self.per_share_sell_fee > 0.0 and bool(charged.to_numpy().any()):
            if prices is None:
                raise ValueError("prices are required to charge the per-share sell fee")
            price = prices.reindex(index=current.index, columns=current.columns).astype(float)
            price_values = price.to_numpy(dtype=float)
            bad = charged.to_numpy() & ~(np.isfinite(price_values) & (price_values > 0.0))
            if bad.any():
                raise ValueError("sold names need a finite positive execution price")
            shares = sold_dollars.div(price.where(charged)).fillna(0.0)
            sell_fee = (shares * self.per_share_sell_fee).clip(upper=self.sell_fee_cap_per_order)
            fee_dollars = fee_dollars + sell_fee.sum(axis=1)

        return pd.DataFrame(
            {"fee_cost": fee_dollars / self.gross_notional, "order_count": order_count},
            index=current.index,
        )

    def evaluate_many(
        self,
        current_weights: pd.DataFrame,
        previous_weights: pd.DataFrame | None = None,
        *,
        adv_notional: pd.DataFrame | None = None,
        sigma: pd.DataFrame | None = None,
        participation_rate: pd.DataFrame | None = None,
        prices: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        """Vectorized batch form of :meth:`evaluate` over a weight history.

        ``current_weights`` / ``previous_weights`` are session x symbol frames;
        ``None`` previous weights mean every position is a fresh trade. Symbols
        are aligned over the *union* of both frames, exactly as the scalar
        :meth:`evaluate` aligns its two series, so a symbol that leaves the book
        is charged its exit trade and a new one its entry. The result is indexed
        like ``current_weights`` with one column per :class:`CostBreakdown`
        field, and each row is numerically identical to :meth:`evaluate` for
        that session (pinned by the differential tests in
        ``tests/unit/test_fill_model.py``). It exists so the daily backtest can
        price a full history in one pass instead of one pandas call per session.
        """

        current = current_weights.astype(float)
        if previous_weights is None:
            previous = pd.DataFrame(0.0, index=current.index, columns=current.columns, dtype=float)
        else:
            previous_frame = previous_weights.astype(float)
            columns = current.columns.union(previous_frame.columns, sort=False)
            current = current.reindex(columns=columns, fill_value=0.0)
            previous = previous_frame.reindex(index=current.index, columns=columns, fill_value=0.0)
        if (
            not np.isfinite(current.to_numpy(dtype=float)).all()
            or not np.isfinite(previous.to_numpy(dtype=float)).all()
        ):
            raise ValueError("portfolio weights must be finite")
        delta = (current - previous).abs()
        traded_fraction = delta.sum(axis=1)
        turnover = traded_fraction / 2.0
        commission_cost = traded_fraction * self.commission_bps / 10_000.0
        spread_cost = traded_fraction * self.resolved_spread_bps / 10_000.0
        slippage_cost = traded_fraction * self.resolved_slippage_bps / 10_000.0
        transaction_cost = commission_cost + spread_cost + slippage_cost

        short_notional = (-current.clip(upper=0.0)).sum(axis=1)
        borrow_cost = short_notional * self.borrow_bps_annual / 10_000.0 / 252.0

        participation: pd.DataFrame | None = None
        if participation_rate is not None:
            participation = participation_rate.reindex(
                index=delta.index, columns=delta.columns
            ).astype(float)
            if not np.isfinite(participation.to_numpy(dtype=float)).all():
                raise ValueError("participation_rate must be finite where a portfolio is traded")
            if bool((participation < 0.0).to_numpy().any()):
                raise ValueError("participation_rate cannot be negative")
        elif adv_notional is not None and (
            self.impact_coefficient > 0.0 or self.sqrt_impact_coefficient > 0.0
        ):
            adv = adv_notional.reindex(index=delta.index, columns=delta.columns).astype(float)
            if not np.isfinite(adv.to_numpy(dtype=float)).all():
                raise ValueError("ADV notional must be finite where a portfolio is traded")
            tradable = adv > 0.0
            participation = (delta * self.gross_notional).div(adv.where(tradable))
            participation = participation.fillna(0.0).clip(lower=0.0)
            participation = participation.where(tradable, 0.0)

        linear_impact = pd.Series(0.0, index=delta.index, dtype=float)
        temp_impact = pd.Series(0.0, index=delta.index, dtype=float)
        if participation is not None:
            part = participation.clip(lower=0.0).fillna(0.0)
            if self.impact_coefficient > 0.0:
                linear_impact = (delta * part).sum(axis=1) * self.impact_coefficient
            if self.sqrt_impact_coefficient > 0.0:
                if sigma is None:
                    raise ValueError("sigma is required when sqrt_impact_coefficient > 0")
                vol = sigma.reindex(index=delta.index, columns=delta.columns).astype(float)
                if not np.isfinite(vol.to_numpy(dtype=float)).all():
                    raise ValueError("sigma must be finite where sqrt impact is charged")
                if bool((vol < 0.0).to_numpy().any()):
                    raise ValueError("sigma cannot be negative")
                temp_impact = (delta * vol * np.sqrt(part)).sum(
                    axis=1
                ) * self.sqrt_impact_coefficient
        impact_cost = linear_impact + temp_impact
        fees = self.fees_many(current, previous, prices=prices)

        return pd.DataFrame(
            {
                "traded_fraction": traded_fraction,
                "turnover": turnover,
                "commission_cost": commission_cost,
                "spread_cost": spread_cost,
                "slippage_cost": slippage_cost,
                "transaction_cost": transaction_cost,
                "borrow_cost": borrow_cost,
                "impact_cost": impact_cost,
                "temp_impact_cost": temp_impact,
                "linear_impact_cost": linear_impact,
                "fee_cost": fees["fee_cost"],
                "order_count": fees["order_count"],
            },
            index=current.index,
        )
