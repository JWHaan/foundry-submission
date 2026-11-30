"""Order planner (S4): PM policy, day modes, size and cap rules, and deterministic IDs."""

from __future__ import annotations

import json
import math
import random
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts.contracts import PmDecision, VetoRuling
from foundry.artifacts.envelope import RunStamp
from foundry.artifacts.records import OrderPlan, SignalBook, SignalTarget, record_to_json
from foundry.artifacts.types import ArtifactType, OverrideCode, PauseCode, Ruling
from foundry.core.config import Settings
from foundry.core.enums import OrderSide
from foundry.core.ids import content_hash
from foundry.domain.order import BrokerPosition, deterministic_intent_id
from foundry.ops.cycle import CycleStop
from foundry.ops.interfaces import OrderPlanner
from foundry.ops.policy import capped_reduction_ok
from foundry.portfolio.planner import PlannerReport, SettingsOrderPlanner, plan_orders
from foundry.portfolio.rules import DayMode, DroppedIntent, SliceRecord

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 18, 7, 30, tzinfo=ET)
SESSION = date(2026, 11, 18)
NOV_27 = date(2026, 11, 27)
POOL = tuple(f"S{i:02d}" for i in range(24))


class _Clock:
    def __init__(self, now: Any = NOW) -> None:
        self._now = now
        self.reads = 0

    def now_et(self) -> Any:
        self.reads += 1
        return self._now


def _run(session: date = SESSION) -> RunStamp:
    return RunStamp(
        run_id="run-planner-1",
        cycle_date=session,
        strategy_id="planner-test",
        strategy_hash="c" * 64,
        data_cutoff=date(2026, 11, 17),
    )


def _target(
    symbol: str,
    target_qty: float,
    *,
    price: float = 100.0,
    current: float = 0.0,
    rank: int = 1,
) -> SignalTarget:
    return SignalTarget(
        symbol=symbol,
        side=OrderSide.BUY if target_qty >= 0 else OrderSide.SELL,
        rank=rank,
        signal_value=0.5,
        target_qty=float(target_qty),
        current_qty=float(current),
        reference_price=price,
    )


def _book(*targets: SignalTarget, rebalance_due: bool = True) -> SignalBook:
    return SignalBook(
        targets=targets,
        scope=tuple(t.symbol for t in targets),
        rebalance_due=rebalance_due,
    )


def _pm(
    gross_scale: float = 1.0,
    *,
    accepted: tuple[str, ...] = (),
    overridden: tuple[str, ...] = (),
    pause: bool = False,
) -> PmDecision:
    rulings = [VetoRuling(symbol=s, ruling=Ruling.ACCEPT) for s in accepted] + [
        VetoRuling(symbol=s, ruling=Ruling.OVERRIDE, override_code=OverrideCode.EVIDENCE_STALE)
        for s in overridden
    ]
    return PmDecision(
        veto_rulings=tuple(rulings),
        gross_scale=gross_scale,
        pause=pause,
        pause_code=PauseCode.OPERATIONAL if pause else None,
    )


def _held(symbol: str, quantity: float, mark: float = 100.0) -> BrokerPosition:
    return BrokerPosition(symbol=symbol, quantity=float(quantity), market_price=mark)


def _raw_position(symbol: str, quantity: float, mark: float) -> BrokerPosition:
    """A position that skipped BrokerPosition validation, as a corrupt broker feed could."""

    position = object.__new__(BrokerPosition)
    for name, value in (("symbol", symbol), ("quantity", quantity), ("market_price", mark)):
        object.__setattr__(position, name, value)
    return position


def _settings(**risk: Any) -> Settings:
    base = Settings()
    return replace(base, risk=replace(base.risk, **risk))


def _forced(*sessions: str) -> Settings:
    base = Settings()
    return replace(base, execution=replace(base.execution, forced_reduce_only_sessions=sessions))


def _plan(
    book: SignalBook,
    pm: PmDecision | None = None,
    *,
    run: RunStamp | None = None,
    positions: tuple[BrokerPosition, ...] = (),
    settings: Settings | None = None,
    now: datetime = NOW,
) -> tuple[OrderPlan, PlannerReport]:
    return plan_orders(
        book,
        pm or _pm(),
        run or _run(),
        positions,
        settings or Settings(),
        now,
    )


def _symbols_and_qty(plan: OrderPlan) -> dict[str, float]:
    return {i.symbol: i.target_qty for i in plan.intents}


def _canonical(plan: OrderPlan) -> str:
    return json.dumps(
        record_to_json(plan, ArtifactType.ORDER_PLAN), sort_keys=True, separators=(",", ":")
    )


