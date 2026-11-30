from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pandas as pd

from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import SignalBook, SignalTarget, record_from_json
from foundry.artifacts.store import ArtifactStore
from foundry.artifacts.types import ArtifactType
from foundry.backtest.template import (
    StrategyTemplate,
    equal_weight_targets,
)
from foundry.core.config import Settings
from foundry.core.enums import OrderSide, StrategyStatus
from foundry.core.ids import canonical_json, content_hash
from foundry.data.bars import (
    ET,
    BarCache,
    BarFetchError,
    BarSource,
    assemble_panel,
    bar_is_valid,
    sessions_before,
)
from foundry.data.eligibility import (
    MarketCapFetchError,
    MarketCapSource,
    YahooMarketCapResult,
    apply_membership_overrides,
    filter_eligible,
    load_overrides_csv,
)
from foundry.data.point_in_time import load_membership_csv
from foundry.data.quality import (
    FreshnessError,
    QualityReport,
    check_quality,
    clean_panel,
    verify_freshness,
)
from foundry.domain._immutability import jsonable
from foundry.domain.order import BrokerPosition
from foundry.domain.strategy import FrozenStrategy
from foundry.domain.symbol import CanonicalSymbol, SymbolNormalizationError
from foundry.ops.cycle import CycleStop
from foundry.signals.compiler import SignalCompiler
from foundry.strategy.live import LiveStrategyLoader


class DataQualityError(CycleStop):
    def __init__(self, detail: str) -> None:
        super().__init__("data_quality", detail)


class StaleDataError(CycleStop):
    def __init__(self, detail: str) -> None:
        super().__init__("stale_data", detail)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(stamp: datetime) -> bool:
    return (
        isinstance(stamp, datetime) and stamp.tzinfo is not None and stamp.utcoffset() is not None
    )


def _number(value: float) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _quality_gate(report: QualityReport) -> None:
    if not report.whole_book_ok:
        raise DataQualityError(f"quality failures: {report.failed_count}/{report.total_members}")
    if report.stale_names:
        raise StaleDataError(f"stale bars: {', '.join(sorted(report.stale_names))}")


def _freshness(report: QualityReport, now: datetime, cycle_session: date) -> None:
    # Calendar policy from foundry.data.quality (replaces elapsed-minutes gating for daily bars).
    try:
        verify_freshness(report, now=now, cycle_session=cycle_session)
    except FreshnessError as exc:
        raise (StaleDataError if exc.stale else DataQualityError)(str(exc)) from exc


