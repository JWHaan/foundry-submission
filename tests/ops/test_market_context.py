"""Seat market context in the cycle: broker rejection history and fail-soft snapshots."""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

from foundry.ops.cycle import CycleRunner, broker_rejections


class _Store:
    def __init__(self, rows: list[dict[str, Any]], payloads: dict[str, dict]) -> None:
        self._rows, self._payloads = rows, payloads

    def rows(self) -> list[dict[str, Any]]:
        return self._rows

    def get(self, artifact_id: str) -> SimpleNamespace:
        return SimpleNamespace(payload=self._payloads[artifact_id])


def _row(run: str, kind: str, art: str, day: str = "2026-11-24") -> dict[str, Any]:
    return {"run_id": run, "artifact_type": kind, "artifact_id": art, "cycle_date": day}


def test_broker_rejections_map_intents_to_symbols_and_skip_the_current_run() -> None:
    store = _Store(
        [
            _row("r1", "order_plan", "p1"),
            _row("r1", "execution_report", "e1"),
            _row("now", "order_plan", "p2"),
            _row("now", "execution_report", "e2"),
        ],
        {
            "p1": {
                "intents": [
                    {"intent_id": "i1", "symbol": "BXP", "side": "SELL"},
                    {"intent_id": "i2", "symbol": "KO", "side": "BUY"},
                    {"intent_id": "i3", "symbol": "CPT", "side": "SELL"},
                ]
            },
            "e1": {
                "results": [
                    {"intent_id": "i1", "status": "rejected_by_broker", "broker_message": "err"},
                    {"intent_id": "i2", "status": "submitted"},
                    {"intent_id": "i3", "status": "rejected_by_broker"},
                ]
            },
            "p2": {"intents": [{"intent_id": "i9", "symbol": "BXP", "side": "SELL"}]},
            "e2": {"results": [{"intent_id": "i9", "status": "rejected_by_broker"}]},
        },
    )
    out = broker_rejections(store, symbols={"BXP", "KO"}, exclude_run="now")  # type: ignore[arg-type]
    assert out == {
        "BXP": [{"session": "2026-11-24", "side": "SELL", "broker_message": "err"}]
    }


def test_broken_history_is_skipped_not_raised() -> None:
    store = _Store([_row("r1", "execution_report", "missing")], {})
    assert broker_rejections(store, symbols={"BXP"}, exclude_run="x") == {}  # type: ignore[arg-type]


def _runner(runtime: object) -> SimpleNamespace:
    fake = SimpleNamespace(runtime=runtime)
    fake._market_rows = MethodType(CycleRunner._market_rows, fake)
    fake._book_facts = MethodType(CycleRunner._book_facts, fake)
    return fake


def test_market_facts_are_fail_soft() -> None:
    unsupported = _runner(object())
    assert "not supported" in unsupported._book_facts(("AAPL",))["unavailable"]

    def boom(symbols, *, extra_codes=()):
        raise RuntimeError("rate limited")

    failing = _runner(SimpleNamespace(market_snapshot=boom))
    assert "rate limited" in failing._book_facts(("AAPL",))["unavailable"]

    def rows(symbols, *, extra_codes=()):
        return [{"code": "US.AAPL", "last_price": 110.0, "prev_close_price": 100.0}]

    facts = _runner(SimpleNamespace(market_snapshot=rows))._book_facts(
        ("AAPL", "MSFT"), reference_prices={"AAPL": 100.0}
    )
    assert facts["names"]["AAPL"]["gap_pct"] == 10.0
    assert "gap" in facts["names"]["AAPL"]["flags"]
    assert facts["missing"] == ["MSFT"]