def _s4_audit_violations(
    book: SignalBook,
    pm: PmDecision,
    run: RunStamp,
    positions: tuple[BrokerPosition, ...],
    plan: OrderPlan,
    maximum: float = 10_000.0,
) -> list[str]:
    """Copy of the S4 boundary checks in ops/cycle.py s4(), including the capped-reduction case."""

    current = {p.symbol: p.quantity for p in positions}
    marks = {p.symbol: p.market_price for p in positions if p.quantity != 0}
    prices = {**marks, **{t.symbol: t.reference_price for t in book.targets}}
    vetoes = {r.symbol for r in pm.veto_rulings if r.ruling.value == "accept"}
    bounds = {
        t.symbol: int(t.target_qty * pm.gross_scale) if t.symbol not in vetoes else 0
        for t in book.targets
    }
    violations: list[str] = []
    if len({i.symbol for i in plan.intents}) != len(plan.intents):
        violations.append("planner repeated a symbol")
    for intent in plan.intents:
        bound = bounds.get(intent.symbol, 0)
        in_bound = min(0, bound) <= intent.target_qty <= max(0, bound)
        capped = not in_bound and capped_reduction_ok(
            intent,
            current=current.get(intent.symbol, 0.0),
            bound=bound,
            price=prices.get(intent.symbol),
            maximum=maximum,
        )
        if (
            not (in_bound or capped)
            or intent.notional > maximum
            or intent.current_qty != current.get(intent.symbol, 0)
            or (not book.rebalance_due and not intent.is_reduce_only)
        ):
            violations.append(f"{intent.symbol}: boundary")
    if (
        not math.isfinite(plan.applied.gross_scale)
        or plan.applied.gross_scale > pm.gross_scale
        or plan.applied.pause != pm.pause
        or (pm.pause and plan.intents)
    ):
        violations.append("pm policy not applied")
    if any(
        i.strategy_id != run.strategy_id or i.planned_execution_date != run.cycle_date
        for i in plan.intents
    ):
        violations.append("provenance")
    return violations


# ----------------------------------------------------------------- build and scale


def test_initial_build_from_cash_is_90_names_above_minimum_near_nav() -> None:
    targets = []
    for n in range(90):
        pair = n % 45
        price = float(20 + (pair * 7) % 20) + 0.25 * (pair % 4)
        quantity = int(1111 / price) * (1 if n < 45 else -1)
        targets.append(_target(f"B{n:02d}", quantity, price=price))
    plan, report = _plan(_book(*targets))

    assert len(plan.intents) == 90
    assert all(i.current_qty == 0.0 for i in plan.intents)
    assert sum(i.side is OrderSide.BUY for i in plan.intents) == 45
    assert sum(i.side is OrderSide.SELL for i in plan.intents) == 45
    assert sum(i.target_qty * i.reference_price for i in plan.intents) == pytest.approx(0)
    assert all(500.0 <= i.notional <= 10_000.0 for i in plan.intents)
    gross = sum(i.notional for i in plan.intents)
    assert abs(gross - 100_000.0) / 100_000.0 < 0.02
    assert report == PlannerReport(mode=DayMode.REBALANCE, paused=False)


def test_gross_scale_half_halves_held_names_toward_zero_all_reduce_only() -> None:
    book = _book(_target("LONG", 11, current=11), _target("SHORT", -21, current=-21))
    positions = (_held("LONG", 11), _held("SHORT", -21))
    plan, _ = _plan(book, _pm(0.5), positions=positions)

    assert _symbols_and_qty(plan) == {"LONG": 5.0, "SHORT": -10.0}
    assert all(i.is_reduce_only for i in plan.intents)
    assert all(i.notional >= 500.0 for i in plan.intents)
    assert all(i.reason == "scale_down" for i in plan.intents)
    assert plan.applied.gross_scale == 0.5


def test_gross_scale_zero_closes_every_held_name() -> None:
    book = _book(_target("A", 10, current=10), _target("B", 0))
    plan, _ = _plan(book, _pm(0.0), positions=(_held("A", 10),))
    assert _symbols_and_qty(plan) == {"A": 0.0}
    assert plan.intents[0].is_reduce_only


def test_veto_of_held_name_on_rebalance_day_is_full_exit_at_book_price() -> None:
    book = _book(_target("X", 10, price=100.0), _target("Y", 5))
    plan, _ = _plan(book, _pm(accepted=("X",)), positions=(_held("X", 10, mark=130.0),))

    assert [(i.symbol, i.target_qty, i.reason) for i in plan.intents] == [
        ("X", 0.0, "veto_exit"),
        ("Y", 5.0, "rebalance"),
    ]
    assert plan.applied.accepted_vetoes == ("X",)


def test_override_ruling_is_not_a_veto() -> None:
    book = _book(_target("X", 10))
    plan, _ = _plan(book, _pm(overridden=("X",)), positions=(_held("X", 10),))
    assert plan.intents == ()
    assert plan.applied.accepted_vetoes == ()


def test_vetoes_of_names_outside_the_book_are_ignored() -> None:
    book = _book(_target("A", 10))
    plan, _ = _plan(book, _pm(accepted=("ZZZ",)))
    assert _symbols_and_qty(plan) == {"A": 10.0}
    assert plan.applied.accepted_vetoes == ()


# ----------------------------------------------------------------- day modes


