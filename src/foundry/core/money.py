"""Exact decimal conversion and canonical serialisation for ledger money facts."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext

type DecimalInput = int | float | str | Decimal

ZERO_DECIMAL = Decimal("0")
QUANTITY_TOLERANCE_DECIMAL = Decimal("0.000000001")
NOTIONAL_TOLERANCE_DECIMAL = Decimal("0.000001")

# Exact decimal serialisation must never expand a compact hostile exponent into an
# unbounded string. This range is far beyond account money and share quantities.
_MAX_ADJUSTED_EXPONENT = 30
_MIN_ADJUSTED_EXPONENT = -30


def exact_decimal(value: object, name: str) -> Decimal:
    """Return ``value`` as a finite Decimal without binary floating-point arithmetic."""

    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise TypeError(f"{name} must be numeric")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    # Decimal keeps signed zero; canonical numeric identity does not.
    if number == 0:
        return ZERO_DECIMAL
    return number


def canonical_decimal_text(value: object, name: str = "value") -> str:
    """Canonical non-exponent decimal text for one exact numeric value."""

    number = exact_decimal(value, name)
    if number == 0:
        return "0"
    adjusted = number.adjusted()
    if adjusted > _MAX_ADJUSTED_EXPONENT or adjusted < _MIN_ADJUSTED_EXPONENT:
        raise ValueError(f"{name} is outside the supported exact-decimal range")
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def quantized_decimal_text(value: object, places: int = 6, *, name: str = "value") -> str:
    """Canonical text after an explicit decimal quantisation step.

    Fee event identities intentionally quantise broker watermarks to six decimal
    places. Doing it in Decimal keeps that documented tolerance exact instead of
    depending on binary ``round`` and ``repr`` behaviour.
    """

    if type(places) is not int or places < 0:
        raise ValueError("places must be a non-negative integer")
    number = exact_decimal(value, name)
    quantum = Decimal(1).scaleb(-places)
    with localcontext() as context:
        context.prec = 80
        rounded = number.quantize(quantum, rounding=ROUND_HALF_EVEN)
    text = canonical_decimal_text(rounded, name)
    return text if "." in text else text + ".0"


__all__ = [
    "NOTIONAL_TOLERANCE_DECIMAL",
    "QUANTITY_TOLERANCE_DECIMAL",
    "ZERO_DECIMAL",
    "DecimalInput",
    "canonical_decimal_text",
    "exact_decimal",
    "quantized_decimal_text",
]
