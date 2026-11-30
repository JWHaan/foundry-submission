"""Live runtime controls (module 05): the cycle's ``RuntimeControls`` over real state.

Everything here is read from durable sources the cycle already trusts:

- the frozen strategy file plus a small lifecycle state file (``strategy_state.json``,
  written by ``tools/freeze_competition.py`` and by every ``save_strategy``);
- the prepared market data for the ET session (module 01's ``PreparedDataStore``);
- broker truth (``BrokerReader``: positions and economic cash, from one observation);
- Moomoo quote snapshots through the read-only MCP session;
- the persisted submission limiter, for orders already sent this ET session.

Freshness: the cycle's minute-based guard is given the time the data was *prepared*
(each morning), not the last bar's close. The signal builder separately enforces the
trading-calendar check that the bars belong to the previous session, so a Monday cycle
is not called stale merely because Friday's close is 63 hours old.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from foundry.artifacts.records import OrderPlan
from foundry.broker.reader import ToolSession
from foundry.core.config import Settings
from foundry.core.enums import StrategyStatus
from foundry.domain.risk import RiskContext
from foundry.domain.strategy import FrozenStrategy, StrategyTransition
from foundry.domain.symbol import CanonicalSymbol, SymbolNormalizationError
from foundry.ops.interfaces import BrokerReader, CycleChecks, SnapshotBrokerReader
from foundry.ops.pricing import Quote
from foundry.ops.schedule import COMPETITION_SESSIONS, ET
from foundry.strategy.importer import load_signalfoundry_export

SNAPSHOT_TOOL = "quote_market_snapshot"
SNAPSHOT_BATCH = 400
#: Liquid probe used to date the quote feed for the cycle's quote-age guard.
QUOTE_PROBE = "SPY"
#: Below this current gross exposure the book is still being built from cash, so the
#: per-cycle turnover cap does not apply (``RiskContext.deployment_phase``).
DEPLOYMENT_GROSS = 0.5
#: Margin the broker holds against the market value of a short position. ``broker.cash()``
#: is economic cash and includes short-sale proceeds; the spendable balance excludes those
#: proceeds and this margin.
SHORT_MARGIN_RATE = 0.6


class RuntimeStateError(RuntimeError):
    pass


#: Broker and quote-probe reads are reused for this long. During S7 every confirmation
#: re-runs the safety checks and the risk context; ~85 placements would otherwise far
#: exceed Moomoo's ~30 calls/minute and fail mid-build.
READ_TTL_S = 15.0


@dataclass(frozen=True, slots=True)
class _Bundle:
    """Positions, cash and (when read) one session's orders from a single refresh."""

    read_at: float
    positions: Any
    cash: float
    session: date | None
    orders: Any


class BrokerSnapshot:
    """One coherent broker observation, served as a fixed ``BrokerReader``.

    Positions, cash and orders all come from the same refresh and never change, so a
    consumer holding a snapshot cannot combine reads from different refreshes.
    """

    def __init__(self, bundle: _Bundle, account: Callable[[], Any]) -> None:
        self._bundle = bundle
        self._account = account

    def account(self) -> Any:
        return self._account()

    def positions(self) -> Any:
        return self._bundle.positions

    def cash(self) -> float:
        return self._bundle.cash

    def orders(self, session: date) -> Any:
        if self._bundle.orders is None or session != self._bundle.session:
            raise RuntimeStateError("broker snapshot holds no orders for that session")
        return self._bundle.orders