def test_veto_on_hold_day_is_one_reduce_only_exit_and_nothing_else() -> None:
    book = _book(_target("X", 10), _target("Y", 5), rebalance_due=False)
    plan, report = _plan(book, _pm(accepted=("X",)), positions=(_held("X", 10),))

    assert [(i.symbol, i.target_qty, i.is_reduce_only) for i in plan.intents] == [("X", 0.0, True)]
    assert report.mode is DayMode.HOLD
    assert report.mode_dropped == ("Y",)


def test_hold_day_with_changed_signal_has_no_intents() -> None:
    book = _book(
        _target("NEW1", 10),
        _target("ADD", 20, current=10),
        _target("CROSS", -5, current=5),
        rebalance_due=False,
    )
    positions = (_held("ADD", 10), _held("CROSS", 5))
    plan, report = _plan(book, positions=positions)

    assert plan.intents == ()
    assert report.mode_dropped == ("ADD", "CROSS", "NEW1")


def test_hold_day_keeps_scale_down_of_a_held_name() -> None:
    book = _book(_target("A", 10, current=10), rebalance_due=False)
    plan, _ = _plan(book, _pm(0.5), positions=(_held("A", 10),))
    assert _symbols_and_qty(plan) == {"A": 5.0}


def test_nov_27_is_reduce_only_only_when_configured() -> None:
    book = _book(_target("NEW", 10), rebalance_due=True)
    plan, report = _plan(book, run=_run(NOV_27))
    assert report.mode is DayMode.REBALANCE
    assert [i.symbol for i in plan.intents] == ["NEW"]


def test_configured_session_is_reduce_only_even_when_rebalance_is_due() -> None:
    book = _book(
        _target("NEW", 10),
        _target("HELD", 3, current=8),
        _target("GONE", 0),
        rebalance_due=True,
    )
    positions = (_held("HELD", 8), _held("GONE", 4))
    plan, report = _plan(
        book, run=_run(NOV_27), positions=positions, settings=_forced("2026-11-27")
    )

    assert report.mode is DayMode.REDUCE_ONLY
    assert report.mode_dropped == ("NEW",)
    assert [(i.symbol, i.reason) for i in plan.intents] == [
        ("GONE", "flatten"),
        ("HELD", "rebalance"),
    ]
    assert all(i.is_reduce_only for i in plan.intents)


# ----------------------------------------------------------------- PM pause


@pytest.mark.parametrize("gross_scale", [0.0, 0.5, 1.0])
def test_pause_gives_no_intents_and_records_the_exact_pm_policy(gross_scale: float) -> None:
    book = _book(_target("A", 10), _target("B", 5))
    pm = _pm(gross_scale, pause=True)
    plan, report = _plan(book, pm, positions=(_held("C", 4),))

    assert plan.intents == ()
    assert plan.applied.pause is True
    assert plan.applied.gross_scale == gross_scale
    assert report.paused is True


def test_pause_still_rejects_malformed_broker_marks() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1)), _pm(pause=True), positions=(_held("A", 1, mark=0.0),))


# ----------------------------------------------------------------- minimum, maximum, exits


def test_tiny_exits_are_kept_and_tiny_non_exits_are_dropped_and_noted() -> None:
    book = _book(_target("W", 2, price=100.0), _target("VX", 0, price=50.0))
    positions = (_held("Z", 1, mark=3.0), _held("VX", 1, mark=50.0))
    plan, report = _plan(book, _pm(accepted=("VX",)), positions=positions)

    assert [(i.symbol, i.reason) for i in plan.intents] == [("VX", "veto_exit"), ("Z", "flatten")]
    assert report.below_minimum == ("W",)
    assert report.mode_dropped == ()


def test_held_name_missing_from_book_flattens_at_broker_market_price() -> None:
    plan, _ = _plan(_book(_target("A", 1)), positions=(_held("Q", 20, mark=42.5),))
    flatten = next(i for i in plan.intents if i.symbol == "Q")
    assert flatten.target_qty == 0.0
    assert flatten.current_qty == 20.0
    assert flatten.reference_price == 42.5
    assert flatten.is_reduce_only and flatten.reason == "flatten"


def test_book_price_wins_over_broker_mark_for_book_members() -> None:
    plan, _ = _plan(_book(_target("A", 10, price=100.0)), positions=(_held("A", 5, mark=150.0),))
    (intent,) = plan.intents
    assert intent.reference_price == 100.0
    assert intent.delta_qty == 5.0


def test_delta_over_max_notional_is_refused_even_when_mode_would_drop_it() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("BIG", 100, price=200.0), rebalance_due=False))
    with pytest.raises(CycleStop):
        _plan(_book(_target("BIG", 100, price=200.0)))
    with pytest.raises(CycleStop):
        _plan(_book(_target("BIG", 150, price=100.0)), positions=(_held("BIG", 10),))


def test_settings_drive_the_order_size_limits_not_hardcoded_values() -> None:
    book = _book(_target("A", 10, price=100.0))
    plan, _ = _plan(book, settings=_settings(max_single_order_notional=1000.0))
    assert len(plan.intents) == 1
    with pytest.raises(CycleStop):
        _plan(book, settings=_settings(max_single_order_notional=999.0))


