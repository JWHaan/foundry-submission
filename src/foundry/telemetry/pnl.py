"""Average-cost P&L rebuilt from the ledger baseline and recorded fills.

Pure functions over the read-only ledger projection: no I/O, no broker calls.

Holdings recorded before the ledger began are seeded from the baseline snapshot at its
``market_price``: realised values are P&L *since the baseline mark*, not the broker's true
cost basis. Each ``FillRow`` is the latest cumulative fill for one broker order. Side comes
from the intent it references, the symbol from that intent, and the average fill price is
``cumulative_notional / cumulative_quantity``. Fills are applied in ``(observed_at,
broker_order_id)`` order. A symbol whose history cannot be fully attributed (a fill with no
observation time, or the baseline plus replayed fills that disagree with the latest broker
positions snapshot, such as a holding the baseline does not cover) is flagged: none of its
orders report realised P&L, the realised total becomes unknown, and ``position_pnl``
refuses to explain its holding.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from foundry.telemetry.reader import LedgerData

#: Tolerance for treating a running quantity as flat.
_QTY_EPSILON = 1e-9
#: Tolerance for matching a book quantity against a snapshot quantity.
_HOLDING_TOLERANCE = 1e-6


@dataclass(frozen=True, slots=True)
class SymbolBook:
    symbol: str
    qty: float
    avg_cost: float | None
    attributable: bool


@dataclass(frozen=True, slots=True)
class CostBook:
    books: dict[str, SymbolBook]
    realized_by_order: dict[str, float | None]
    realized_total: float | None
    fees_total: float | None
    unattributed_fills: bool


@dataclass(slots=True)
class _Position:
    qty: float = 0.0
    avg: float | None = None
    attributable: bool = True


def _apply(pos: _Position, delta: float, price: float) -> float | None:
    """Apply one signed fill; return the realised amount of its closing part, else None."""

    old = pos.qty
    if abs(old) <= _QTY_EPSILON:
        pos.qty, pos.avg = delta, price
        return None
    if (old > 0) == (delta > 0):
        size = abs(old) + abs(delta)
        base = pos.avg if pos.avg is not None else price
        pos.avg = (abs(old) * base + abs(delta) * price) / size
        pos.qty = old + delta
        return None

    avg = pos.avg if pos.avg is not None else price
    closing = min(abs(delta), abs(old))
    realised = (price - avg) * closing if old > 0 else (avg - price) * closing
    remainder = abs(delta) - closing
    if remainder > _QTY_EPSILON:
        # Crosses through zero: the remainder opens a new position at the fill price.
        pos.qty = math.copysign(remainder, delta)
        pos.avg = price
    else:
        new = old + delta
        if abs(new) <= _QTY_EPSILON:
            pos.qty, pos.avg = 0.0, None
        else:
            pos.qty = new  # reducing: average cost is unchanged
    return realised


def build_cost_book(ledger: LedgerData | None) -> CostBook | None:
    if ledger is None:
        return None

    intents = {intent.intent_id: intent for intent in ledger.intents}
    positions: dict[str, _Position] = {}
    if ledger.baseline is not None:
        # Pre-ledger holdings are costed at the baseline's market price, so realised
        # P&L is measured since the baseline mark rather than true broker cost.
        for row in ledger.baseline.positions:
            if row.market_price <= 0:
                # A zero/negative mark is not a cost basis; leave the symbol out
                # of the seeded book so the holdings check flags it unattributable.
                continue
            positions[row.symbol] = _Position(qty=row.quantity, avg=row.market_price)
    realised: dict[str, float | None] = {}
    unattributed = False
    cost_unknown = False
    pending: list[tuple[datetime, str, float, float, str]] = []

    for fill in ledger.fills:
        quantity = fill.cumulative_quantity
        if not (math.isfinite(quantity) and quantity > 0):
            continue
        intent = intents.get(fill.intent_id)
        if intent is None:
            unattributed = True  # the symbol is unknown, so nothing can be attributed
            continue
        pos = positions.setdefault(intent.symbol, _Position())
        realised.setdefault(fill.broker_order_id, None)
        if fill.observed_at is None:
            unattributed = True
            pos.attributable = False
            continue
        price = fill.cumulative_notional / quantity
        if not math.isfinite(price):
            unattributed = True
            pos.attributable = False
            continue
        sign = 1.0 if intent.side == "buy" else -1.0
        pending.append(
            (fill.observed_at, fill.broker_order_id, sign * quantity, price, intent.symbol)
        )

    pending.sort(key=lambda item: (item[0], item[1]))
    orders_by_symbol: dict[str, list[str]] = {}
    for _observed, order, delta, price, symbol in pending:
        pos = positions[symbol]
        orders_by_symbol.setdefault(symbol, []).append(order)
        closed = _apply(pos, delta, price)
        realised[order] = closed

    # A holding the broker snapshot reports differently from the baseline plus replayed
    # fills (for example shares the baseline does not cover) is not explained by the record.
    if ledger.snapshot is not None:
        held = {p.symbol: p.quantity for p in ledger.snapshot.positions}
        for symbol, pos in positions.items():
            if abs(pos.qty - held.get(symbol, 0.0)) > _HOLDING_TOLERANCE:
                pos.attributable = False

    # Strict rule: once a symbol's history is not fully explained, any of its orders may have
    # been a closing trade at an unknown cost, so none of its realised values are published.
    for symbol, pos in positions.items():
        if pos.attributable:
            continue
        for order in orders_by_symbol.get(symbol, ()):
            realised[order] = None
            cost_unknown = True

    books = {
        symbol: SymbolBook(
            symbol=symbol,
            qty=pos.qty,
            avg_cost=pos.avg if abs(pos.qty) > _QTY_EPSILON else None,
            attributable=pos.attributable,
        )
        for symbol, pos in positions.items()
    }
    realised_total: float | None
    if cost_unknown:
        realised_total = None
    else:
        realised_total = sum(value for value in realised.values() if value is not None) + 0.0

    fees = [fee.amount for fee in ledger.fees]
    fees_total = sum(fees) + 0.0 if fees else None

    return CostBook(
        books=books,
        realized_by_order=realised,
        realized_total=realised_total,
        fees_total=fees_total,
        unattributed_fills=unattributed,
    )


def position_pnl(
    book: CostBook | None, symbol: str, snapshot_qty: float, mark: float
) -> tuple[float | None, float | None]:
    """(avg_price, unrealised_pnl) for one snapshot position, or (None, None) unless the whole
    holding is explained by recorded fills: book exists, symbol attributable, and abs(book qty -
    snapshot_qty) <= 1e-6. unrealised = (mark - avg_cost) * qty, which is sign-correct for shorts
    (qty negative). avg_price is the (positive) average cost."""

    if book is None or not math.isfinite(snapshot_qty):
        return None, None
    entry = book.books.get(symbol)
    if entry is None or not entry.attributable or entry.avg_cost is None:
        return None, None
    if abs(entry.qty - snapshot_qty) > _HOLDING_TOLERANCE:
        return None, None
    avg = entry.avg_cost
    if not math.isfinite(mark):
        return avg, None
    return avg, (mark - avg) * entry.qty
