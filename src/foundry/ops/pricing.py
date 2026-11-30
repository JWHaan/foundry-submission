"""Execution-time limit prices for approved orders.

Orders are planned and audited before the open, so their ``reference_price`` is
the previous close. A limit at the previous close fills only when the market
comes back to it, which after an overnight gap leaves much of the book unfilled.

At S7 each approved order is priced from a fresh quote as a marketable limit:
buys at the ask plus a small buffer, sells at the bid minus it. Two guards keep
this from turning into chasing:

- the quote must be fresh (``max_quote_age``) and sane (positive, not crossed);
- the limit must stay within ``collar`` of the audited reference price. An
  order outside the collar is withheld for the session, not repriced further.

The result is recorded before any placement and reused on restart, so the
gate's contract (and its durable claims) never change mid-session.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from foundry.artifacts.records import ApprovedList
from foundry.core.enums import OrderSide

_CENT = Decimal("0.01")


@dataclass(frozen=True, slots=True, kw_only=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    as_of: datetime

    def __post_init__(self) -> None:
        if self.as_of.tzinfo is None or self.as_of.utcoffset() is None:
            raise ValueError("quote timestamp must be timezone-aware")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionPrices:
    """Limit price per priced intent, and the reason each other intent is withheld."""

    prices: Mapping[str, str]
    withheld: Mapping[str, str]
    quotes: Mapping[str, Mapping[str, object]]
    computed_at: str

    def withhold(self, intent_id: str, reason: str) -> ExecutionPrices:
        """The same prices with one priced intent withheld for ``reason``."""

        if intent_id not in self.prices:
            raise ValueError(f"{intent_id} has no execution price to withhold")
        return ExecutionPrices(
            prices={k: v for k, v in self.prices.items() if k != intent_id},
            withheld={**self.withheld, intent_id: reason},
            quotes=self.quotes,
            computed_at=self.computed_at,
        )

    def as_json(self) -> dict[str, object]:
        return {
            "prices": dict(self.prices),
            "withheld": dict(self.withheld),
            "quotes": {k: dict(v) for k, v in self.quotes.items()},
            "computed_at": self.computed_at,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, object]) -> ExecutionPrices:
        prices = raw["prices"]
        withheld = raw["withheld"]
        quotes = raw["quotes"]
        if not isinstance(prices, Mapping) or not isinstance(withheld, Mapping):
            raise ValueError("stored execution prices are malformed")
        if not isinstance(quotes, Mapping):
            raise ValueError("stored execution quotes are malformed")
        return cls(
            prices={str(k): str(v) for k, v in prices.items()},
            withheld={str(k): str(v) for k, v in withheld.items()},
            quotes={str(k): dict(v) for k, v in quotes.items()},
            computed_at=str(raw["computed_at"]),
        )


def marketable_limits(
    approved: ApprovedList,
    quotes: Mapping[str, Quote],
    *,
    now: datetime,
    buffer_bps: int,
    collar: float,
    max_quote_age: timedelta,
) -> ExecutionPrices:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("pricing time must be timezone-aware")
    buffer = Decimal(buffer_bps) / Decimal(10_000)
    prices: dict[str, str] = {}
    withheld: dict[str, str] = {}
    seen: dict[str, Mapping[str, object]] = {}
    for item in approved.orders:
        order = item.order
        quote = quotes.get(order.symbol)
        if quote is None:
            withheld[order.intent_id] = "no_quote"
            continue
        seen[order.symbol] = {
            "bid": quote.bid,
            "ask": quote.ask,
            "as_of": quote.as_of.isoformat(),
        }
        age = now - quote.as_of
        if age < timedelta(0) or age > max_quote_age:
            withheld[order.intent_id] = "stale_quote"
            continue
        if not (
            math.isfinite(quote.bid) and math.isfinite(quote.ask) and 0 < quote.bid <= quote.ask
        ):
            withheld[order.intent_id] = "bad_quote"
            continue
        try:
            if order.side is OrderSide.BUY:
                limit = (Decimal(str(quote.ask)) * (1 + buffer)).quantize(
                    _CENT, ROUND_CEILING
                )
            else:
                limit = (Decimal(str(quote.bid)) * (1 - buffer)).quantize(
                    _CENT, ROUND_FLOOR
                )
            reference = Decimal(str(order.reference_price))
            collared = limit <= 0 or abs(limit / reference - 1) > Decimal(str(collar))
        except (ArithmeticError, ValueError):
            withheld[order.intent_id] = "bad_quote"
            continue
        if collared:
            withheld[order.intent_id] = "price_collar"
            continue
        prices[order.intent_id] = format(limit, "f")
    return ExecutionPrices(
        prices=prices, withheld=withheld, quotes=seen, computed_at=now.isoformat()
    )


__all__ = ["ExecutionPrices", "Quote", "marketable_limits"]