# ----------------------------------------------------------------- caps


def test_position_cap_counts_retained_unchanged_holdings() -> None:
    held = tuple(_held(f"H{n:03d}", 5) for n in range(100))
    book = _book(*(_target(h.symbol, 5, current=5) for h in held), _target("NEW", 5))
    with pytest.raises(CycleStop):
        _plan(book, positions=held)


def test_position_cap_is_met_when_an_exit_frees_a_slot() -> None:
    held = tuple(_held(f"H{n:03d}", 5) for n in range(100))
    book = _book(
        *(_target(h.symbol, 0 if n == 0 else 5, current=5) for n, h in enumerate(held)),
        _target("NEW", 5),
    )
    plan, _ = _plan(book, positions=held)
    assert {i.symbol for i in plan.intents} == {"H000", "NEW"}


def test_overcap_holdings_that_cannot_close_are_refused() -> None:
    held = tuple(_held(f"H{n:03d}", 5) for n in range(101))
    with pytest.raises(CycleStop):
        _plan(_book(*(_target(h.symbol, 5, current=5) for h in held)), positions=held)


def test_order_cap_counts_exits_and_refuses_151_orders_but_accepts_150() -> None:
    held = tuple(_held(f"O{n:03d}", 10) for n in range(151))
    closing = tuple(_target(h.symbol, 0, current=10) for h in held)
    with pytest.raises(CycleStop):
        _plan(_book(*closing), positions=held)
    plan, _ = _plan(_book(*closing[:150]), positions=held[:150])
    assert len(plan.intents) == 150
    assert all(i.target_qty == 0.0 for i in plan.intents)


def test_position_cap_is_read_from_settings() -> None:
    book = _book(_target("A", 5), _target("B", 5))
    with pytest.raises(CycleStop):
        _plan(book, settings=_settings(max_positions=1))
    plan, _ = _plan(book, settings=_settings(max_positions=2))
    assert len(plan.intents) == 2


# ----------------------------------------------------------------- malformed input


def test_duplicate_broker_symbol_is_refused() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1)), positions=(_held("Q", 1), _held("Q", 2)))


@pytest.mark.parametrize("mark", [0.0, -3.0, math.nan, math.inf])
def test_nonpositive_or_nonfinite_broker_mark_is_refused(mark: float) -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1)), positions=(_raw_position("Q", 1.0, mark),))


def test_nonfinite_broker_quantity_is_refused() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(), positions=(_raw_position("Q", math.nan, 10.0),))


def test_duplicate_book_symbol_is_refused() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1), _target("A", 2)))


def test_naive_or_missing_now_is_refused_even_for_an_empty_plan() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(rebalance_due=True), now=datetime(2026, 11, 18, 7, 30))
    with pytest.raises(CycleStop):
        _plan(_book(), now=None)  # type: ignore[arg-type]


def test_non_run_stamp_is_refused() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1)), run=object())  # type: ignore[arg-type]


# ----------------------------------------------------------------- determinism and ordering


def test_rerun_with_permuted_inputs_gives_identical_ids_and_canonical_json() -> None:
    targets = [_target("A", 10), _target("B", -6), _target("C", 4, price=75.0)]
    positions = [_held("D", 5, mark=12.0), _held("E", -3, mark=44.0)]
    first, _ = _plan(_book(*targets), _pm(accepted=("A",)), positions=tuple(positions))
    second, _ = _plan(
        _book(*reversed(targets)),
        _pm(accepted=("A",)),
        positions=tuple(reversed(positions)),
    )
    assert [i.intent_id for i in first.intents] == [i.intent_id for i in second.intents]
    assert _canonical(first) == _canonical(second)


def test_different_wall_clocks_serialize_byte_identically() -> None:
    book = _book(_target("A", 10), _target("B", 10))
    positions = (_held("C", 5, mark=12.0),)
    first, _ = _plan(book, positions=positions, now=NOW)
    later, _ = _plan(book, positions=positions, now=NOW + timedelta(hours=3))
    assert _canonical(first) == _canonical(later)
    assert first.intents[0].decision_timestamp == datetime(2026, 11, 18, tzinfo=UTC)


def test_timestamp_timezone_does_not_change_the_canonical_plan() -> None:
    book = _book(_target("A", 10))
    utc, _ = _plan(book, now=NOW.astimezone(UTC))
    et, _ = _plan(book, now=NOW)
    assert _canonical(utc) == _canonical(et)


def test_reductions_come_first_then_buys_and_new_shorts_each_by_symbol() -> None:
    book = _book(
        _target("NEWSHORT", -5),
        _target("BUY", 5),
        _target("HOLDLONG", 2, current=8),
        _target("EXIT", 0),
        _target("COVER", 0),
    )
    positions = (
        _held("EXIT", 9),
        _held("COVER", -10),
        _held("HOLDLONG", 8),
    )
    plan, _ = _plan(book, positions=positions)
    assert [(i.symbol, i.side) for i in plan.intents] == [
        ("COVER", OrderSide.BUY),
        ("EXIT", OrderSide.SELL),
        ("HOLDLONG", OrderSide.SELL),
        ("BUY", OrderSide.BUY),
        ("NEWSHORT", OrderSide.SELL),
    ]


