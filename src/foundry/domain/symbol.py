"""Canonical US ticker identity; one parse for every surface notation.

Three ticker grammars used to coexist: the broker reader accepted
``[A-Z][A-Z0-9]*(.|-)[A-Z0-9]+`` suffixes, the paper contract forbade dots, and
the seat runner allowed only single-letter suffixes. Every inbound symbol now
parses once into ``CanonicalSymbol``: a base ticker plus an optional class
suffix (``BF.B`` -> base ``BF``, class ``B``).

- ``.bare`` is the canonical domain form used by books, plans, intents and the
  ledger: ``BF.B``.
- ``.broker`` is the wire form the Moomoo order and quote tools take:
  ``US.BF.B`` (the broker grammar accepts dots).
- ``.yahoo`` is the market-data form: ``BF-B``.

Normalisation is total: whitespace and case variants, ``/`` and ``-`` class
separators, and one ``US.`` market prefix are folded into the canonical form.
Anything malformed is refused at construction with a ``SymbolNormalizationError``
carrying a closed code — never a bare regex ValueError, so a bad order is a
typed rejection, not a crash.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from foundry.core.errors import FoundryError

#: Longest canonical bare form accepted (``BRK.B`` is 5; the telemetry Symbol
#: contract allows 15 including the separator).
MAX_BARE_LENGTH = 15

#: The one market prefix this domain supports; every other observed Moomoo
#: market prefix is an explicit non-US rejection, not a malformed symbol.
US_PREFIX = "US."
NON_US_PREFIXES = ("HK.", "JP.", "SH.", "SZ.", "SG.", "AU.", "MY.")

_BASE = re.compile(r"[A-Z][A-Z0-9]*")
_SUFFIX = re.compile(r"[A-Z0-9]+")
#: Market prefixes must never survive as a ticker base (``US.US.AAPL``).
_RESERVED_BASES = frozenset({"US"} | {p.rstrip(".") for p in NON_US_PREFIXES})
#: Class separators seen across feeds, order tools and vendor tickers.
_SEPARATOR = re.compile(r"[./-]")


class SymbolNormalizationCode(StrEnum):
    """Why a raw symbol cannot become a CanonicalSymbol. Closed vocabulary."""

    NOT_A_STRING = "not_a_string"
    EMPTY = "empty"
    NON_US_MARKET = "non_us_market"
    BAD_CHARACTERS = "bad_characters"
    MULTI_SUFFIX = "multi_suffix"
    TOO_LONG = "too_long"


class SymbolNormalizationError(FoundryError, ValueError):
    """A raw symbol failed normalization; ``code`` is the closed reason."""

    def __init__(self, code: SymbolNormalizationCode, detail: str = "") -> None:
        super().__init__(detail or code.value)
        self.code = code


@dataclass(frozen=True, slots=True)
class CanonicalSymbol:
    """A US-listed ticker: ``base`` plus an optional class ``suffix``."""

    base: str
    suffix: str | None = None

    def __post_init__(self) -> None:
        if type(self.base) is not str or _BASE.fullmatch(self.base) is None:
            raise SymbolNormalizationError(
                SymbolNormalizationCode.BAD_CHARACTERS,
                "symbol base must start with a letter and use letters/digits only",
            )
        if self.suffix is not None and (
            type(self.suffix) is not str or _SUFFIX.fullmatch(self.suffix) is None
        ):
            raise SymbolNormalizationError(
                SymbolNormalizationCode.BAD_CHARACTERS,
                "symbol class suffix must use letters/digits only",
            )
        if len(self.bare) > MAX_BARE_LENGTH:
            raise SymbolNormalizationError(
                SymbolNormalizationCode.TOO_LONG, "symbol exceeds the canonical length"
            )

    @classmethod
    def parse(cls, value: Any) -> CanonicalSymbol:
        """Fold any inbound notation into the canonical base + suffix form."""

        if not isinstance(value, str):
            raise SymbolNormalizationError(SymbolNormalizationCode.NOT_A_STRING)
        text = value.strip().upper()
        if not text:
            raise SymbolNormalizationError(SymbolNormalizationCode.EMPTY)
        if any(text.startswith(prefix) for prefix in NON_US_PREFIXES):
            raise SymbolNormalizationError(
                SymbolNormalizationCode.NON_US_MARKET, "only US-listed symbols are supported"
            )
        if text.startswith(US_PREFIX):
            text = text[len(US_PREFIX) :]
            if not text:
                raise SymbolNormalizationError(SymbolNormalizationCode.EMPTY)
        segments = _SEPARATOR.split(text)
        if any(not segment for segment in segments):
            raise SymbolNormalizationError(
                SymbolNormalizationCode.BAD_CHARACTERS, "symbol has an empty segment"
            )
        if len(segments) > 2:
            raise SymbolNormalizationError(
                SymbolNormalizationCode.MULTI_SUFFIX, "symbol has more than one class suffix"
            )
        # A venue code is only a recursive prefix when another segment follows it
        # (``US.US.AAPL``, ``US.HK.700``). A lone base such as ``JP`` (Jefferson-Pilot,
        # in the point-in-time S&P membership) is a real ticker; rejecting it made the
        # whole membership file unloadable and stopped data preparation (11-24).
        if segments[0] == "US" or (len(segments) == 2 and segments[0] in _RESERVED_BASES):
            raise SymbolNormalizationError(
                SymbolNormalizationCode.BAD_CHARACTERS,
                "symbol base is a reserved market prefix",
            )
        return cls(base=segments[0], suffix=segments[1] if len(segments) == 2 else None)

    @property
    def bare(self) -> str:
        """Canonical domain form: ``BF.B``."""

        return f"{self.base}.{self.suffix}" if self.suffix is not None else self.base

    @property
    def broker(self) -> str:
        """Moomoo order/quote wire form: ``US.BF.B``."""

        return f"{US_PREFIX}{self.bare}"

    @property
    def yahoo(self) -> str:
        """Vendor market-data form: ``BF-B`` (Yahoo uses hyphens for classes)."""

        return self.bare.replace(".", "-")

    @property
    def is_class_share(self) -> bool:
        """True when the ticker carries a class suffix (``BRK.B``, ``BF.B``)."""

        return self.suffix is not None

    def __str__(self) -> str:
        return self.bare


def canonical_broker_form(value: Any) -> str | None:
    """``value`` itself when it is already the canonical ``US.`` wire form, else None."""

    try:
        symbol = CanonicalSymbol.parse(value)
    except SymbolNormalizationError:
        return None
    return value if isinstance(value, str) and symbol.broker == value else None


__all__ = [
    "MAX_BARE_LENGTH",
    "NON_US_PREFIXES",
    "US_PREFIX",
    "CanonicalSymbol",
    "SymbolNormalizationCode",
    "SymbolNormalizationError",
    "canonical_broker_form",
]