class CachedBrokerReader:
    """``BrokerReader`` that reuses one coherent observation for ``ttl`` seconds.

    Positions, cash and the session's orders are always re-read together, in one refresh,
    and replaced together; a failed refresh leaves the previous observation in place.
    ``snapshot`` pins one observation for a consumer that combines several reads. The
    plain reader methods serve the current observation and, once ``orders`` has named
    the session, refresh all three together. The account is identity, not state, and is
    reused on its own timer.
    """

    def __init__(
        self,
        inner: BrokerReader,
        *,
        ttl: float = READ_TTL_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._ttl = ttl
        self._monotonic = monotonic
        self._account: tuple[float, Any] | None = None
        self._bundle: _Bundle | None = None
        self._session: date | None = None

    def _refresh(self, session: date | None) -> _Bundle:
        read_at = self._monotonic()
        positions = self._inner.positions()
        orders = self._inner.orders(session) if session is not None else None
        cash = float(self._inner.cash())
        self._bundle = _Bundle(read_at, positions, cash, session, orders)
        return self._bundle

    def _current(self, session: date | None, *, fresh: bool = False) -> _Bundle:
        """The observation to serve; ``session`` is None when orders are not needed."""

        bundle = self._bundle
        if (
            not fresh
            and bundle is not None
            and self._monotonic() - bundle.read_at < self._ttl
            and (session is None or (bundle.orders is not None and bundle.session == session))
        ):
            return bundle
        return self._refresh(session)

    def snapshot(
        self, session: date, *, orders: bool = True, fresh: bool = False
    ) -> BrokerSnapshot:
        """Pin one observation. Without ``orders`` a refresh skips the order history."""

        if orders:
            self._session = session
        return BrokerSnapshot(self._current(session if orders else None, fresh=fresh), self.account)

    def account(self) -> Any:
        now = self._monotonic()
        hit = self._account
        if hit is not None and now - hit[0] < self._ttl:
            return hit[1]
        value = self._inner.account()
        self._account = (now, value)
        return value

    def _plain(self) -> _Bundle:
        bundle = self._bundle
        if bundle is not None and self._monotonic() - bundle.read_at < self._ttl:
            return bundle
        return self._refresh(self._session)

    def positions(self) -> Any:
        return self._plain().positions

    def cash(self) -> float:
        return self._plain().cash

    def orders(self, session: date) -> Any:
        self._session = session
        return self._current(session).orders


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


class LiveRuntimeControls:
    def __init__(
        self,
        *,
        repo: Path,
        state_path: Path,
        prepared: Any,
        broker: BrokerReader,
        quotes_session: ToolSession,
        limiter: Any,
        settings: Settings,
        clock: Callable[[], datetime],
        budget_ok: Callable[[], bool] = lambda: True,
    ) -> None:
        self.repo = repo
        self.state_path = state_path
        self.prepared = prepared
        self.broker = broker
        self.quotes_session = quotes_session
        self.limiter = limiter
        self.settings = settings
        self.clock = clock
        self.budget_ok = budget_ok
        self._probe: tuple[float, datetime] | None = None

    # ------------------------------------------------------------ strategy

    def _state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeStateError(f"strategy state unreadable: {exc}") from exc
        for key in ("frozen_file", "strategy_id", "strategy_hash", "status", "transitions"):
            if key not in state:
                raise RuntimeStateError(f"strategy state missing {key!r}")
        return state

    def strategy(self) -> FrozenStrategy:
        state = self._state()
        strategy = load_signalfoundry_export(self.repo / state["frozen_file"])
        if (
            strategy.strategy_hash != state["strategy_hash"]
            or strategy.strategy_id != state["strategy_id"]
        ):
            raise RuntimeStateError("strategy state does not match the frozen file")
        return strategy.with_status(StrategyStatus(state["status"]))

    def save_strategy(self, strategy: FrozenStrategy, transition: StrategyTransition) -> None:
        state = self._state()
        if strategy.strategy_hash != state["strategy_hash"]:
            raise RuntimeStateError("cannot save a different strategy")
        if transition.to_status is not strategy.status:
            raise RuntimeStateError("transition target disagrees with the strategy status")
        state["status"] = strategy.status.value
        state["transitions"].append(
            {
                k: (v.isoformat() if isinstance(v, datetime) else str(v))
                for k, v in asdict(transition).items()
            }
        )
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    # ------------------------------------------------------------ data and quotes

    def _session(self) -> date:
        return _aware(self.clock()).astimezone(ET).date()

    def _prepared(self) -> dict[str, Any] | None:
        try:
            return dict(self.prepared.load(self._session()))
        except Exception:  # missing or corrupt preparation is a data-quality stop
            return None

    def _snapshots(self, symbols: tuple[str, ...]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for start in range(0, len(symbols), SNAPSHOT_BATCH):
            batch = symbols[start : start + SNAPSHOT_BATCH]
            body = self.quotes_session.call(
                SNAPSHOT_TOOL,
                {"code_list": [CanonicalSymbol.parse(s).broker for s in batch]},
            )
            if body.get("ret_code") != 0:
                raise RuntimeStateError(f"quote snapshot failed: {body.get('ret_msg')}")
            rows.extend(body["data"]["snapshot_list"])
        return rows

    def market_snapshot(
        self, symbols: tuple[str, ...], *, extra_codes: tuple[str, ...] = ()
    ) -> list[dict[str, Any]]:
        """Raw snapshot rows for seat context (``foundry.ops.market_facts``).

        ``symbols`` are canonical tickers; ``extra_codes`` are broker codes passed as
        is, for instruments that are not tickers (``US..VIX``). Context only: callers
        must treat a failure here as "facts unavailable", never as a stop.
        """

        codes = [CanonicalSymbol.parse(s).broker for s in sorted(set(symbols))]
        codes += [c for c in extra_codes if c not in codes]
        rows: list[dict[str, Any]] = []
        for start in range(0, len(codes), SNAPSHOT_BATCH):
            body = self.quotes_session.call(
                SNAPSHOT_TOOL, {"code_list": codes[start : start + SNAPSHOT_BATCH]}
            )
            if body.get("ret_code") != 0:
                raise RuntimeStateError(f"quote snapshot failed: {body.get('ret_msg')}")
            rows.extend(body["data"]["snapshot_list"])
        return rows

    def quotes(self, symbols: tuple[str, ...]) -> Mapping[str, Quote]:
        out: dict[str, Quote] = {}
        for row in self._snapshots(tuple(sorted(set(symbols)))):
            try:
                symbol = CanonicalSymbol.parse(str(row["code"])).bare
            except SymbolNormalizationError:
                continue  # an unparseable code cannot be priced; it withholds as no_quote
            try:
                bid, ask = float(row.get("bid_price") or 0), float(row.get("ask_price") or 0)
                as_of = datetime.fromtimestamp(int(row["update_time"]) / 1000, UTC)
            except (TypeError, ValueError, KeyError, OverflowError):
                continue  # a malformed row withholds its orders as no_quote downstream
            if bid <= 0 or ask <= 0 or row.get("suspension"):
                continue  # no usable quote: pricing withholds it as no_quote
            out[symbol] = Quote(symbol=symbol, bid=bid, ask=ask, as_of=as_of)
        return out

    def checks(self) -> CycleChecks:
        now = _aware(self.clock())
        raw = self._prepared()
        quality = raw is not None and raw.get("error") is None
        stale = now - timedelta(days=30)  # absent or invalid: stale, never fresh by default
        prepared_at = stale
        if raw is not None and raw.get("prepared_at"):
            try:
                parsed = datetime.fromisoformat(raw["prepared_at"])
                prepared_at = _aware(parsed)
            except (TypeError, ValueError):
                quality = False
        quotes_as_of = now - timedelta(days=30)
        cached = self._probe
        if cached is not None and time.monotonic() - cached[0] < READ_TTL_S:
            quotes_as_of = cached[1]
        else:
            try:
                (probe,) = self._snapshots((QUOTE_PROBE,))
                quotes_as_of = datetime.fromtimestamp(int(probe["update_time"]) / 1000, UTC)
                self._probe = (time.monotonic(), quotes_as_of)
            except Exception:
                pass
        return CycleChecks(
            data_as_of=min(prepared_at, now),
            quotes_as_of=min(quotes_as_of, now),
            data_quality_ok=quality,
            budget_ok=self.budget_ok(),
        )

    # ------------------------------------------------------------ risk context

    def risk_context(
        self,
        plan: OrderPlan,
        *,
        claimed: frozenset[str] = frozenset(),
        deployment_phase: bool | None = None,
    ) -> RiskContext:
        """Project the plan onto broker truth.

        ``claimed`` are intents already durably claimed for submission: their cash effect
        is in the broker read (or will be), so the forward-looking buy and short notionals
        cover only the remaining intents. ``deployment_phase`` is the value decided at
        planning time; None derives it from the current positions.
        """

        now = _aware(self.clock())
        session = now.astimezone(ET).date()
        raw = self._prepared()
        if raw is None or raw.get("error") is not None:
            raise RuntimeStateError("no usable prepared data for this session")
        caps = raw.get("caps")
        if caps is None:
            raise RuntimeStateError("prepared data has no market caps")
        # Prepared data names symbols in the canonical ``US.`` wire form; plans and
        # positions use bare tickers. Class shares (BRK.B, BF.B) stay out of the
        # tradable universe until Moomoo's order format for them is verified: the
        # RiskEngine blocks them. Malformed prepared names are never admitted.
        eligible: set[str] = set()
        for name in raw.get("eligible") or ():
            try:
                symbol = CanonicalSymbol.parse(name)
            except SymbolNormalizationError:
                continue
            if symbol.broker == name and not symbol.is_class_share:
                eligible.add(symbol.bare)
        market_caps: dict[str, float] = {}
        listed: set[str] = set()
        for name, value in dict(caps["market_caps"]).items():
            try:
                market_caps[CanonicalSymbol.parse(name).bare] = float(value)
            except SymbolNormalizationError:
                continue
        for name in caps["us_listed"]:
            try:
                listed.add(CanonicalSymbol.parse(name).bare)
            except SymbolNormalizationError:
                continue
        us_listed = frozenset(listed)
        broker = self.broker
        if isinstance(broker, SnapshotBrokerReader):
            broker = broker.snapshot(session, orders=False)
        positions = broker.positions()
        cash = float(broker.cash())
        marks = {p.symbol: p.market_price for p in positions}
        quantities = {p.symbol: p.quantity for p in positions}
        prices = dict(marks)
        for intent in plan.intents:
            quantities[intent.symbol] = intent.target_qty
            prices[intent.symbol] = intent.reference_price
        pv = cash + sum(p.quantity * p.market_price for p in positions)
        if pv <= 0:
            raise RuntimeStateError("non-positive portfolio value")
        notionals = {s: q * prices[s] for s, q in quantities.items()}
        current_gross = sum(abs(p.quantity * p.market_price) for p in positions) / pv
        if deployment_phase is None:
            deployment_phase = current_gross < DEPLOYMENT_GROSS
        # No proceeds of planned sells are counted: buys + margin on new shorts must fit
        # in what the broker would let the account spend now.
        held_short = sum(abs(p.quantity * p.market_price) for p in positions if p.quantity < 0)
        spendable = max(cash - (1 + SHORT_MARGIN_RATE) * held_short, 0.0)
        remaining = [i for i in plan.intents if i.intent_id not in claimed and not i.is_reduce_only]
        buys = sum(i.delta_qty * i.reference_price for i in remaining if i.delta_qty > 0)
        shorts = sum(-i.delta_qty * i.reference_price for i in remaining if i.delta_qty < 0)
        close = COMPETITION_SESSIONS.get(session)
        # Only positions the broker actually reports widen the universe (so they can be
        # exited). Planned symbols must not: ``quantities`` already includes every intent,
        # which would let an ineligible name such as a dotted class share pass the check.
        held = frozenset(p.symbol for p in positions if p.quantity != 0)
        return RiskContext(
            strategy_status=self.strategy().status,
            is_paper_environment=True,
            data_is_fresh=raw.get("error") is None,
            market_session_valid=close is not None and now.astimezone(ET).time() < close,
            universe=frozenset(eligible) | held,
            portfolio_value=pv,
            projected_position_notionals=notionals,
            projected_gross_exposure=sum(abs(n) for n in notionals.values()) / pv,
            projected_net_exposure=sum(notionals.values()) / pv,
            cycle_turnover=sum(abs(i.delta_qty) * i.reference_price for i in plan.intents) / pv,
            available_buying_power=spendable,
            projected_buy_notional=buys,
            projected_position_count=sum(1 for q in quantities.values() if q != 0),
            orders_submitted_today=int(self.limiter.count(session)),
            market_caps=market_caps,
            us_listed_symbols=us_listed,
            available_short_buying_power=max(spendable - buys, 0.0) / SHORT_MARGIN_RATE,
            projected_short_notional=shorts,
            deployment_phase=deployment_phase,
        )


__all__ = [
    "READ_TTL_S",
    "SHORT_MARGIN_RATE",
    "BrokerSnapshot",
    "CachedBrokerReader",
    "LiveRuntimeControls",
    "RuntimeStateError",
]