def test_settings_order_planner_satisfies_the_runtime_protocol_and_reads_clock_once() -> None:
    clock = _Clock()
    planner = SettingsOrderPlanner(Settings(), clock)
    assert isinstance(planner, OrderPlanner)
    plan = planner.plan(book=_book(_target("A", 4)), pm=_pm(), run=_run(), positions=())
    assert isinstance(plan, OrderPlan)
    assert clock.reads == 1


def test_settings_order_planner_refuses_a_naive_clock_reading() -> None:
    planner = SettingsOrderPlanner(Settings(), _Clock(datetime(2026, 11, 18, 7, 30)))
    with pytest.raises(CycleStop):
        planner.plan(book=_book(), pm=_pm(), run=_run(), positions=())


def test_settings_order_planner_report_is_bound_to_run_and_plan_hash() -> None:
    planner = SettingsOrderPlanner(Settings(), _Clock())
    assert planner.last_report() is None
    plan = planner.plan(book=_book(_target("A", 4)), pm=_pm(), run=_run(), positions=())
    report = planner.last_report()
    assert report is not None
    assert report["run_id"] == "run-planner-1"
    assert report["plan_hash"] == content_hash(record_to_json(plan, ArtifactType.ORDER_PLAN))
    assert report["mode"] == "rebalance" and report["paused"] is False


def test_settings_order_planner_clears_the_previous_report_before_a_failed_call() -> None:
    planner = SettingsOrderPlanner(Settings(), _Clock())
    planner.plan(book=_book(_target("A", 4)), pm=_pm(), run=_run(), positions=())
    with pytest.raises(CycleStop):
        planner.plan(
            book=_book(_target("A", 4)),
            pm=_pm(),
            run=_run(),
            positions=(_raw_position("Q", 1.0, 0.0),),
        )
    assert planner.last_report() is None


# ----------------------------------------------------------------- property test


def _random_case(rng: random.Random) -> dict[str, Any]:
    book_symbols = rng.sample(POOL, rng.randint(0, 12))
    targets = []
    for symbol in book_symbols:
        price = round(rng.uniform(5.0, 200.0), 2)
        targets.append(
            SignalTarget(
                symbol=symbol,
                side=OrderSide.BUY,
                rank=1,
                signal_value=0.5,
                target_qty=float(rng.randint(-15, 25) * (12 if rng.random() < 0.08 else 1)),
                current_qty=float(rng.randint(-30, 30)),  # stale on purpose
                reference_price=price,
            )
        )
    book = SignalBook(
        targets=tuple(targets),
        scope=tuple(book_symbols),
        rebalance_due=rng.random() < 0.6,
    )
    held_symbols = rng.sample(POOL, rng.randint(0, 10))
    positions = tuple(
        _held(s, rng.choice([-1, 1]) * rng.randint(1, 30), mark=round(rng.uniform(1, 200), 2))
        for s in held_symbols
    )
    pause = rng.random() < 0.15
    rulings = []
    for symbol in rng.sample(POOL, rng.randint(0, 5)):
        if rng.random() < 0.7:
            rulings.append(VetoRuling(symbol=symbol, ruling=Ruling.ACCEPT))
        else:
            rulings.append(
                VetoRuling(
                    symbol=symbol, ruling=Ruling.OVERRIDE, override_code=OverrideCode.EVIDENCE_STALE
                )
            )
    pm = PmDecision(
        veto_rulings=tuple(rulings),
        gross_scale=rng.choice([1.0, 0.5, 0.0]),
        pause=pause,
        pause_code=PauseCode.OPERATIONAL if pause else None,
    )
    return {
        "book": book,
        "pm": pm,
        "positions": positions,
        "run": _run(rng.choice([SESSION, NOV_27])),
    }


def test_many_seeded_cases_never_produce_a_plan_the_s4_audit_rejects() -> None:
    settings = Settings()
    outcomes = {"plan": 0, "refused": 0, "paused": 0, "scaled": 0, "vetoed": 0, "hold": 0}
    for seed in range(400):
        case = _random_case(random.Random(seed))
        book, pm, run, positions = case["book"], case["pm"], case["run"], case["positions"]
        try:
            plan, report = plan_orders(book, pm, run, positions, settings, NOW)
        except CycleStop as exc:
            assert exc.reason == "data_quality"
            outcomes["refused"] += 1
            continue
        assert _s4_audit_violations(book, pm, run, positions, plan) == [], f"seed {seed}"
        assert list(plan.intents) == sorted(
            plan.intents, key=lambda intent: (not intent.is_reduce_only, intent.symbol)
        )
        again, _ = plan_orders(
            replace(book, targets=tuple(reversed(book.targets))),
            pm,
            run,
            tuple(reversed(positions)),
            settings,
            NOW + timedelta(minutes=seed),
        )
        assert [i.intent_id for i in again.intents] == [i.intent_id for i in plan.intents]
        outcomes["plan"] += 1
        outcomes["paused"] += report.paused
        outcomes["scaled"] += pm.gross_scale < 1.0
        outcomes["vetoed"] += bool(plan.applied.accepted_vetoes)
        outcomes["hold"] += not book.rebalance_due
    # The sample must actually exercise plans, pauses, scales, vetoes and hold days.
    assert all(count > 0 for count in outcomes.values()), outcomes


