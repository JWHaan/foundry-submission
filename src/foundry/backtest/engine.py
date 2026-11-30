"""Narrow V1 daily cross-sectional backtesting engine."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

import numpy as np
import pandas as pd

from foundry.data.point_in_time import PointInTimeUniverse
from foundry.signals import CompiledSignal, SignalCompiler, SignalNode

from .costs import CostModel
from .result import BacktestResult
from .template import StrategyTemplate, equal_weight_targets_from_arrays
from .timeline import BacktestTimeline
from .validation_split import ChronologicalSplit, chronological_split

SignalInput = CompiledSignal | SignalNode | Mapping[str, Any] | Callable[[pd.DataFrame], pd.Series]


@dataclass(frozen=True, slots=True)
class BacktestContext:
    """Signal-independent preparation for one market panel.

    Building this is the expensive part of a backtest that does not depend on
    the signal: frame validation and sorting, the session/symbol axes, and the
    open-to-close, ADV, and trailing-volatility matrices. A strategy-family
    sweep evaluates many signals over the same panel, so it builds one context
    and reuses it for every variant.
    """

    market: pd.DataFrame
    time_column: str
    timeline: BacktestTimeline
    symbols: tuple[str, ...]
    open_to_close: pd.DataFrame
    adv_notional: pd.DataFrame
    trailing_sigma: pd.DataFrame
    execution_prices: pd.DataFrame
    pit_excluded: pd.DataFrame | None = None
    delisting_exit: pd.DataFrame | None = None


@dataclass(frozen=True, slots=True)
class SplitBacktestResult:
    train: BacktestResult
    validation: BacktestResult
    split: ChronologicalSplit


class DailyCrossSectionalBacktester:
    """Apply day-T signals to day-(T+1) open-to-close returns."""

    def __init__(
        self,
        template: StrategyTemplate | None = None,
        compiler: SignalCompiler | None = None,
        point_in_time_universe: PointInTimeUniverse | None = None,
    ) -> None:
        self.template = template or StrategyTemplate()
        self.compiler = compiler or SignalCompiler()
        self.point_in_time_universe = point_in_time_universe
        self.cost_model: CostModel = self.template.cost_model()

    def run(self, frame: pd.DataFrame, signal: SignalInput) -> BacktestResult:
        return self.run_with_context(self.prepare_context(frame), signal)

    def prepare_context(self, frame: pd.DataFrame) -> BacktestContext:
        """Build the signal-independent preparation for one market panel.

        Frame validation and sorting, the session/symbol axes, and the
        open-to-close / ADV / trailing-volatility matrices do not depend on the
        signal. A family sweep evaluates many signals over the same panel, so it
        builds this once and reuses it for every variant.
        """

        market, time_column = self._prepare_market(frame)
        timeline = BacktestTimeline.from_frame(market, time_column)
        symbols = tuple(sorted(market["symbol"].astype(str).unique()))
        open_to_close = self._open_to_close_returns(market, time_column, timeline, symbols)
        adv_notional = self._adv_notional(market, time_column, timeline, symbols)
        trailing_sigma = self._trailing_sigma(market, time_column, timeline, symbols)
        execution_prices = self._session_opens(market, time_column, timeline, symbols)
        pit_excluded: pd.DataFrame | None = None
        delisting_exit: pd.DataFrame | None = None
        if self.point_in_time_universe is not None:
            # A PIT universe defines exits ex-ante: a symbol's snapshot ends at
            # its last in-index session, so a position held there has no bar on
            # the following session. Realize it at the last available close
            # (zero weight and zero return from the exit session on) instead of
            # failing: settling at the last real price is not fabricated P&L.
            # A held position with no bar while the symbol is STILL a member is
            # a data hole and still fails closed in the engine check.
            #
            # Interior holes get the same treatment when membership has moved
            # on: a ticker rebrand (the FISV->FI class) leaves the old symbol
            # with bars on both edges and a hole in between, and a position
            # held across the boundary has no exit pricing for the gap
            # (C012's infra death). Where the symbol is no longer a member on a
            # bar-less session, the security was still tradable under its
            # successor; settling at the last real close is the same
            # non-fabricated exit, applied mid-series.
            # One membership lookup per unique session date (not per
            # symbol x session): members_on scans every interval, and the
            # naive nested loop is O(symbols x sessions x intervals).
            members_by_date: dict[pd.Timestamp, frozenset[str]] = {}
            for session_ts in open_to_close.index:
                members_by_date[session_ts] = frozenset(
                    self.point_in_time_universe.members_on(cast(pd.Timestamp, session_ts).date())
                )
            not_member = {
                symbol: pd.Series(
                    [symbol not in members_by_date[ts] for ts in open_to_close.index],
                    index=open_to_close.index,
                )
                for symbol in symbols
            }
            adjusted = open_to_close.copy()
            pit_excluded = pd.DataFrame(False, index=open_to_close.index, columns=list(symbols))
            for symbol in symbols:
                series = open_to_close[symbol]
                missing = series.isna() & not_member[symbol]
                if not missing.any():
                    continue
                # Zero exactly the bar-less non-member sessions: the end-of-
                # series case zeroes everything after the last bar, and the
                # rebrand hole zeroes just the gap — a symbol that re-enters
                # membership with live bars (the 2025 FISV re-rebrand) stays
                # selectable again.
                adjusted.loc[missing, symbol] = 0.0
                pit_excluded.loc[missing, symbol] = True
            open_to_close = adjusted
            delisting_exit = pd.DataFrame(False, index=open_to_close.index, columns=list(symbols))
            for symbol in symbols:
                delist_ends = [
                    interval.effective_to
                    for interval in self.point_in_time_universe.intervals_for(symbol)
                    if interval.delisting_date is not None and interval.effective_to is not None
                ]
                if not delist_ends:
                    continue
                after_end = np.zeros(len(open_to_close.index), dtype=bool)
                for end in delist_ends:
                    after_end |= np.asarray(open_to_close.index > pd.Timestamp(end))
                delisting_exit[symbol] = pit_excluded[symbol].to_numpy(dtype=bool) & after_end
        return BacktestContext(
            market=market,
            time_column=time_column,
            timeline=timeline,
            symbols=symbols,
            open_to_close=open_to_close,
            adv_notional=adv_notional,
            trailing_sigma=trailing_sigma,
            execution_prices=execution_prices,
            pit_excluded=pit_excluded,
            delisting_exit=delisting_exit,
        )

    def run_with_context(self, context: BacktestContext, signal: SignalInput) -> BacktestResult:
        market = context.market
        time_column = context.time_column
        timeline = context.timeline
        symbols = context.symbols
        signal_values, signal_metadata = self._evaluate_signal(market, signal)
        market = market.assign(__signal=signal_values.to_numpy(dtype=float))

        # Build the cross-section once as a (session x symbol) matrix and run the
        # selection per rebalance session in numpy, then carry targets forward.
        # The prior version constructed a Series and wrote one DataFrame row per
        # session, which dominated runtime on a long daily panel.
        prepared = market.loc[:, [time_column, "symbol", "__signal"]].copy()
        prepared["symbol"] = prepared["symbol"].astype(str)
        signal_matrix = (
            prepared.pivot(index=time_column, columns="symbol", values="__signal")
            .reindex(index=timeline.sessions, columns=symbols)
            .to_numpy(dtype=float)
        )
        symbol_array = np.asarray(symbols, dtype=object)
        # NaN (not 0) so ``ffill`` carries a target across non-rebalance sessions;
        # 0.0 is a valid value and would otherwise stop the carry-forward.
        target_matrix = np.full(signal_matrix.shape, np.nan, dtype=float)
        session_positions = {
            session: position for position, session in enumerate(timeline.sessions)
        }
        for session in timeline.rebalance_sessions(self.template.rebalance):
            position = session_positions[session]
            target_matrix[position] = equal_weight_targets_from_arrays(
                signal_matrix[position], symbol_array, self.template
            )
        targets = (
            pd.DataFrame(
                target_matrix,
                index=pd.Index(timeline.sessions, name="session"),
                columns=symbols,
            )
            .ffill()
            .fillna(0.0)
        )

        # Buy-and-hold weight accounting. Target weights apply only at
        # rebalance execution sessions; between them holdings drift with
        # returns and no restoration trades occur, so transaction costs
        # reflect actual trades rather than an implicitly free daily
        # constant-mix rebalance.
        session_count, symbol_count = signal_matrix.shape
        desired = np.zeros(signal_matrix.shape, dtype=float)
        rebalance_execution = np.zeros(session_count, dtype=bool)
        for session in timeline.rebalance_sessions(self.template.rebalance):
            signal_position = session_positions[session]
            execution_session = timeline.execution_session(session, self.template.signal_lag_days)
            if execution_session is None:
                continue
            execution_position = session_positions[execution_session]
            desired[execution_position] = target_matrix[signal_position]
            rebalance_execution[execution_position] = True

        pit_mask = (
            context.pit_excluded.to_numpy(dtype=bool)
            if context.pit_excluded is not None
            else np.zeros(signal_matrix.shape, dtype=bool)
        )
        delist_mask = (
            context.delisting_exit.to_numpy(dtype=bool)
            if context.delisting_exit is not None
            else np.zeros(signal_matrix.shape, dtype=bool)
        )
        open_to_close = context.open_to_close
        returns = open_to_close.to_numpy(dtype=float)
        returns_filled = np.nan_to_num(returns, nan=0.0)
        terminal_return = float(self.template.delisting_terminal_return)

        session_index = pd.Index(timeline.sessions, name="session")
        hold_weights = np.zeros((session_count, symbol_count), dtype=float)
        pre_trade_weights = np.zeros((session_count, symbol_count), dtype=float)
        gross_returns = np.zeros(session_count, dtype=float)
        terminal_pnl = np.zeros(session_count, dtype=float)
        missing_positions: dict[str, list[str]] = {}
        drift = np.zeros(symbol_count, dtype=float)
        for position in range(session_count):
            pre = drift
            post = desired[position].copy() if rebalance_execution[position] else pre.copy()
            if pit_mask[position].any():
                post[pit_mask[position]] = 0.0
            held_delist = delist_mask[position] & (pre != 0.0)
            if held_delist.any():
                terminal_pnl[position] = float((pre[held_delist] * terminal_return).sum())
            pre_adj = pre.copy()
            pre_adj[delist_mask[position]] = pre[delist_mask[position]] * (1.0 + terminal_return)
            hold_weights[position] = post
            pre_trade_weights[position] = pre_adj
            session_gross = float(post @ returns_filled[position]) + terminal_pnl[position]
            missing = (np.abs(post) > 1e-15) & np.isnan(returns[position])
            if missing.any():
                missing_positions[str(session_index[position].date())] = [
                    str(symbol)
                    for symbol, is_missing in zip(symbols, missing, strict=True)
                    if is_missing
                ]
            gross_returns[position] = session_gross
            denominator = 1.0 + session_gross
            if denominator <= 0.0:
                raise ValueError("portfolio session return reached -100%; cannot drift weights")
            drift = post * (1.0 + returns_filled[position]) / denominator
        if missing_positions:
            raise ValueError(
                "an active position has no finite execution-session open-to-close return; "
                "refusing to zero-fill impossible P&L: "
                f"{missing_positions}"
            )

        execution_weights = pd.DataFrame(hold_weights, index=session_index, columns=symbols)
        previous_weights = pd.DataFrame(pre_trade_weights, index=session_index, columns=symbols)
        costs = self.cost_model.evaluate_many(
            execution_weights,
            previous_weights,
            adv_notional=context.adv_notional,
            sigma=context.trailing_sigma,
            prices=self._fee_prices(context.execution_prices),
        )
        gross_series = pd.Series(gross_returns, index=session_index, name="gross_return")
        daily = pd.DataFrame(
            {
                "gross_return": gross_series,
                "delisting_terminal_pnl": pd.Series(terminal_pnl, index=session_index),
                "transaction_cost": costs["transaction_cost"],
                "borrow_cost": costs["borrow_cost"],
                "impact_cost": costs["impact_cost"],
                "fee_cost": costs["fee_cost"],
                "total_cost": (
                    costs["transaction_cost"]
                    + costs["borrow_cost"]
                    + costs["impact_cost"]
                    + costs["fee_cost"]
                ),
                "order_count": costs["order_count"],
                "net_return": (
                    gross_series
                    - costs["transaction_cost"]
                    - costs["borrow_cost"]
                    - costs["impact_cost"]
                    - costs["fee_cost"]
                ),
                "traded_fraction": costs["traded_fraction"],
                "turnover": costs["turnover"],
                "gross_exposure": execution_weights.abs().sum(axis=1),
                "net_exposure": execution_weights.sum(axis=1),
            }
        )
        daily.index.name = "session"
        restored_signals = pd.Series(
            signal_values.to_numpy(dtype=float), index=market["__source_index"], name="signal"
        )
        metadata: dict[str, Any] = {
            "frequency": "daily",
            "return_interval": "next_session_open_to_close",
            "signal_lag_days": self.template.signal_lag_days,
            "weight_convention": "buy_and_hold_drift",
            "delisting_terminal_return": terminal_return,
            "strategy_template": self.template,
            **signal_metadata,
        }
        return BacktestResult(
            daily=daily,
            signals=restored_signals,
            target_weights=targets,
            execution_weights=execution_weights,
            metadata=metadata,
        )

    def run_split(
        self,
        frame: pd.DataFrame,
        signal: SignalInput,
        *,
        train_fraction: float = 0.70,
        min_train_sessions: int = 2,
        min_validation_sessions: int = 2,
    ) -> SplitBacktestResult:
        """Chronological train/validation split over a raw market frame."""

        return self._split_result(
            self.run(frame, signal),
            train_fraction=train_fraction,
            min_train_sessions=min_train_sessions,
            min_validation_sessions=min_validation_sessions,
        )

    def run_split_with_context(
        self,
        context: BacktestContext,
        signal: SignalInput,
        *,
        train_fraction: float = 0.70,
        min_train_sessions: int = 2,
        min_validation_sessions: int = 2,
    ) -> SplitBacktestResult:
        """Chronological split over a context built by :meth:`prepare_context`.

        Deliberately a separate entry point from :meth:`run_split`: a prepared
        context is only valid for the frame it was built from, so no frame
        argument is accepted that could silently disagree with it (mirrors
        :meth:`run` / :meth:`run_with_context`).
        """

        return self._split_result(
            self.run_with_context(context, signal),
            train_fraction=train_fraction,
            min_train_sessions=min_train_sessions,
            min_validation_sessions=min_validation_sessions,
        )

    def _split_result(
        self,
        result: BacktestResult,
        *,
        train_fraction: float,
        min_train_sessions: int,
        min_validation_sessions: int,
    ) -> SplitBacktestResult:
        split = chronological_split(
            result.daily.index,
            train_fraction=train_fraction,
            min_train_sessions=min_train_sessions,
            min_validation_sessions=min_validation_sessions,
        )
        return SplitBacktestResult(
            train=result.for_sessions(split.train_sessions),
            validation=result.for_sessions(split.validation_sessions),
            split=split,
        )

    def _prepare_market(self, frame: pd.DataFrame) -> tuple[pd.DataFrame, str]:
        if not isinstance(frame, pd.DataFrame):
            raise TypeError("backtester requires a pandas DataFrame")
        time_column = "timestamp" if "timestamp" in frame.columns else "date"
        required = {"symbol", time_column, "open", "close"}
        missing = sorted(required.difference(frame.columns))
        if missing:
            raise ValueError(f"market frame is missing required columns: {', '.join(missing)}")
        market = frame.copy()
        market["__source_index"] = frame.index
        market[time_column] = pd.to_datetime(market[time_column])
        if market[["symbol", time_column]].duplicated().any():
            raise ValueError("market frame contains duplicate (symbol, session) rows")
        for column in ("open", "close"):
            market[column] = pd.to_numeric(market[column], errors="raise").astype(float)
            if (~np.isfinite(market[column]) | (market[column] <= 0)).any():
                raise ValueError(f"market frame contains invalid {column} prices")
        market = market.sort_values([time_column, "symbol"], kind="mergesort").reset_index(
            drop=True
        )
        return market, time_column

    def _evaluate_signal(
        self, market: pd.DataFrame, signal: SignalInput
    ) -> tuple[pd.Series, dict[str, Any]]:
        if isinstance(signal, CompiledSignal):
            compiled = signal
        elif isinstance(signal, SignalNode):
            compiled = self.compiler.compile(signal)
        elif isinstance(signal, Mapping):
            compiled = self.compiler.compile(dict(signal))
        elif callable(signal):
            values = signal(market.copy())
            if not isinstance(values, pd.Series) or len(values) != len(market):
                raise TypeError(
                    "trusted signal callable must return one pandas Series value per row"
                )
            return values.reset_index(drop=True).astype(float), {"signal_hash": None}
        else:
            raise TypeError("unsupported signal input")
        return compiled(market).reset_index(drop=True), {
            "signal_hash": compiled.digest,
            "canonical_signal": compiled.canonical,
        }

    @staticmethod
    def _open_to_close_returns(
        market: pd.DataFrame,
        time_column: str,
        timeline: BacktestTimeline,
        symbols: tuple[str, ...],
    ) -> pd.DataFrame:
        values = market.assign(
            __open_to_close=market["close"].astype(float) / market["open"].astype(float) - 1.0
        ).pivot(index=time_column, columns="symbol", values="__open_to_close")
        values.columns = values.columns.astype(str)
        return values.reindex(index=timeline.sessions, columns=symbols)

    @staticmethod
    def _session_opens(
        market: pd.DataFrame,
        time_column: str,
        timeline: BacktestTimeline,
        symbols: tuple[str, ...],
    ) -> pd.DataFrame:
        """Session open per symbol: the T+1 execution price for share-based fees."""

        opens = market.pivot(index=time_column, columns="symbol", values="open")
        opens.columns = opens.columns.astype(str)
        return opens.reindex(index=timeline.sessions, columns=symbols).astype(float)

    @staticmethod
    def _fee_prices(opens: pd.DataFrame) -> pd.DataFrame:
        """Opens with gaps filled from the last real open.

        A PIT exit settles at the last available price on a session with no
        bar; the per-share fee for that exit uses the same last real price.
        A sold name with no price at all still fails closed in the cost model.
        """

        return opens.ffill()

    @staticmethod
    def _trailing_sigma(
        market: pd.DataFrame,
        time_column: str,
        timeline: BacktestTimeline,
        symbols: tuple[str, ...],
    ) -> pd.DataFrame:
        """Trailing 20-session daily close-to-close volatility (fraction).

        PIT trailing estimator matching ``_adv_notional`` convention so the
        sqrt temporary-impact term uses only as-of-bar data. Early sessions
        use an expanding std (``min_periods=5``); symbols without history
        carry zero volatility and therefore zero temporary impact.
        """
        closes = market.pivot(index=time_column, columns="symbol", values="close")
        closes.columns = closes.columns.astype(str)
        closes = closes.reindex(index=timeline.sessions, columns=symbols).astype(float)
        returns = closes.pct_change(fill_method=None).fillna(0.0)
        sigma = returns.rolling(window=20, min_periods=5).std().fillna(0.0)
        return sigma.clip(lower=0.0).astype(float)

    @staticmethod
    def _adv_notional(
        market: pd.DataFrame,
        time_column: str,
        timeline: BacktestTimeline,
        symbols: tuple[str, ...],
    ) -> pd.DataFrame:
        """Trailing 20-session mean of per-symbol notional volume (price x volume).

        Used by the FillModel's participation impact term. The early window
        uses an expanding mean (``min_periods=1``) so every session has a
        finite ADV; symbols without vendor volume trade at zero impact
        rather than a fabricated one.
        """

        if "volume" not in market.columns:
            frame = pd.DataFrame(
                0.0, index=pd.Index(timeline.sessions, name=time_column), columns=symbols
            )
            return frame
        notional = market.assign(
            __notional=market["close"].astype(float)
            * pd.to_numeric(market["volume"], errors="coerce").fillna(0.0).astype(float)
        ).pivot(index=time_column, columns="symbol", values="__notional")
        notional.columns = notional.columns.astype(str)
        notional = notional.reindex(index=timeline.sessions, columns=symbols).fillna(0.0)
        return notional.rolling(window=20, min_periods=1).mean()