def strategy_template(strategy: FrozenStrategy) -> StrategyTemplate:
    portfolio = strategy.portfolio_spec
    try:
        if portfolio["signal_lag_days"] != 1:
            raise ValueError("only one-session signal lag is supported")
        if portfolio["rebalance"] != strategy.rebalance_spec["frequency"]:
            raise ValueError("conflicting frozen rebalance frequency")
        return StrategyTemplate(
            rebalance=strategy.rebalance_spec["frequency"],
            signal_lag_days=portfolio["signal_lag_days"],
            long_quantile=portfolio["selection"]["long_quantile"],
            short_quantile=portfolio["selection"]["short_quantile"],
            gross_exposure=portfolio["gross_exposure"],
            weighting=portfolio["weighting"],
            max_position_weight=portfolio["max_position_weight"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DataQualityError(f"unsupported frozen portfolio: {exc}") from exc


def _rebalance_due(session: date, frequency: str) -> bool:
    previous = sessions_before(session, 1)[-1]
    if frequency == "daily":
        return True
    if frequency == "weekly":
        return session.isocalendar()[:2] != previous.isocalendar()[:2]
    return (session.year, session.month) != (previous.year, previous.month)


def _positions(positions: tuple[BrokerPosition, ...]) -> dict[str, float]:
    result = {}
    for position in positions:
        if position.symbol in result:
            raise DataQualityError("duplicate broker position")
        if not _number(position.quantity) or not _number(position.market_price):
            raise DataQualityError("invalid broker position")
        if position.market_price <= 0:
            raise DataQualityError("nonpositive broker mark")
        result[position.symbol] = position.quantity
    return result


# Required exit-only metadata; never admitted as a candidate signal for selection.
EXIT_ONLY_SIGNAL = 0.0


def _closing_side(quantity: float) -> OrderSide:
    return OrderSide.SELL if quantity > 0 else OrderSide.BUY


def target_shares(weight: float, nav: float, price: float) -> float:
    """Truncate symmetrically toward zero so neither leg exceeds its frozen notional budget."""

    return float(math.trunc(weight * nav / price))


def build_signal_book(
    strategy: FrozenStrategy,
    panel: pd.DataFrame,
    positions: tuple[BrokerPosition, ...],
    nav: float,
    session: date,
) -> SignalBook:
    if not strategy.hash_is_valid() or strategy.status not in {
        StrategyStatus.FROZEN,
        StrategyStatus.PAPER_TRADING,
        StrategyStatus.ACTIVE,
        StrategyStatus.WATCH,
    }:
        raise DataQualityError("strategy is not valid and frozen")
    if not _number(nav) or nav <= 0:
        raise DataQualityError("NAV must be finite and positive")
    position_map = _positions(positions)
    if "symbol" not in panel:
        raise DataQualityError("panel has no symbols")
    members = tuple(sorted(panel["symbol"].unique()))
    report = check_quality(panel, members, session=session)
    _quality_gate(report)
    clean, _ = clean_panel(panel, session=session)
    healthy = {symbol for symbol, reason in report.exclusions.items() if reason is None}
    clean = clean.loc[clean["symbol"].isin(healthy)].sort_values(["symbol", "date"])
    clean = clean.reset_index(drop=True)
    template = strategy_template(strategy)
    try:
        scores = SignalCompiler().compile(jsonable(strategy.signal_dsl))(clean)
    except (ValueError, TypeError, KeyError) as exc:
        raise DataQualityError(f"signal evaluation failed: {exc}") from exc
    previous = sessions_before(session, 1)[-1]
    latest = clean.loc[clean["date"] == previous].copy()
    latest["signal"] = scores.loc[latest.index]
    signals = latest.set_index("symbol")["signal"]
    weights = equal_weight_targets(signals, template)
    prices = latest.set_index("symbol")["close"]
    selected = [
        (symbol, side)
        for side, names in (
            (OrderSide.BUY, sorted(weights[weights > 0].index, key=lambda s: (-signals[s], s))),
            (OrderSide.SELL, sorted(weights[weights < 0].index, key=lambda s: (signals[s], s))),
        )
        for symbol in names
    ]
    # Fail closed: a book must still carry at least one finite selected candidate.
    if not selected:
        raise DataQualityError("no finite selected signals")
    chosen = {symbol for symbol, _ in selected}
    marks = {position.symbol: position.market_price for position in positions}
    rows = []
    for symbol, side in selected:
        current = position_map.get(symbol, 0.0)
        shares = target_shares(float(weights[symbol]), nav, float(prices[symbol]))
        if shares == 0 and current != 0:
            # A held name whose target truncates to flat is a flatten, so its side must close.
            side = _closing_side(current)
        rows.append(
            (
                symbol,
                side,
                shares,
                current,
                float(signals[symbol]),
                float(prices[symbol]),
            )
        )
    # Holdings outside the selection are flattened explicitly: zero target, closing side.
    # This includes names that fell outside the quantiles and names missing from the panel.
    for symbol in sorted(s for s, qty in position_map.items() if qty != 0 and s not in chosen):
        current = position_map[symbol]
        signal = float(signals[symbol]) if symbol in signals.index else math.nan
        # Candidate signals are never zero-filled into selection; exit-only targets whose
        # signal is absent or non-finite carry the inert placeholder (see EXIT_ONLY_SIGNAL).
        if not math.isfinite(signal):
            signal = EXIT_ONLY_SIGNAL
        price = float(prices[symbol]) if symbol in prices.index else marks[symbol]
        rows.append((symbol, _closing_side(current), 0.0, current, signal, price))
    targets = [
        SignalTarget(
            symbol=symbol,
            side=side,
            rank=rank,
            signal_value=signal_value,
            target_qty=shares,
            current_qty=current,
            reference_price=price,
        )
        for rank, (symbol, side, shares, current, signal_value, price) in enumerate(rows, 1)
    ]
    return SignalBook(
        targets=tuple(targets),
        scope=tuple(sorted(target.symbol for target in targets)),
        rebalance_due=_rebalance_due(session, template.rebalance),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketDataInputs:
    membership_file: Path
    overrides_file: Path
    settings: Settings

    def resolve(self, session: date) -> tuple[tuple[str, ...], dict]:
        try:
            membership = Path(self.membership_file)
            overrides = Path(self.overrides_file)
            universe = load_membership_csv(membership)
            members = apply_membership_overrides(
                universe.members_on(session), load_overrides_csv(overrides), session
            )
            binding = {
                "version": 1,
                "session": session.isoformat(),
                "members": list(members),
                "membership_sha256": hashlib.sha256(membership.read_bytes()).hexdigest(),
                "universe_hash": universe.content_hash,
                "overrides_sha256": hashlib.sha256(overrides.read_bytes()).hexdigest(),
                "settings": _prepared_settings(self.settings),
                "history_sessions": 35,
            }
        except (OSError, ValueError, TypeError) as exc:
            raise DataQualityError(f"cannot resolve market data inputs: {exc}") from exc
        return members, binding


def _prepared_settings(settings: Settings) -> dict:
    """Settings bound into prepared data; the rebalance calendar does not affect prep.

    ``forced_rebalance_sessions`` only changes the planner's day mode, so an owner can
    force a rebalance after the morning prep without invalidating it (and the binding
    stays byte-identical to data prepared before the key existed).
    """

    data = asdict(settings)
    data["execution"].pop("forced_rebalance_sessions", None)
    return data


def _report_data(report: QualityReport) -> dict:
    return {
        "report_date": report.report_date.isoformat(),
        "exclusions": dict(report.exclusions),
        "last_valid_bar": report.data_as_of.isoformat() if report.data_as_of else None,
        "whole_book_ok": report.whole_book_ok,
        "failed_count": report.failed_count,
        "total_members": report.total_members,
        "stale_names": sorted(report.stale_names),
        "dropped_rows_evidence": report.dropped_rows_evidence,
    }


def _read_report(raw: dict) -> QualityReport:
    return QualityReport(
        **{
            **raw,
            "report_date": date.fromisoformat(raw["report_date"]),
            "last_valid_bar": datetime.fromisoformat(raw["last_valid_bar"])
            if raw["last_valid_bar"]
            else None,
        }
    )


def _caps_data(result: YahooMarketCapResult) -> dict:
    return {
        "market_caps": dict(result.market_caps),
        "us_listed": sorted(result.us_listed),
        "retrieved_at": result.retrieved_at.isoformat(),
        "source": result.source,
    }


def _read_caps(raw: dict) -> YahooMarketCapResult:
    return YahooMarketCapResult(
        market_caps=raw["market_caps"],
        us_listed=frozenset(raw["us_listed"]),
        retrieved_at=datetime.fromisoformat(raw["retrieved_at"]),
        source=raw["source"],
    )


class PreparedDataStore:
    def __init__(self, root: Path | str) -> None:
        self.path = Path(root) / "market-data.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS prepared "
                "(session TEXT PRIMARY KEY, attempt TEXT, payload TEXT, sha256 TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS caps "
                "(binding TEXT PRIMARY KEY, payload TEXT, sha256 TEXT)"
            )

    def begin(self, session: date) -> str:
        attempt = uuid4().hex
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO prepared VALUES (?,?,NULL,NULL)",
                (session.isoformat(), attempt),
            )
        return attempt

    def save(self, session: date, attempt: str, payload: dict) -> None:
        text = canonical_json(payload)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            result = conn.execute(
                "UPDATE prepared SET payload=?, sha256=? WHERE session=? AND attempt=?",
                (text, content_hash(payload), session.isoformat(), attempt),
            )
            if result.rowcount != 1:
                raise DataQualityError("preparation superseded by another attempt")

    @staticmethod
    def _checked(row) -> dict:
        if row is None or row[0] is None:
            raise DataQualityError("no completed preparation for this session")
        try:
            raw = json.loads(row[0])
            if not isinstance(raw, dict) or content_hash(raw) != row[1]:
                raise ValueError("hash mismatch")
            return raw
        except (ValueError, TypeError) as exc:
            raise DataQualityError("corrupt prepared data") from exc

    def load(self, session: date) -> dict:
        with closing(sqlite3.connect(self.path)) as conn, conn:
            row = conn.execute(
                "SELECT payload,sha256 FROM prepared WHERE session=?", (session.isoformat(),)
            ).fetchone()
        return self._checked(row)

    def caps(self, binding: dict) -> YahooMarketCapResult | None:
        with closing(sqlite3.connect(self.path)) as conn, conn:
            row = conn.execute(
                "SELECT payload,sha256 FROM caps WHERE binding=?", (content_hash(binding),)
            ).fetchone()
        return _read_caps(self._checked(row)) if row else None

    def save_caps(self, binding: dict, result: YahooMarketCapResult) -> None:
        raw = _caps_data(result)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(
                "INSERT INTO caps VALUES (?,?,?)",
                (content_hash(binding), canonical_json(raw), content_hash(raw)),
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparationResult:
    report: QualityReport
    report_sha256: str
    excluded: dict[str, str]
    eligible: tuple[str, ...]
    fetched_bars: int
    duration_seconds: float
    error: str | None

    @property
    def data_as_of(self) -> datetime | None:
        return self.report.data_as_of

    @property
    def data_quality_ok(self) -> bool:
        return self.report.whole_book_ok and not self.report.stale_names and self.error is None

    def summary(self) -> dict:
        return {
            "session": self.report.report_date.isoformat(),
            "data_as_of": self.data_as_of.isoformat() if self.data_as_of else None,
            "data_quality_ok": self.data_quality_ok,
            "total_members": self.report.total_members,
            "fetched_bars": self.fetched_bars,
            "excluded": self.excluded,
            "eligible_count": len(self.eligible),
            "duration_seconds": self.duration_seconds,
            "report_sha256": self.report_sha256,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketDataJob:
    source: BarSource
    cache: BarCache
    market_cap_source: MarketCapSource
    prepared: PreparedDataStore
    inputs: MarketDataInputs
    clock: Callable[[], datetime] = _now

    def prepare(self, session: date) -> PreparationResult:
        started = time.monotonic()
        attempt = self.prepared.begin(session)
        members, binding = self.inputs.resolve(session)
        days = sessions_before(session, 35)
        missing = self.cache.get_missing(members, days)
        raw_bars, fetch_errors, fetched = [], {}, 0
        for symbol in members:
            cached = self.cache.get_all((symbol,), days)
            incoming = ()
            if missing[symbol]:
                try:
                    incoming = self.source.fetch(symbol, tuple(missing[symbol]))
                    if any(
                        bar.symbol != symbol or bar.et_date not in missing[symbol]
                        for bar in incoming
                    ):
                        raise BarFetchError("source returned unrequested bar")
                    fetched += len(incoming)
                except BarFetchError as exc:
                    fetch_errors[symbol] = f"fetch_error: {exc}"
                    incoming = ()
            raw_bars.extend((*cached, *incoming))
            keys = [(bar.symbol, bar.et_date) for bar in incoming]
            # Never let rejected raw evidence disappear into an apparently healthy cache.
            if len(set(keys)) == len(keys) and all(bar_is_valid(bar) for bar in incoming):
                self.cache.put(incoming)
        panel = assemble_panel(tuple(raw_bars))
        report = check_quality(panel, members, session=session)
        if fetch_errors:
            exclusions = {**report.exclusions, **fetch_errors}
            failed = sum(reason is not None for reason in exclusions.values())
            report = replace(
                report,
                exclusions=exclusions,
                failed_count=failed,
                whole_book_ok=bool(members) and failed * 100 <= len(members) * 5,
            )
        clean, _ = clean_panel(panel, session=session)
        healthy = tuple(s for s, reason in report.exclusions.items() if reason is None)
        clean = clean.loc[clean["symbol"].isin(healthy)].reset_index(drop=True)
        previous = days[-1]
        prices = dict(
            zip(
                clean.loc[clean["date"] == previous, "symbol"],
                clean.loc[clean["date"] == previous, "close"],
                strict=True,
            )
        )
        excluded = {s: reason for s, reason in report.exclusions.items() if reason is not None}
        caps, eligible, error = None, (), None
        try:
            caps = self.prepared.caps(binding)
            if caps is None:
                caps = self.market_cap_source.market_caps_and_listings(members, session)
                self._validate_caps(caps, session)
                self.prepared.save_caps(binding, caps)
            self._validate_caps(caps, session)
            selection = filter_eligible(
                tuple(s for s in healthy if not _class_share(s)),
                prices,
                caps.market_caps,
                caps.us_listed,
                self.inputs.settings.risk.min_price,
                self.inputs.settings.risk.min_market_cap,
            )
            eligible = tuple(sorted(selection.eligible))
            for field in (
                "excluded_missing_price",
                "excluded_missing_cap",
                "excluded_non_us",
                "excluded_low_price",
                "excluded_low_cap",
            ):
                for symbol in sorted(getattr(selection, field)):
                    excluded[symbol] = ";".join(filter(None, (excluded.get(symbol), field)))
        except (MarketCapFetchError, DataQualityError, ValueError) as exc:
            error = str(exc)
            for symbol in healthy:
                excluded[symbol] = "market_cap_unavailable"
        for symbol in healthy:
            if _class_share(symbol):
                excluded[symbol] = "class_share_unsupported"
        try:
            _quality_gate(report)
            _freshness(report, self.clock(), session)
        except CycleStop as exc:
            error = str(exc) if error is None else f"{error}; {exc}"
        report_raw = _report_data(report)
        payload = {
            "binding": binding,
            "report": report_raw,
            "report_sha256": content_hash(report_raw),
            "panel": json.loads(clean.to_json(orient="records", date_format="iso", date_unit="us")),
            "caps": _caps_data(caps) if caps else None,
            "eligible": list(eligible),
            "excluded": excluded,
            "prepared_at": self.clock().isoformat(),
            "error": error,
        }
        self.prepared.save(session, attempt, payload)
        return PreparationResult(
            report=report,
            report_sha256=content_hash(report_raw),
            excluded=excluded,
            eligible=eligible,
            fetched_bars=fetched,
            duration_seconds=time.monotonic() - started,
            error=error,
        )

    def _validate_caps(self, caps: YahooMarketCapResult, session: date) -> None:
        now = self.clock()
        if not _aware(now) or caps.retrieved_at.astimezone(ET).date() != session:
            raise MarketCapFetchError("market caps do not belong to requested ET session")
        if caps.retrieved_at > now:
            raise MarketCapFetchError("market cap retrieval is in the future")


def _class_share(symbol: str) -> bool:
    # Class shares (US.BRK.B): the broker order format is unverified, so they stay
    # out of the tradable universe. A malformed prepared name is a data-quality
    # failure, not a pass.
    try:
        return CanonicalSymbol.parse(symbol).is_class_share
    except SymbolNormalizationError as exc:
        raise DataQualityError(f"prepared symbol is not a canonical ticker: {symbol!r}") from exc


def _prefixed(symbol: str) -> str:
    return CanonicalSymbol.parse(symbol).broker


def _bare_book(book: SignalBook) -> SignalBook:
    """The signal book in the canonical bare tickers the broker, planner and ledger use."""

    return replace(
        book,
        targets=tuple(
            replace(t, symbol=CanonicalSymbol.parse(t.symbol).bare) for t in book.targets
        ),
        scope=tuple(CanonicalSymbol.parse(s).bare for s in book.scope),
    )


class LiveSignalBookBuilder:
    def __init__(
        self,
        *,
        prepared: PreparedDataStore,
        inputs: MarketDataInputs,
        store: ArtifactStore,
        strategy_loader: LiveStrategyLoader,
        frozen_file: Path | str,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.prepared = prepared
        self.inputs = inputs
        self.store = store
        self.strategy_loader = strategy_loader
        self.frozen_file = frozen_file
        self.clock = clock

    def build(
        self, *, run: RunStamp, positions: tuple[BrokerPosition, ...], cash: float
    ) -> SignalBook:
        strategy = self.strategy_loader.load(run=run, frozen_file=self.frozen_file)
        _, binding = self.inputs.resolve(run.cycle_date)
        raw = self.prepared.load(run.cycle_date)
        try:
            # Compare canonical JSON: a stored binding round-trips tuples as lists.
            if (
                content_hash(raw["binding"]) != content_hash(binding)
                or content_hash(raw["report"]) != raw["report_sha256"]
            ):
                raise DataQualityError("preparation input or report hash mismatch")
            report = _read_report(raw["report"])
            _quality_gate(report)
            _freshness(report, self.clock(), run.cycle_date)
            if raw["error"] is not None:
                raise DataQualityError(raw["error"])
            prepared_at = datetime.fromisoformat(raw["prepared_at"])
            if not _aware(prepared_at) or prepared_at > self.clock():
                raise DataQualityError("invalid preparation timestamp")
            caps = _read_caps(raw["caps"])
            if caps.retrieved_at.astimezone(ET).date() != run.cycle_date:
                raise DataQualityError("market cap session mismatch")
            if caps.retrieved_at > prepared_at:
                raise DataQualityError("market cap retrieval follows preparation")
            panel = pd.DataFrame(raw["panel"])
            panel["date"] = pd.to_datetime(panel["date"]).dt.date
            healthy = tuple(s for s, reason in report.exclusions.items() if reason is None)
            verified = check_quality(panel, healthy, session=run.cycle_date)
            if verified.failed_count or verified.data_as_of != report.data_as_of:
                raise DataQualityError("prepared panel disagrees with quality report")
            latest = panel.loc[panel["date"] == sessions_before(run.cycle_date, 1)[-1]]
            eligibility = filter_eligible(
                tuple(s for s in healthy if not _class_share(s)),
                dict(zip(latest["symbol"], latest["close"], strict=True)),
                caps.market_caps,
                caps.us_listed,
                self.inputs.settings.risk.min_price,
                self.inputs.settings.risk.min_market_cap,
            )
            if sorted(eligibility.eligible) != raw["eligible"]:
                raise DataQualityError("prepared eligibility mismatch")
            _positions(positions)
            if not _number(cash):
                raise DataQualityError("invalid broker cash")
            nav = cash + sum(p.quantity * p.market_price for p in positions)
            # Market data names symbols "US.X"; the broker, planner, gate and ledger use the
            # bare ticker. Convert at this boundary in both directions.
            canonical = tuple(replace(p, symbol=_prefixed(p.symbol)) for p in positions)
            book = _bare_book(
                build_signal_book(
                    strategy,
                    panel.loc[panel.symbol.isin(eligibility.eligible)],
                    canonical,
                    nav,
                    run.cycle_date,
                )
            )
        except CycleStop:
            raise
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            raise DataQualityError(f"invalid prepared input: {exc}") from exc
        previous_books = [
            row
            for row in self.store.rows()
            if row["artifact_type"] == ArtifactType.SIGNAL_BOOK.value
            and row["strategy_hash"] == run.strategy_hash
            and row["cycle_date"] <= run.cycle_date.isoformat()
        ]
        same_run = next((row for row in previous_books if row["run_id"] == run.run_id), None)
        if same_run:
            artifact = self.store.get(same_run["artifact_id"])
            prior = record_from_json(artifact.payload, ArtifactType.SIGNAL_BOOK)
            return replace(book, rebalance_due=prior.rebalance_due)
        for row in previous_books:
            self.store.get(row["artifact_id"])
        forced_sessions = self.inputs.settings.execution.forced_rebalance_sessions
        forced = run.cycle_date.isoformat() in forced_sessions
        return replace(book, rebalance_due=book.rebalance_due or not previous_books or forced)