# ----------------------------------------------------------------- protocol surface


def test_plan_is_frozen_and_report_is_deterministic_data() -> None:
    plan, report = _plan(_book(_target("A", 4)), _pm(accepted=("A",)))
    assert plan.intents == ()
    assert report == PlannerReport(mode=DayMode.REBALANCE, paused=False)
    with pytest.raises(AttributeError):
        report.paused = True  # type: ignore[misc]


@pytest.mark.parametrize("pause", [False, True])
def test_invalid_settings_are_refused_even_with_an_empty_book(pause: bool) -> None:
    with pytest.raises(CycleStop) as exc:
        _plan(_book(), _pm(pause=pause), settings=_settings(max_single_order_notional=0))
    assert exc.value.reason == "data_quality"


def test_pause_does_not_hide_oversized_deltas_or_overcap_broker_holdings() -> None:
    with pytest.raises(CycleStop) as exc:
        _plan(_book(_target("BIG", 101)), _pm(pause=True))
    assert exc.value.reason == "data_quality"
    held = tuple(_held(f"H{n:03d}", 5) for n in range(101))
    with pytest.raises(CycleStop) as exc:
        _plan(_book(), _pm(pause=True), positions=held)
    assert exc.value.reason == "data_quality"


@pytest.mark.parametrize("quantity", [5e-10, -5e-10])
def test_nonzero_residual_exit_is_kept_on_rebalance(quantity: float) -> None:
    plan, report = _plan(_book(), positions=(_held("DUST", quantity),))
    (intent,) = plan.intents
    assert intent.current_qty == quantity
    assert intent.target_qty == 0
    assert intent.delta_qty == -quantity
    assert report.below_minimum == ()


def test_residual_below_domain_tolerance_is_reported_as_mode_dropped_on_hold() -> None:
    plan, report = _plan(_book(rebalance_due=False), positions=(_held("DUST", 5e-10),))
    assert plan.intents == ()
    assert report.mode_dropped == ("DUST",)


def test_nonzero_residual_still_counts_toward_projected_position_limit() -> None:
    with pytest.raises(CycleStop) as exc:
        _plan(
            _book(rebalance_due=False),
            positions=(_held("DUST", 5e-10),),
            settings=_settings(max_positions=0),
        )
    assert exc.value.reason == "data_quality"


def test_new_shorts_share_the_opening_group_not_the_exit_group() -> None:
    book = _book(_target("ASHORT", -5), _target("BBUY", 5), _target("ZCOVER", 0))
    plan, _ = _plan(book, positions=(_held("ZCOVER", -5),))
    assert [intent.symbol for intent in plan.intents] == ["ZCOVER", "ASHORT", "BBUY"]


# ----------------------------------------------------------------- oversized reductions


def _slice_id(symbol: str, target: float, current: float) -> str:
    return deterministic_intent_id(
        strategy_id="planner-test",
        strategy_hash="c" * 64,
        symbol=symbol,
        planned_execution_date=SESSION,
        target_qty=target,
        current_qty=current,
    )


def test_oversized_long_full_exit_is_sliced_to_the_permitted_maximum() -> None:
    plan, report = _plan(_book(), positions=(_held("LONG", 150, mark=100.0),))
    (intent,) = plan.intents
    assert intent.target_qty == 50.0
    assert intent.delta_qty == -100.0
    assert intent.side is OrderSide.SELL
    assert intent.notional == 10_000.0
    assert intent.is_reduce_only
    assert intent.intent_id == _slice_id("LONG", 50.0, 150.0)
    assert report.slices == (
        SliceRecord(symbol="LONG", requested_qty=150.0, emitted_qty=100.0, reference_price=100.0),
    )


def test_oversized_short_full_exit_is_sliced_to_a_buy_within_the_maximum() -> None:
    plan, _ = _plan(_book(), positions=(_held("SHORT", -150, mark=100.0),))
    (intent,) = plan.intents
    assert intent.target_qty == -50.0
    assert intent.delta_qty == 100.0
    assert intent.side is OrderSide.BUY
    assert intent.notional == 10_000.0
    assert intent.intent_id == _slice_id("SHORT", -50.0, -150.0)


def test_oversized_partial_reduction_toward_book_target_is_capped_and_recorded() -> None:
    plan, report = _plan(_book(_target("X", 20)), positions=(_held("X", 150, mark=100.0),))
    (intent,) = plan.intents
    assert intent.target_qty == 50.0
    assert intent.reason == "rebalance"
    assert report.slices[0].requested_qty == 130.0
    assert report.slices[0].emitted_qty == 100.0


