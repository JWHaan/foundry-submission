"""Offline tests for the live runtime controls (module 05). No network, broker or MCP calls."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts.records import OrderPlan, PlanApplied
from foundry.core.config import Settings
from foundry.core.enums import OrderSide, StrategyStatus
from foundry.domain.order import BrokerPosition, OrderIntent
from foundry.domain.strategy import StrategyStateMachine
from foundry.ops.runtime import LiveRuntimeControls, RuntimeStateError

REPO = Path(__file__).parents[2]
ET = ZoneInfo("America/New_York")
SESSION = date(2026, 11, 20)
NOW = datetime(2026, 11, 20, 7, 30, tzinfo=ET)
PREPARED_AT = datetime(2026, 11, 20, 6, 0, tzinfo=ET)
#: 07:29:30 ET expressed in UTC; Moomoo update_time is epoch milliseconds.
UPDATE = datetime(2026, 11, 20, 12, 29, 30, tzinfo=UTC)


# ------------------------------------------------------------------ fixtures


def frozen_ids() -> dict[str, str]:
    """Identity of the synthetic demo strategy under strategies/."""

    paths = sorted((REPO / "strategies").glob("competition_*.json"))
    assert paths, "no frozen competition strategy in strategies/"
    path = paths[-1]
    export = json.loads(path.read_text(encoding="utf-8"))
    return {
        "frozen_file": path.relative_to(REPO).as_posix(),
        "strategy_id": export["strategy_id"],
        "strategy_hash": export["strategy_hash"],
    }


def default_state(status: str = "ACTIVE", transitions: list[Any] | None = None) -> dict[str, Any]:
    return {**frozen_ids(), "status": status, "transitions": list(transitions or [])}


class FakePrepared:
    """Stands in for PreparedDataStore: ``load(session)`` returns a record or raises."""

    def __init__(self, record: Any = None, error: Exception | None = None) -> None:
        self.record = record
        self.error = error
        self.sessions: list[date] = []

    def load(self, session: date) -> Any:
        self.sessions.append(session)
        if self.error is not None:
            raise self.error
        return self.record


def prepared_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "error": None,
        "prepared_at": PREPARED_AT.isoformat(),
        # Real prepared data names symbols "US.X"; runtime converts to bare tickers and
        # keeps dotted class shares (BRK.B) out of the tradable universe.
        "eligible": ["US.NEWCO", "US.ZZZ", "US.BRK.B"],
        "caps": {
            "market_caps": {
                "US.NEWCO": 2e9,
                "US.LONGCO": 5e9,
                "US.SHORTCO": 1e9,
                "US.ZZZ": 8e8,
            },
            "us_listed": ["US.NEWCO", "US.LONGCO", "US.SHORTCO", "US.ZZZ"],
            "retrieved_at": "2026-11-20T05:00:00+00:00",
            "source": "x",
        },
    }
    record.update(overrides)
    return record


class FakeBroker:
    """BrokerReader subset: positions and cash only. Any other call is a test failure."""

    def __init__(self, positions: tuple[BrokerPosition, ...] = (), cash: float = 10_000.0) -> None:
        self._positions = positions
        self._cash = cash
        self.calls: list[str] = []

    def positions(self) -> tuple[BrokerPosition, ...]:
        self.calls.append("positions")
        return self._positions

    def cash(self) -> float:
        self.calls.append("cash")
        return self._cash

    def orders(self, session: date) -> Any:
        raise AssertionError("runtime controls must not read broker orders")

    def account(self) -> Any:
        raise AssertionError("runtime controls must not read the account")


def quote_row(
    symbol: str,
    *,
    bid: float = 10.0,
    ask: float = 10.02,
    suspension: bool = False,
    update: datetime = UPDATE,
) -> dict[str, Any]:
    return {
        "code": f"US.{symbol}",
        "bid_price": bid,
        "ask_price": ask,
        "update_time": int(update.timestamp()) * 1000,
        "suspension": suspension,
    }


class FakeQuotes:
    """Read-only MCP session. Serves rows for codes in ``universe`` and records each call."""

    def __init__(self, universe: dict[str, dict[str, Any]] | None = None, ret_code: int = 0):
        self.universe = universe or {}
        self.ret_code = ret_code
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, args))
        if self.ret_code != 0:
            return {"ret_code": self.ret_code, "ret_msg": "snapshot refused"}
        rows = [self.universe[c] for c in args["code_list"] if c in self.universe]
        return {"ret_code": 0, "data": {"snapshot_list": rows}}


class FakeLimiter:
    def __init__(self, count: int) -> None:
        self._count = count
        self.sessions: list[date] = []

    def count(self, session: date) -> int:
        self.sessions.append(session)
        return self._count


def make_controls(
    tmp_path: Path,
    *,
    state: dict[str, Any] | str | None = None,
    prepared: Any = None,
    broker: FakeBroker | None = None,
    quotes: FakeQuotes | None = None,
    limiter: FakeLimiter | None = None,
    clock: Any = None,
    budget_ok: Any = None,
) -> LiveRuntimeControls:
    state_path = tmp_path / "strategy_state.json"
    body = state if state is not None else default_state()
    state_path.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return LiveRuntimeControls(
        repo=REPO,
        state_path=state_path,
        prepared=prepared if prepared is not None else FakePrepared(prepared_record()),
        broker=broker if broker is not None else FakeBroker(),
        quotes_session=quotes if quotes is not None else FakeQuotes(),
        limiter=limiter if limiter is not None else FakeLimiter(7),
        settings=Settings(),
        clock=clock if clock is not None else (lambda: NOW),
        budget_ok=budget_ok if budget_ok is not None else (lambda: True),
    )


def intent(symbol: str, target: float, current: float, reference: float) -> OrderIntent:
    delta = target - current
    return OrderIntent(
        intent_id=f"intent-{symbol}",
        strategy_id=frozen_ids()["strategy_id"],
        symbol=symbol,
        side=OrderSide.BUY if delta > 0 else OrderSide.SELL,
        target_qty=target,
        current_qty=current,
        delta_qty=delta,
        reference_price=reference,
        decision_timestamp=NOW,
        planned_execution_date=SESSION,
        reason="test",
    )


def plan_of(*intents: OrderIntent) -> OrderPlan:
    applied = PlanApplied(gross_scale=1.0, pause=False, accepted_vetoes=(), net_rebalance_scale=1.0)
    return OrderPlan(intents=intents, applied=applied)


# ------------------------------------------------------------------ strategy


def test_strategy_loads_frozen_file_with_the_state_status(tmp_path):
    ids = frozen_ids()
    controls = make_controls(tmp_path, state=default_state(status="WATCH"))
    strategy = controls.strategy()
    assert strategy.strategy_id == ids["strategy_id"]
    assert strategy.strategy_hash == ids["strategy_hash"]
    assert strategy.status is StrategyStatus.WATCH
    assert strategy.hash_is_valid()


@pytest.mark.parametrize("key", ["strategy_hash", "strategy_id"])
def test_strategy_identity_mismatch_with_frozen_file_is_refused(tmp_path, key):
    state = default_state()
    state[key] = "0" * 64 if key == "strategy_hash" else "some-other-strategy"
    controls = make_controls(tmp_path, state=state)
    with pytest.raises(RuntimeStateError, match="does not match the frozen file"):
        controls.strategy()


@pytest.mark.parametrize(
    "key", ["frozen_file", "strategy_id", "strategy_hash", "status", "transitions"]
)
def test_state_missing_a_required_key_is_refused(tmp_path, key):
    state = default_state()
    del state[key]
    controls = make_controls(tmp_path, state=state)
    with pytest.raises(RuntimeStateError, match=f"missing '{key}'"):
        controls.strategy()


def test_unreadable_state_file_is_refused(tmp_path):
    controls = make_controls(tmp_path, state="{not json")
    with pytest.raises(RuntimeStateError, match="unreadable"):
        controls.strategy()


def test_save_strategy_persists_status_and_appends_transition(tmp_path):
    prior = {"from_status": "FROZEN", "to_status": "PAPER_TRADING", "actor": "human"}
    controls = make_controls(tmp_path, state=default_state(transitions=[prior]))
    state_path = tmp_path / "strategy_state.json"
    active = controls.strategy()
    watched, transition = StrategyStateMachine.transition(
        active,
        StrategyStatus.WATCH,
        actor="monitor",
        reason="drawdown watch",
        occurred_at=NOW,
    )

    controls.save_strategy(watched, transition)

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["status"] == "WATCH"
    assert saved["transitions"][0] == prior
    assert len(saved["transitions"]) == 2
    entry = saved["transitions"][1]
    assert entry["from_status"] == "ACTIVE" and entry["to_status"] == "WATCH"
    assert entry["actor"] == "monitor" and entry["reason"] == "drawdown watch"
    assert entry["strategy_id"] == frozen_ids()["strategy_id"]
    assert datetime.fromisoformat(entry["occurred_at"]) == NOW
    assert controls.strategy().status is StrategyStatus.WATCH


def test_save_strategy_refuses_a_different_strategy_and_leaves_state_untouched(tmp_path):
    controls = make_controls(tmp_path)
    state_path = tmp_path / "strategy_state.json"
    before = state_path.read_text(encoding="utf-8")
    other = replace(controls.strategy(), canonical_signal="a different signal")
    assert other.strategy_hash != frozen_ids()["strategy_hash"]
    other_watch, transition = StrategyStateMachine.transition(
        other, StrategyStatus.WATCH, actor="monitor", reason="x", occurred_at=NOW
    )
    with pytest.raises(RuntimeStateError, match="different strategy"):
        controls.save_strategy(other_watch, transition)
    assert state_path.read_text(encoding="utf-8") == before


def test_save_strategy_refuses_transition_that_disagrees_with_status(tmp_path):
    controls = make_controls(tmp_path)
    state_path = tmp_path / "strategy_state.json"
    before = state_path.read_text(encoding="utf-8")
    active = controls.strategy()
    watched, _ = StrategyStateMachine.transition(
        active, StrategyStatus.WATCH, actor="monitor", reason="x", occurred_at=NOW
    )
    _, suspended = StrategyStateMachine.transition(
        active, StrategyStatus.SUSPENDED, actor="monitor", reason="x", occurred_at=NOW
    )
    with pytest.raises(RuntimeStateError, match="disagrees"):
        controls.save_strategy(watched, suspended)
    assert state_path.read_text(encoding="utf-8") == before


# ------------------------------------------------------------------ quotes


def test_quotes_batch_snapshot_calls_at_most_400_codes(tmp_path):
    symbols = [f"S{i:04d}" for i in range(450)]
    universe = {f"US.{s}": quote_row(s) for s in symbols}
    quotes = FakeQuotes(universe)
    controls = make_controls(tmp_path, quotes=quotes)

    result = controls.quotes(tuple([*symbols, "S0001"]))  # duplicate is requested once

    assert [name for name, _ in quotes.calls] == ["quote_market_snapshot"] * 2
    first, second = (args["code_list"] for _, args in quotes.calls)
    assert len(first) == 400 and len(second) == 50
    assert first[0] == "US.S0000" and second[0] == "US.S0400"
    assert len(set(first + second)) == 450
    assert set(result) == set(symbols)


def test_quotes_skip_zero_prices_and_suspended_rows_and_map_timestamps(tmp_path):
    universe = {
        "US.AAA": quote_row("AAA"),
        "US.NOBID": quote_row("NOBID", bid=0.0),
        "US.NOASK": quote_row("NOASK", ask=0.0),
        "US.HALT": quote_row("HALT", suspension=True),
    }
    controls = make_controls(tmp_path, quotes=FakeQuotes(universe))

    result = controls.quotes(("NOBID", "AAA", "HALT", "NOASK", "MISSING"))

    assert set(result) == {"AAA"}
    quote = result["AAA"]
    assert (quote.symbol, quote.bid, quote.ask) == ("AAA", 10.0, 10.02)
    assert quote.as_of == UPDATE
    assert quote.as_of.tzinfo is not None and quote.as_of.utcoffset() == timedelta(0)


# ------------------------------------------------------------------ checks


SPY_AS_OF = datetime(2026, 11, 20, 12, 29, 50, tzinfo=UTC)


def test_checks_are_fresh_when_preparation_and_probe_are_good(tmp_path):
    prepared = FakePrepared(prepared_record())
    quotes = FakeQuotes({"US.SPY": quote_row("SPY", update=SPY_AS_OF)})
    controls = make_controls(tmp_path, prepared=prepared, quotes=quotes)

    checks = controls.checks()

    assert checks.data_quality_ok is True
    assert checks.data_as_of == PREPARED_AT
    assert checks.quotes_as_of == SPY_AS_OF
    assert checks.budget_ok is True
    assert quotes.calls == [("quote_market_snapshot", {"code_list": ["US.SPY"]})]
    assert prepared.sessions == [SESSION]


@pytest.mark.parametrize("budget", [True, False])
def test_checks_budget_reflects_injected_callable(tmp_path, budget):
    controls = make_controls(
        tmp_path,
        quotes=FakeQuotes({"US.SPY": quote_row("SPY", update=SPY_AS_OF)}),
        budget_ok=lambda: budget,
    )
    assert controls.checks().budget_ok is budget


def test_checks_prepared_load_raising_is_stale_and_not_quality_ok(tmp_path):
    prepared = FakePrepared(error=FileNotFoundError("no preparation for the session"))
    controls = make_controls(
        tmp_path,
        prepared=prepared,
        quotes=FakeQuotes({"US.SPY": quote_row("SPY", update=SPY_AS_OF)}),
    )

    checks = controls.checks()

    assert checks.data_quality_ok is False
    assert NOW - checks.data_as_of >= timedelta(days=30)
    assert checks.quotes_as_of == SPY_AS_OF


def test_checks_prepared_error_record_is_not_quality_ok(tmp_path):
    controls = make_controls(
        tmp_path,
        prepared=FakePrepared(prepared_record(error="bars incomplete")),
        quotes=FakeQuotes({"US.SPY": quote_row("SPY", update=SPY_AS_OF)}),
    )
    checks = controls.checks()
    assert checks.data_quality_ok is False
    assert checks.data_as_of == PREPARED_AT


def test_checks_quote_probe_failure_is_stale_quotes_only(tmp_path):
    controls = make_controls(tmp_path, quotes=FakeQuotes(ret_code=1))

    checks = controls.checks()

    assert checks.data_quality_ok is True
    assert checks.data_as_of == PREPARED_AT
    assert NOW - checks.quotes_as_of >= timedelta(days=30)


def test_checks_clamp_future_timestamps_to_now(tmp_path):
    future = (NOW + timedelta(hours=2)).isoformat()
    controls = make_controls(
        tmp_path,
        prepared=FakePrepared(prepared_record(prepared_at=future)),
        quotes=FakeQuotes({"US.SPY": quote_row("SPY", update=NOW + timedelta(hours=3))}),
    )
    checks = controls.checks()
    assert checks.data_as_of == NOW
    assert checks.quotes_as_of == NOW


# ------------------------------------------------------------------ risk context


def test_risk_context_projects_plan_against_broker_truth(tmp_path):
    # Broker truth: LONGCO 100 @ 50 (+5000), SHORTCO -50 @ 40 (-2000), cash 10000.
    # Portfolio value: 10000 + 5000 - 2000 = 13000.
    broker = FakeBroker(
        (
            BrokerPosition(symbol="LONGCO", quantity=100, market_price=50.0),
            BrokerPosition(symbol="SHORTCO", quantity=-50, market_price=40.0),
        ),
        cash=10_000.0,
    )
    # NEWCO opens 10 @ 20 (planned, buy). LONGCO resizes 100 -> 60 at 48 (planned, sell).
    plan = plan_of(intent("NEWCO", 10, 0, 20.0), intent("LONGCO", 60, 100, 48.0))
    limiter = FakeLimiter(7)
    controls = make_controls(tmp_path, broker=broker, limiter=limiter)

    ctx = controls.risk_context(plan)

    assert ctx.strategy_status is StrategyStatus.ACTIVE
    assert ctx.is_paper_environment is True
    assert ctx.data_is_fresh is True
    assert ctx.market_session_valid is True
    assert ctx.portfolio_value == pytest.approx(13_000.0)
    # Planned symbols use target * reference price; unplanned SHORTCO uses -50 * 40 mark.
    assert dict(ctx.projected_position_notionals) == pytest.approx(
        {"NEWCO": 200.0, "LONGCO": 2_880.0, "SHORTCO": -2_000.0}
    )
    # Gross: (200 + 2880 + 2000) / 13000 = 5080 / 13000.
    assert ctx.projected_gross_exposure == pytest.approx(5_080 / 13_000)
    # Net: (200 + 2880 - 2000) / 13000 = 1080 / 13000.
    assert ctx.projected_net_exposure == pytest.approx(1_080 / 13_000)
    # Turnover: (|10| * 20 + |-40| * 48) / 13000 = 2120 / 13000.
    assert ctx.cycle_turnover == pytest.approx(2_120 / 13_000)
    assert ctx.projected_buy_notional == pytest.approx(200.0)
    # The held short is not new exposure and the LONGCO sell only reduces a long.
    assert ctx.projected_short_notional == pytest.approx(0.0)
    # NEWCO 10, LONGCO 60, SHORTCO -50: all non-zero.
    assert ctx.projected_position_count == 3
    assert ctx.orders_submitted_today == 7
    assert limiter.sessions == [SESSION]
    # Spendable: 10000 economic cash - 1.6 * 2000 held short value = 6800.
    assert ctx.available_buying_power == pytest.approx(6_800.0)
    # Short buying power: (6800 - 200 planned buys) / 0.6.
    assert ctx.available_short_buying_power == pytest.approx(6_600.0 / 0.6)
    # Universe: eligible {NEWCO, ZZZ} plus held {LONGCO, SHORTCO}.
    assert ctx.universe == frozenset({"NEWCO", "ZZZ", "LONGCO", "SHORTCO"})
    assert dict(ctx.market_caps) == {"NEWCO": 2e9, "LONGCO": 5e9, "SHORTCO": 1e9, "ZZZ": 8e8}
    assert ctx.us_listed_symbols == frozenset({"NEWCO", "LONGCO", "SHORTCO", "ZZZ"})
    # Gross now: (5000 + 2000) / 13000 = 0.538, so the book is not in deployment phase.
    assert ctx.deployment_phase is False


def test_planned_symbols_do_not_widen_the_universe(tmp_path):
    # Regression (2026-11-20 cycle): BF.B was planned, counted as "held" because planned
    # quantities were merged into holdings, passed symbol_in_universe and then crashed S7.
    # Dotted class shares and non-eligible names must stay out unless actually held.
    controls = make_controls(
        tmp_path,
        prepared=FakePrepared(prepared_record(eligible=["US.NEWCO", "US.BF.B", "US.BRK.B"])),
    )
    plan = plan_of(
        intent("NEWCO", 10, 0, 20.0),
        intent("BF.B", 10, 0, 30.0),
        intent("OUTSIDER", 10, 0, 15.0),
    )
    ctx = controls.risk_context(plan)
    assert ctx.universe == frozenset({"NEWCO"})
    assert "BF.B" in ctx.projected_position_notionals  # still projected for exposure checks


def test_held_positions_stay_in_the_universe_so_they_can_be_exited(tmp_path):
    broker = FakeBroker((BrokerPosition(symbol="BF.B", quantity=5, market_price=30.0),))
    controls = make_controls(tmp_path, broker=broker)
    ctx = controls.risk_context(plan_of(intent("BF.B", 0, 5, 30.0)))
    assert "BF.B" in ctx.universe


def test_risk_engine_blocks_a_planned_dotted_share(tmp_path):
    from foundry.core.enums import RiskCheckCode
    from foundry.risk.engine import RiskEngine

    controls = make_controls(
        tmp_path, prepared=FakePrepared(prepared_record(eligible=["US.NEWCO", "US.BF.B"]))
    )
    plan = plan_of(intent("BF.B", 10, 0, 30.0))
    decision = RiskEngine().evaluate(plan.intents[0], controls.risk_context(plan))
    assert decision.allowed is False
    failed = {c.code for c in decision.checks if not c.passed}
    assert RiskCheckCode.SYMBOL_IN_UNIVERSE in failed


def test_risk_context_is_flat_book_with_planned_exit_dropping_a_position(tmp_path):
    # A planned exit to zero is not counted as a position, and its notional is zero.
    held = BrokerPosition(symbol="LONGCO", quantity=40, market_price=25.0)
    plan = plan_of(intent("LONGCO", 0, 40, 26.0))
    controls = make_controls(tmp_path, broker=FakeBroker((held,), cash=0.0), limiter=FakeLimiter(0))

    ctx = controls.risk_context(plan)

    # pv = 0 + 40 * 25 = 1000; exit notional 0; gross 0; turnover 40 * 26 / 1000.
    assert ctx.portfolio_value == pytest.approx(1_000.0)
    assert dict(ctx.projected_position_notionals) == pytest.approx({"LONGCO": 0.0})
    assert ctx.projected_position_count == 0
    assert ctx.projected_gross_exposure == pytest.approx(0.0)
    assert ctx.cycle_turnover == pytest.approx(40 * 26.0 / 1_000.0)
    assert ctx.projected_buy_notional == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("positions", "cash", "deployment"),
    [
        # Gross 7000 / 13000 = 0.538: at or above 0.5, so not in deployment phase.
        ((("LONGCO", 100, 50.0), ("SHORTCO", -50, 40.0)), 10_000.0, False),
        # Gross 7000 / 23000 = 0.304: below 0.5, deployment phase.
        ((("LONGCO", 100, 50.0), ("SHORTCO", -50, 40.0)), 20_000.0, True),
        # Gross exactly 5000 / 10000 = 0.5: the boundary is not in deployment phase.
        ((("LONGCO", 50, 100.0),), 5_000.0, False),
        # Gross 5000 / 10005 is just below 0.5: deployment phase.
        ((("LONGCO", 50, 100.0),), 5_005.0, True),
    ],
)
def test_risk_context_deployment_phase_threshold(tmp_path, positions, cash, deployment):
    broker = FakeBroker(
        tuple(BrokerPosition(symbol=s, quantity=q, market_price=p) for s, q, p in positions),
        cash=cash,
    )
    controls = make_controls(tmp_path, broker=broker)
    ctx = controls.risk_context(plan_of(intent("NEWCO", 1, 0, 20.0)))
    assert ctx.deployment_phase is deployment


@pytest.mark.parametrize(
    ("clock", "valid"),
    [
        (datetime(2026, 11, 20, 7, 30, tzinfo=ET), True),
        (datetime(2026, 11, 20, 15, 59, 59, tzinfo=ET), True),
        (datetime(2026, 11, 20, 16, 0, tzinfo=ET), False),
        (datetime(2026, 11, 20, 16, 30, tzinfo=ET), False),
        (datetime(2026, 11, 27, 12, 59, tzinfo=ET), True),
        (datetime(2026, 11, 27, 13, 0, tzinfo=ET), False),
        # Saturday is not a competition session.
        (datetime(2026, 11, 21, 10, 0, tzinfo=ET), False),
    ],
)
def test_risk_context_market_session_validity(tmp_path, clock, valid):
    controls = make_controls(tmp_path, clock=lambda: clock)
    ctx = controls.risk_context(plan_of(intent("NEWCO", 1, 0, 20.0)))
    assert ctx.market_session_valid is valid


@pytest.mark.parametrize(
    "prepared",
    [
        FakePrepared(error=FileNotFoundError("no preparation")),
        FakePrepared(prepared_record(error="bars incomplete")),
        FakePrepared(None),
    ],
    ids=["load-raises", "error-record", "no-record"],
)
def test_risk_context_requires_usable_prepared_data(tmp_path, prepared):
    controls = make_controls(tmp_path, prepared=prepared)
    with pytest.raises(RuntimeStateError, match="no usable prepared data"):
        controls.risk_context(plan_of(intent("NEWCO", 1, 0, 20.0)))


def test_checks_naive_prepared_timestamp_fails_closed(tmp_path):
    controls = make_controls(
        tmp_path,
        prepared=FakePrepared(prepared_record(prepared_at="2026-11-20T06:00:00")),
        quotes=FakeQuotes({"US.SPY": quote_row("SPY", update=SPY_AS_OF)}),
    )
    checks = controls.checks()
    assert not (checks.data_quality_ok and NOW - checks.data_as_of < timedelta(days=1))


def test_risk_context_record_without_caps_raises_runtime_state_error(tmp_path):
    record = prepared_record()
    del record["caps"]
    controls = make_controls(tmp_path, prepared=FakePrepared(record))
    with pytest.raises(RuntimeStateError):
        controls.risk_context(plan_of(intent("NEWCO", 1, 0, 20.0)))


def test_buying_power_counts_only_new_exposure_against_spendable_cash(tmp_path):
    from foundry.ops.runtime import SHORT_MARGIN_RATE

    assert SHORT_MARGIN_RATE == 0.6
    broker = FakeBroker(
        (
            BrokerPosition(symbol="LONGCO", quantity=100, market_price=50.0),
            BrokerPosition(symbol="SHORTCO", quantity=-50, market_price=40.0),
            BrokerPosition(symbol="ZZZ", quantity=10, market_price=10.0),
        ),
        cash=10_000.0,
    )
    plan = plan_of(
        intent("NEWCO", 10, 0, 20.0),  # new long: 200
        intent("LONGCO", 60, 100, 48.0),  # reduce-only sell: no cash is counted for it
        intent("SHORTCO", -40, -50, 40.0),  # reduce-only buy (cover): not a purchase
        intent("ZZZ", -10, 10, 10.0),  # sell through zero: counts in full, 20 * 10
        intent("OTHER", -5, 0, 100.0),  # new short: 500
    )
    ctx = make_controls(tmp_path, broker=broker).risk_context(plan)
    spendable = 10_000.0 - 1.6 * 2_000.0
    assert ctx.projected_buy_notional == pytest.approx(200.0)
    assert ctx.available_buying_power == pytest.approx(spendable)
    assert ctx.projected_short_notional == pytest.approx(700.0)
    assert ctx.available_short_buying_power == pytest.approx((spendable - 200.0) / 0.6)


def test_spendable_cash_never_goes_negative(tmp_path):
    broker = FakeBroker((BrokerPosition(symbol="SHORTCO", quantity=-50, market_price=40.0),), 3_000)
    ctx = make_controls(tmp_path, broker=broker).risk_context(plan_of(intent("NEWCO", 1, 0, 20.0)))
    assert ctx.available_buying_power == 0.0
    assert ctx.available_short_buying_power == 0.0


def _half_built_book() -> tuple[OrderPlan, FakeBroker, frozenset[str], dict[str, Any]]:
    """60 orders of 14 shares at $100 from flat (32 buys, 28 shorts); the first 36 filled."""

    symbols = [f"S{n:02d}" for n in range(60)]
    intents = [intent(s, 14 if n < 32 else -14, 0, 100.0) for n, s in enumerate(symbols)]
    held = tuple(
        BrokerPosition(symbol=i.symbol, quantity=i.target_qty, market_price=100.0)
        for i in intents[:36]
    )
    # 100000 - 32 * 1400 bought + 4 * 1400 short proceeds.
    broker = FakeBroker(held, cash=60_800.0)
    record = prepared_record(
        eligible=[f"US.{s}" for s in symbols],
        caps={
            "market_caps": {f"US.{s}": 2e9 for s in symbols},
            "us_listed": [f"US.{s}" for s in symbols],
        },
    )
    return plan_of(*intents), broker, frozenset(i.intent_id for i in intents[:36]), record


def test_persisted_deployment_phase_survives_fills_during_the_build(tmp_path):
    # Regression: gross crossed 0.5 once half the build had filled, the turnover
    # exemption vanished and order 37 was denied with turnover_limit.
    from foundry.core.enums import RiskCheckCode
    from foundry.risk.engine import RiskEngine

    plan, broker, claimed, record = _half_built_book()
    controls = make_controls(tmp_path, broker=broker, prepared=FakePrepared(record))

    live = controls.risk_context(plan)
    assert live.deployment_phase is False  # the default still reads the current book
    ctx = controls.risk_context(plan, claimed=claimed, deployment_phase=True)
    assert ctx.deployment_phase is True
    assert ctx.cycle_turnover == pytest.approx(0.84)
    decision = RiskEngine().evaluate(plan.intents[36], ctx)
    turnover = next(c for c in decision.checks if c.code is RiskCheckCode.TURNOVER_LIMIT)
    assert turnover.passed
    assert controls.risk_context(plan, deployment_phase=False).deployment_phase is False


def test_claimed_intents_are_not_counted_twice_against_buying_power(tmp_path):
    # Regression: every buy stayed in projected_buy_notional while cash had already paid
    # for the filled ones, so BUYING_POWER failed mid-build.
    plan, broker, claimed, record = _half_built_book()
    controls = make_controls(tmp_path, broker=broker, prepared=FakePrepared(record))

    ctx = controls.risk_context(plan, claimed=claimed, deployment_phase=True)
    spendable = 60_800.0 - 1.6 * 4 * 1_400.0
    assert ctx.projected_buy_notional == pytest.approx(0.0)
    assert ctx.available_buying_power == pytest.approx(spendable)
    assert ctx.projected_short_notional == pytest.approx(24 * 1_400.0)
    assert ctx.available_short_buying_power == pytest.approx(spendable / 0.6)
    assert ctx.projected_short_notional <= ctx.available_short_buying_power
    # Whole-plan projections are unchanged by the claims.
    assert ctx.projected_position_count == 60
    assert ctx.projected_gross_exposure == pytest.approx(0.84)
    # With 10 buys still unclaimed their notional is what remains to be paid for.
    partial = frozenset(i.intent_id for i in plan.intents[:22])
    assert controls.risk_context(plan, claimed=partial).projected_buy_notional == pytest.approx(
        10 * 1_400.0
    )


def test_funding_stays_within_the_contract_at_every_step_of_a_build(tmp_path):
    plan, _, _, record = _half_built_book()
    cash, held = 100_000.0, []
    for done in range(len(plan.intents) + 1):
        controls = make_controls(
            tmp_path, broker=FakeBroker(tuple(held), cash=cash), prepared=FakePrepared(record)
        )
        claimed = frozenset(i.intent_id for i in plan.intents[:done])
        ctx = controls.risk_context(plan, claimed=claimed, deployment_phase=True)
        assert ctx.deployment_phase is True
        assert ctx.projected_buy_notional <= ctx.available_buying_power
        assert ctx.projected_short_notional <= ctx.available_short_buying_power
        assert ctx.portfolio_value == pytest.approx(100_000.0)
        if done < len(plan.intents):
            filled = plan.intents[done]
            cash -= filled.delta_qty * filled.reference_price
            held.append(
                BrokerPosition(symbol=filled.symbol, quantity=filled.target_qty, market_price=100.0)
            )


class _CountingBroker:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fills = 0

    def account(self):
        self.calls.append("account")
        return "acc"

    def positions(self):
        self.calls.append("positions")
        return (("AAPL", self.fills),)

    def cash(self):
        self.calls.append("cash")
        return 100.0 - self.fills

    def orders(self, session):
        self.calls.append(f"orders:{session}")
        return (("order", self.fills),)


def test_cached_broker_reader_reuses_one_observation_within_ttl():
    from foundry.ops.runtime import CachedBrokerReader

    inner = _CountingBroker()
    t = [0.0]
    reader = CachedBrokerReader(inner, ttl=15.0, monotonic=lambda: t[0])
    reader.orders("d1")
    for _ in range(3):
        reader.account(), reader.positions(), reader.cash(), reader.orders("d1")
    assert inner.calls == ["positions", "orders:d1", "cash", "account"]
    t[0] = 15.0
    inner.calls.clear()
    reader.positions()
    # Once the session is known a refresh re-reads all three together.
    assert inner.calls == ["positions", "orders:d1", "cash"]


def test_cached_broker_reader_never_mixes_reads_from_different_refreshes():
    # Regression: positions, orders and cash were cached on separate timers, so a fill
    # could show in positions but not yet in the cached orders or cash.
    from foundry.ops.runtime import CachedBrokerReader

    inner = _CountingBroker()
    t = [0.0]
    reader = CachedBrokerReader(inner, ttl=15.0, monotonic=lambda: t[0])
    reader.orders("d1")
    t[0] = 10.0
    inner.fills = 1  # a fill lands while every read is still cached
    assert (reader.positions(), reader.cash(), reader.orders("d1")) == (
        (("AAPL", 0),),
        100.0,
        (("order", 0),),
    )
    first = reader.snapshot("d1")
    t[0] = 20.0
    inner.fills = 2
    second = reader.snapshot("d1")
    # Each snapshot is one observation and stays fixed when the reader moves on.
    assert (first.positions(), first.cash(), first.orders("d1")) == (
        (("AAPL", 0),),
        100.0,
        (("order", 0),),
    )
    assert (second.positions(), second.cash(), second.orders("d1")) == (
        (("AAPL", 2),),
        98.0,
        (("order", 2),),
    )
    assert first.account() == "acc"


def test_cached_broker_reader_orders_are_not_added_to_an_older_positions_read():
    from foundry.ops.runtime import CachedBrokerReader

    inner = _CountingBroker()
    t = [0.0]
    reader = CachedBrokerReader(inner, ttl=15.0, monotonic=lambda: t[0])
    reader.positions(), reader.cash()
    t[0] = 10.0
    inner.fills = 1
    orders = reader.orders("d1")
    assert (reader.positions(), reader.cash(), orders) == ((("AAPL", 1),), 99.0, (("order", 1),))


def test_cached_broker_reader_snapshot_flavours_and_failed_refresh():
    from foundry.ops.runtime import CachedBrokerReader

    inner = _CountingBroker()
    t = [0.0]
    reader = CachedBrokerReader(inner, ttl=15.0, monotonic=lambda: t[0])
    light = reader.snapshot("d1", orders=False)
    assert inner.calls == ["positions", "cash"]  # no order history, no account read
    with pytest.raises(RuntimeStateError, match="no orders"):
        light.orders("d1")
    # Orders are never bolted on to an earlier positions read: all three are re-read.
    full = reader.snapshot("d1")
    assert inner.calls[2:] == ["positions", "orders:d1", "cash"]
    with pytest.raises(RuntimeStateError, match="no orders"):
        full.orders("d2")
    inner.calls.clear()
    assert reader.snapshot("d1", orders=False).positions() == full.positions()
    assert inner.calls == []  # a full observation also serves a request without orders
    reader.snapshot("d1", fresh=True)
    assert inner.calls == ["positions", "orders:d1", "cash"]

    def broken(session):
        raise OSError("moomoo unavailable")

    inner.orders = broken
    inner.fills = 5
    with pytest.raises(OSError):
        reader.snapshot("d1", fresh=True)
    # A refresh that failed part-way is not served: the previous observation stays whole.
    assert reader.positions() == (("AAPL", 0),) and reader.cash() == 100.0


def test_risk_context_reads_positions_and_cash_from_one_snapshot(tmp_path):
    from foundry.ops.runtime import CachedBrokerReader

    class Moving(FakeBroker):
        def cash(self) -> float:
            self._positions = (BrokerPosition(symbol="LONGCO", quantity=100, market_price=50.0),)
            return super().cash()

    t = [0.0]
    inner = Moving(cash=10_000.0)
    reader = CachedBrokerReader(inner, ttl=0.0, monotonic=lambda: t[0])
    ctx = make_controls(tmp_path, broker=reader).risk_context(plan_of(intent("NEWCO", 1, 0, 20.0)))
    # Even with no reuse at all, positions and cash are one refresh: two broker calls.
    assert inner.calls == ["positions", "cash"]
    assert ctx.portfolio_value == pytest.approx(10_000.0)
