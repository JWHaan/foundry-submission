"""Execution-time marketable limits (agent review fix 1)."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from foundry.artifacts.records import ApprovedList, ApprovedOrder
from foundry.cloud.execution_contract import PaperAccountContext, build_instructions
from foundry.core.enums import OrderSide
from foundry.domain.order import OrderIntent, PaperOrder
from foundry.domain.risk import RiskDecision
from foundry.ops.pricing import ExecutionPrices, Quote, marketable_limits

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 11, 23, 9, 36, tzinfo=ET)
ACCOUNT = PaperAccountContext(acc_id="12345", market=100, verified_paper=True)


def approved(*orders: tuple[str, OrderSide, float]) -> ApprovedList:
    items = []
    for n, (symbol, side, ref) in enumerate(orders, start=1):
        qty = 4.0 if side is OrderSide.BUY else -4.0
        intent = OrderIntent(
            intent_id=f"intent_{n:024d}",
            strategy_id="s",
            symbol=symbol,
            side=side,
            target_qty=qty,
            current_qty=0.0,
            delta_qty=qty,
            reference_price=ref,
            decision_timestamp=NOW,
            planned_execution_date=NOW.date(),
            reason="test",
        )
        items.append(
            ApprovedOrder(
                order=PaperOrder.from_intent(intent),
                planned_qty=4.0,
                auditor_verdict="approve",
                engine=RiskDecision(
                    intent_id=intent.intent_id, allowed=True, checks=(), blocked_reason=None
                ),
            )
        )
    return ApprovedList(orders=tuple(items))


def quote(symbol: str, bid: float, ask: float, age: timedelta = timedelta(0)) -> Quote:
    return Quote(symbol=symbol, bid=bid, ask=ask, as_of=NOW - age)


def price(book: ApprovedList, quotes: dict[str, Quote]) -> ExecutionPrices:
    return marketable_limits(
        book,
        quotes,
        now=NOW,
        buffer_bps=10,
        collar=0.03,
        max_quote_age=timedelta(minutes=5),
    )


def test_buy_crosses_the_ask_and_sell_crosses_the_bid() -> None:
    book = approved(("AAPL", OrderSide.BUY, 250.0), ("MSFT", OrderSide.SELL, 500.0))
    result = price(
        book, {"AAPL": quote("AAPL", 252.00, 252.10), "MSFT": quote("MSFT", 498.00, 498.20)}
    )
    buy, sell = (o.order.intent_id for o in book.orders)
    assert result.prices[buy] == "252.36"  # 252.10 * 1.001 = 252.3621, rounded up
    assert result.prices[sell] == "497.50"  # 498.00 * 0.999 = 497.502, rounded down
    assert result.withheld == {}


@pytest.mark.parametrize(
    ("quotes", "reason"),
    [
        ({}, "no_quote"),
        ({"AAPL": quote("AAPL", 250.0, 250.1, age=timedelta(minutes=6))}, "stale_quote"),
        ({"AAPL": quote("AAPL", 250.2, 250.1)}, "bad_quote"),
        ({"AAPL": quote("AAPL", 0.0, 250.1)}, "bad_quote"),
        ({"AAPL": quote("AAPL", 259.0, 259.1)}, "price_collar"),  # +3.6% gap: not chased
    ],
)
def test_unusable_quotes_withhold_the_order(quotes: dict[str, Quote], reason: str) -> None:
    book = approved(("AAPL", OrderSide.BUY, 250.0))
    result = price(book, quotes)
    assert result.prices == {}
    assert result.withheld == {book.orders[0].order.intent_id: reason}


def test_instructions_use_limits_and_omit_withheld_orders() -> None:
    book = approved(("AAPL", OrderSide.BUY, 250.0), ("MSFT", OrderSide.BUY, 500.0))
    result = price(book, {"AAPL": quote("AAPL", 250.0, 250.1)})
    batch = build_instructions(book, ACCOUNT, limit_prices=result.prices)
    assert [i.text for i in batch.instructions] == [book.orders[0].order.intent_id]
    assert batch.instructions[0].price == "250.36"


def test_limit_prices_ignores_unapproved_intents() -> None:
    book = approved(("AAPL", OrderSide.BUY, 250.0))
    batch = build_instructions(book, ACCOUNT, limit_prices={"intent_rogue": "1.00"})
    assert batch.instructions == () and not batch.rejected


def test_stored_prices_round_trip() -> None:
    book = approved(("AAPL", OrderSide.BUY, 250.0))
    result = price(book, {"AAPL": quote("AAPL", 250.0, 250.1)})
    assert ExecutionPrices.from_json(result.as_json()) == result