def test_oversized_slice_keeps_an_unrelated_opening_in_the_same_plan() -> None:
    plan, _ = _plan(_book(_target("NEW", 5)), positions=(_held("LONG", 150, mark=100.0),))
    assert [(i.symbol, i.target_qty) for i in plan.intents] == [("LONG", 50.0), ("NEW", 5.0)]
    assert all(i.notional <= 10_000.0 for i in plan.intents)


def test_residual_after_a_slice_closes_in_the_next_session_unsliced() -> None:
    plan, report = _plan(_book(), positions=(_held("LONG", 50, mark=100.0),))
    (intent,) = plan.intents
    assert intent.target_qty == 0.0
    assert intent.delta_qty == -50.0
    assert report.slices == ()


def test_oversized_open_or_add_is_still_refused_not_sliced() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("BIG", 150, price=100.0)))
    with pytest.raises(CycleStop):
        _plan(_book(_target("BIG", 200, price=100.0)), positions=(_held("BIG", 10),))


def test_awkward_price_cap_never_exceeds_the_maximum() -> None:
    plan, _ = _plan(_book(), positions=(_held("AWK", 500, mark=33.33),))
    (intent,) = plan.intents
    assert intent.target_qty == 200.0
    assert intent.notional <= 10_000.0
    assert (300 + 1) * 33.33 > 10_000.0


def test_fractional_holding_is_sliced_on_the_share_grid_without_crossing_zero() -> None:
    plan, _ = _plan(_book(), positions=(_held("FRAC", 150.5, mark=100.0),))
    (intent,) = plan.intents
    assert intent.quantity == pytest.approx(100.0, abs=1e-6)
    assert intent.quantity <= 100.0 and intent.notional <= 10_000.0
    assert intent.target_qty == pytest.approx(50.5, abs=1e-6)
    assert intent.is_reduce_only


def test_unplaceable_slice_is_recorded_and_the_holding_still_counts() -> None:
    plan, report = _plan(
        _book(), positions=(_held("EXP", 2, mark=20_000.0),), settings=_settings(max_positions=1)
    )
    assert plan.intents == ()
    assert report.slices == (
        SliceRecord(symbol="EXP", requested_qty=2.0, emitted_qty=0.0, reference_price=20_000.0),
    )
    assert report.dropped == (
        DroppedIntent(
            symbol="EXP", quantity=2.0, reference_price=20_000.0, reason="unplaceable_slice"
        ),
    )


def test_report_json_lists_slices_and_dropped_candidates_with_reasons() -> None:
    book = _book(_target("LONG", 0), _target("NEW", 5), rebalance_due=False)
    _, report = _plan(book, positions=(_held("LONG", 150, mark=100.0), _held("ODD", 1, mark=3.0)))
    data = report.to_json()
    assert data["slices"] == [
        {"symbol": "LONG", "requested_qty": 150.0, "emitted_qty": 100.0, "reference_price": 100.0}
    ]
    assert data["dropped"] == [
        {"symbol": "NEW", "quantity": 5.0, "reference_price": 100.0, "reason": "mode"}
    ]
    assert data["mode"] == "hold" and data["paused"] is False


def test_randomized_oversized_books_always_pass_the_audit_and_stay_within_the_cap() -> None:
    settings = Settings()
    maximum = settings.risk.max_single_order_notional
    sliced = refused = 0
    for seed in range(200):
        rng = random.Random(1000 + seed)
        symbols = rng.sample(POOL, rng.randint(1, 8))
        positions = tuple(
            _held(
                s,
                rng.choice([-1, 1]) * round(rng.uniform(1, 400), rng.choice([0, 2])),
                mark=round(rng.uniform(15, 300), 2),
            )
            for s in symbols
        )
        book = _book(
            *(
                _target(
                    s,
                    rng.randint(-5, 5) * (1 if rng.random() < 0.5 else 0),
                    price=round(rng.uniform(15, 300), 2),
                )
                for s in symbols[: rng.randint(0, len(symbols))]
            ),
            rebalance_due=rng.random() < 0.5,
        )
        pm = _pm(rng.choice([1.0, 0.5, 0.0]))
        try:
            plan, report = plan_orders(book, pm, _run(), positions, settings, NOW)
        except CycleStop:
            refused += 1
            continue
        assert _s4_audit_violations(book, pm, _run(), positions, plan, maximum) == [], seed
        for intent in plan.intents:
            if intent.is_reduce_only:
                assert intent.notional <= maximum, seed
        sliced += len(report.slices) > 0
    assert sliced > 0


# ----------------------------------------------------------------- flat rows and marks


def test_flat_rows_ignore_zero_and_null_marks() -> None:
    positions = (_raw_position("ZERO", 0.0, None), _raw_position("FLAT", 0.0, 0.0))
    plan, _ = _plan(_book(_target("A", 10)), positions=positions)
    assert _symbols_and_qty(plan) == {"A": 10.0}


@pytest.mark.parametrize(
    "positions",
    [
        (_raw_position("Z", 0.0, None), _raw_position("Z", 0.0, None)),
        (_held("Z", 0.0), _held("Z", 5.0)),
        (_raw_position("Q", math.nan, None),),
    ],
)
def test_flat_rows_still_reject_duplicates_and_invalid_quantities(positions) -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1)), positions=positions)


