"""US paper instructions; the caller must independently verify the account against broker truth."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from foundry.artifacts.records import ApprovedList
from foundry.core.enums import OrderSide
from foundry.domain.order import PaperOrder
from foundry.domain.symbol import (
    CanonicalSymbol,
    SymbolNormalizationCode,
    SymbolNormalizationError,
)

PLACE_TOOL = "sim_trade_input_order"
CANCEL_TOOL = "sim_trade_cancel_order"
US_MARKET = 100


def identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a nonblank, unpadded string")
    if any(not c.isprintable() for c in value):
        raise ValueError(f"{name} contains control characters")
    return value


def intent_text(value: Any) -> str:
    # A deliberately closed linkage grammar; never trim, truncate or repair an ID.
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value) is None:
        raise ValueError("text must be an exact ASCII intent ID of at most 100 bytes")
    return value


def us_symbol(value: Any) -> str:
    """The broker wire form (``US.BRK.B``) of any accepted ticker notation.

    Class shares are formattable: keeping them out of the book is a policy
    decision made in signals/book.py, not a parse failure here.
    """

    return CanonicalSymbol.parse(value).broker


def positive_decimal(value: Any, name: str) -> Decimal:
    if not isinstance(value, str) or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None:
        raise ValueError(f"{name} must be a positive finite decimal string")
    number = Decimal(value)
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return number


def _decimal_string(value: Any, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise ValueError(f"approved {name} must be numeric")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"approved {name} must be numeric") from None
    if not number.is_finite() or number <= 0:
        raise ValueError(f"approved {name} must be positive and finite")
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class ContractRejectCode(StrEnum):
    """Why one approved order cannot become a paper instruction. Closed vocabulary."""

    BAD_ACCOUNT = "bad_account"
    BAD_SYMBOL = "bad_symbol"
    BAD_INTENT_ID = "bad_intent_id"
    REMARK_MISMATCH = "remark_mismatch"
    UNSUPPORTED_SIDE = "unsupported_side"
    UNSUPPORTED_ORDER_TYPE = "unsupported_order_type"
    BAD_QUANTITY = "bad_quantity"
    BAD_PRICE = "bad_price"


@dataclass(frozen=True, slots=True, kw_only=True)
class ContractRejection:
    """One per-order contract failure: the exact code, tied to its intent."""

    intent_id: str
    code: ContractRejectCode
    detail: str


def validate_contract_order(
    order: PaperOrder, *, account: PaperAccountContext, price: Any
) -> tuple[ContractRejection, ...]:
    """Every per-order check ``build_instructions`` performs, as structured rejections.

    Pre-flight runs this over the approved list before the confirm gate exists so
    one malformed order is withheld with its exact codes instead of crashing the
    batch. The account/market binding is a contract-level check (``PaperAccountContext``
    pins ``market == US_MARKET``); it is re-verified here for defence in depth.
    Intraday constraints are construction-fixed (``order_trade_time_type == 1``).
    """

    intent_id = order.intent_id if isinstance(order.intent_id, str) else ""

    def reject(code: ContractRejectCode, detail: str) -> ContractRejection:
        return ContractRejection(intent_id=intent_id, code=code, detail=detail)

    rejections: list[ContractRejection] = []
    if type(account) is not PaperAccountContext or account.market != US_MARKET:
        rejections.append(reject(ContractRejectCode.BAD_ACCOUNT, "unverified paper account"))
    try:
        CanonicalSymbol.parse(order.symbol)
    except SymbolNormalizationError as exc:
        detail = (
            str(exc) if exc.code is SymbolNormalizationCode.NOT_A_STRING else exc.code.value
        )
        rejections.append(reject(ContractRejectCode.BAD_SYMBOL, detail))
    try:
        intent_text(order.intent_id)
    except ValueError as exc:
        rejections.append(reject(ContractRejectCode.BAD_INTENT_ID, str(exc)))
    if order.remark != order.intent_id:
        rejections.append(
            reject(ContractRejectCode.REMARK_MISMATCH, "approved remark must equal intent_id")
        )
    if order.side is not OrderSide.BUY and order.side is not OrderSide.SELL:
        rejections.append(
            reject(ContractRejectCode.UNSUPPORTED_SIDE, "approved side must be BUY or SELL")
        )
    if order.order_type != "NORMAL":
        rejections.append(
            reject(
                ContractRejectCode.UNSUPPORTED_ORDER_TYPE,
                "only NORMAL -> limit (1) orders have a supported contract",
            )
        )
    try:
        _decimal_string(order.quantity, "qty")
    except ValueError as exc:
        rejections.append(reject(ContractRejectCode.BAD_QUANTITY, str(exc)))
    try:
        _decimal_string(price, "price")
    except ValueError as exc:
        rejections.append(reject(ContractRejectCode.BAD_PRICE, str(exc)))
    return tuple(rejections)


@dataclass(frozen=True, slots=True, kw_only=True)
class PaperAccountContext:
    acc_id: str
    market: int
    verified_paper: bool

    def __post_init__(self) -> None:
        identifier(self.acc_id, "acc_id")
        if type(self.market) is not int or self.market != US_MARKET:
            raise ValueError("only verified US market 100 is supported")
        if self.verified_paper is not True:
            raise ValueError("harness must explicitly verify the paper account")


@dataclass(frozen=True, slots=True, kw_only=True)
class PaperInstruction:
    acc_id: str
    market: int
    symbol: str
    order_side: int
    order_type: int
    qty: str
    price: str
    order_trade_time_type: int
    text: str

    def __post_init__(self) -> None:
        identifier(self.acc_id, "acc_id")
        for name, allowed in (
            ("market", (US_MARKET,)),
            ("order_side", (1, 2)),
            ("order_type", (1,)),
            ("order_trade_time_type", (1,)),
        ):
            value = getattr(self, name)
            if type(value) is not int or value not in allowed:
                raise ValueError(f"{name} must be an integer in {allowed}")
        us_symbol(self.symbol)
        positive_decimal(self.qty, "qty")
        positive_decimal(self.price, "price")
        intent_text(self.text)

    def as_arguments(self) -> dict[str, Any]:
        """Return a detached JSON-ready tool input, not a mutable approval."""
        return asdict(self)


_TICK = Decimal("0.01")
_SUB_DOLLAR_TICK = Decimal("0.0001")


def _wire_price(side: OrderSide, value: Any) -> Decimal:
    """The limit price on the broker wire: numeric, finite, positive, tick-aligned.

    Prices at or above one dollar trade on the cent grid; sub-dollar names on the
    tenth-of-a-cent grid. Rounding is conservative — a buy is never priced above
    and a sell never below the computed limit — so normalization cannot create an
    order more aggressive than the approved intent.
    """

    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("execution limit price must be numeric") from None
    if not number.is_finite() or number <= 0:
        raise ValueError("execution limit price must be positive and finite")
    tick = _TICK if number >= 1 else _SUB_DOLLAR_TICK
    rounding = ROUND_FLOOR if side is OrderSide.BUY else ROUND_CEILING
    normalized = number.quantize(tick, rounding=rounding)
    if normalized <= 0:
        raise ValueError("execution limit price rounds below the tick")
    return normalized


def _wire_qty(value: Any) -> int:
    """The quantity on the broker wire: a positive whole-share lot."""

    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("approved qty must be numeric") from None
    if not number.is_finite() or number <= 0 or number != number.to_integral_value():
        raise ValueError("approved qty must be a positive whole-share lot")
    if number.adjusted() > 18:
        raise ValueError("approved qty exceeds the wire size bound")
    return int(number)


@dataclass(frozen=True, slots=True, kw_only=True)
class InstructionBatch:
    """The gate's build result: broker-ready instructions plus per-order rejects.

    ``rejected`` maps each intent that could not become an instruction to its
    contract rejection codes. A rejected order is withheld — it simply has no
    instruction — never a reason to abort the batch.
    """

    instructions: tuple[PaperInstruction, ...]
    rejected: Mapping[str, str]


def build_instructions(
    approved: ApprovedList,
    account: PaperAccountContext,
    *,
    limit_prices: Mapping[str, str] | None = None,
) -> InstructionBatch:
    """Broker-ready placements for the approved list.

    Without ``limit_prices`` each order is priced at its audited reference price.
    With it, only the approved intents it names are placed, each at its
    execution-time limit; every other approved intent is withheld, and extra
    keys naming non-approved intents are ignored — the caller never has to
    prune the mapping against the withheld set.

    Per-order isolation is total: an order that fails contract validation is
    withheld and its rejection codes are returned in ``rejected``, while every
    valid order still yields an instruction. Nothing here raises on bad input.
    """
    approved_ids = {item.order.intent_id for item in approved.orders}
    placed_ids = (
        approved_ids if limit_prices is None else set(limit_prices) & approved_ids
    )
    instructions: list[PaperInstruction] = []
    rejected: dict[str, str] = {}
    for item in approved.orders:
        order = item.order
        if order.intent_id not in placed_ids:
            continue
        intent_id = order.intent_id if isinstance(order.intent_id, str) else ""
        raw_price: Any = order.reference_price
        if limit_prices is not None:
            try:
                raw_price = Decimal(str(limit_prices[order.intent_id]))
            except InvalidOperation:
                raw_price = limit_prices[order.intent_id]
        rejections = list(
            validate_contract_order(order, account=account, price=raw_price)
        )
        try:
            qty = _wire_qty(order.quantity)
        except (ArithmeticError, ValueError) as exc:
            qty = 0
            if not any(r.code is ContractRejectCode.BAD_QUANTITY for r in rejections):
                rejections.append(
                    ContractRejection(
                        intent_id=intent_id, code=ContractRejectCode.BAD_QUANTITY, detail=str(exc)
                    )
                )
        try:
            wire_price = _wire_price(order.side, raw_price)
        except (ArithmeticError, ValueError):
            wire_price = None
        if wire_price is None and not any(
            r.code is ContractRejectCode.BAD_PRICE for r in rejections
        ):
            rejections.append(
                ContractRejection(
                    intent_id=intent_id,
                    code=ContractRejectCode.BAD_PRICE,
                    detail="execution limit price must be a positive number",
                )
            )
        if rejections:
            key = order.intent_id if isinstance(order.intent_id, str) else intent_id
            rejected[key] = ";".join(sorted({r.code.value for r in rejections}))
            continue
        instructions.append(
            PaperInstruction(
                acc_id=account.acc_id,
                market=account.market,
                symbol=us_symbol(order.symbol),
                order_side=1 if order.side is OrderSide.BUY else 2,
                order_type=1,
                qty=str(qty),
                price=_decimal_string(wire_price, "price"),
                order_trade_time_type=1,
                text=intent_text(order.intent_id),
            )
        )
    return InstructionBatch(instructions=tuple(instructions), rejected=rejected)