def test_held_row_with_null_mark_is_refused() -> None:
    with pytest.raises(CycleStop):
        _plan(_book(_target("A", 1)), positions=(_raw_position("Q", 3.0, None),))


def test_flat_row_mark_does_not_price_the_flat_name() -> None:
    plan, _ = _plan(_book(), positions=(_held("FLAT", 0.0, mark=42.0),))
    assert plan.intents == ()


def test_full_exit_below_quantity_tolerance_does_not_fail_the_plan_on_notional() -> None:
    plan, report = _plan(_book(_target("NEW", 5)), positions=(_held("DUST", 5e-10, mark=1e15),))
    assert [intent.symbol for intent in plan.intents] == ["NEW"]
    assert report.dropped[0].symbol == "DUST"
    assert report.dropped[0].reason == "unplaceable_slice"


def test_unrepresentable_float_slice_is_reported_without_iterating_over_the_holding() -> None:
    plan, report = _plan(_book(_target("NEW", 5)), positions=(_held("HUGE", 1e20, mark=1.0),))
    assert [intent.symbol for intent in plan.intents] == ["NEW"]
    assert report.dropped[0].reason == "unplaceable_slice"


def test_adapter_report_cannot_be_mutated_through_its_return_value() -> None:
    planner = SettingsOrderPlanner(Settings(), _Clock())
    planner.plan(book=_book(_target("SMALL", 1)), pm=_pm(), run=_run(), positions=())
    before = planner.last_report()
    exposed = planner.last_report()
    exposed["dropped"][0]["quantity"] = 999.0
    exposed["plan_hash"] = "wrong"
    assert planner.last_report() == before


def test_paused_candidates_are_retained_in_the_report() -> None:
    plan, report = _plan(_book(_target("NEW", 5)), _pm(pause=True))
    assert plan.intents == ()
    assert report.dropped == (
        DroppedIntent(symbol="NEW", quantity=5.0, reference_price=100.0, reason="pause"),
    )


# ------------------------------------------------------------ entry freeze (module 06)


def test_entries_frozen_opens_no_flat_name_but_keeps_held_resizes() -> None:
    book = _book(_target("A", 4), _target("B", 8), _target("C", 2, current=10.0))
    plan, report = plan_orders(
        book,
        PmDecision(gross_scale=1.0),
        _run(),
        (_held("C", 10.0),),
        Settings(),
        NOW,
        entries_frozen=True,
    )
    assert _symbols_and_qty(plan) == {"C": 2.0}
    assert plan.intents[0].side is OrderSide.SELL and plan.intents[0].quantity == 8.0
    assert report.entries_frozen is True
    dropped = [(d.symbol, d.reason) for d in report.dropped]
    assert dropped == [("A", "entries_frozen"), ("B", "entries_frozen")]
    assert report.to_json()["entries_frozen"] is True


def test_entries_frozen_defaults_off_and_matches_the_explicit_false() -> None:
    book = _book(_target("A", 4), _target("B", 2))
    implicit, implicit_report = plan_orders(
        book, PmDecision(gross_scale=1.0), _run(), (), Settings(), NOW
    )
    explicit, explicit_report = plan_orders(
        book, PmDecision(gross_scale=1.0), _run(), (), Settings(), NOW, entries_frozen=False
    )
    assert _canonical(implicit) == _canonical(explicit)
    assert implicit_report == explicit_report and implicit_report.entries_frozen is False


@pytest.mark.parametrize("value", [1, 0, "true", None])
def test_entries_frozen_must_be_a_real_bool(value: Any) -> None:
    with pytest.raises(CycleStop, match="entries_frozen"):
        plan_orders(
            _book(_target("A", 4)),
            PmDecision(gross_scale=1.0),
            _run(),
            (),
            Settings(),
            NOW,
            entries_frozen=value,
        )


def test_entries_frozen_pause_reports_the_freeze_without_orders() -> None:
    plan, report = plan_orders(
        _book(_target("A", 4)),
        PmDecision(gross_scale=0.0, pause=True, pause_code="operational"),
        _run(),
        (),
        Settings(),
        NOW,
        entries_frozen=True,
    )
    assert plan.intents == () and report.paused is True and report.entries_frozen is True


def test_settings_order_planner_passes_the_freeze_and_binds_it_to_the_report() -> None:
    planner = SettingsOrderPlanner(Settings(), _Clock())
    plan = planner.plan(
        book=_book(_target("A", 4), _target("C", 2, current=10.0)),
        pm=PmDecision(gross_scale=1.0),
        run=_run(),
        positions=(_held("C", 10.0),),
        entries_frozen=True,
    )
    assert [i.symbol for i in plan.intents] == ["C"]
    report = planner.last_report()
    assert report is not None and report["entries_frozen"] is True
    assert report["plan_hash"] == content_hash(record_to_json(plan, ArtifactType.ORDER_PLAN))
