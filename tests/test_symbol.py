"""Canonical symbol normalisation: the single grammar for every surface."""

from __future__ import annotations

import pytest

from foundry.domain.symbol import (
    CanonicalSymbol,
    SymbolNormalizationCode,
    SymbolNormalizationError,
    canonical_broker_form,
)


@pytest.mark.parametrize(
    ("raw", "bare", "broker", "yahoo", "is_class_share"),
    [
        ("AAPL", "AAPL", "US.AAPL", "AAPL", False),
        ("US.AAPL", "AAPL", "US.AAPL", "AAPL", False),
        ("BF.B", "BF.B", "US.BF.B", "BF-B", True),
        ("BF/B", "BF.B", "US.BF.B", "BF-B", True),
        ("BF-B", "BF.B", "US.BF.B", "BF-B", True),
        ("BRK.B", "BRK.B", "US.BRK.B", "BRK-B", True),
        ("BRK/B", "BRK.B", "US.BRK.B", "BRK-B", True),
        ("BRK-B", "BRK.B", "US.BRK.B", "BRK-B", True),
        ("US.BF.B", "BF.B", "US.BF.B", "BF-B", True),
        ("US.BRK.B", "BRK.B", "US.BRK.B", "BRK-B", True),
        # Whitespace and case variants fold into the same canonical identity.
        ("  bf.b  ", "BF.B", "US.BF.B", "BF-B", True),
        ("us.aapl", "AAPL", "US.AAPL", "AAPL", False),
        ("Brk/B", "BRK.B", "US.BRK.B", "BRK-B", True),
        # Multi-character suffixes and digit bases within the grammar.
        ("ABC.XYZ", "ABC.XYZ", "US.ABC.XYZ", "ABC-XYZ", True),
        ("A1", "A1", "US.A1", "A1", False),
        ("Z4X.B1", "Z4X.B1", "US.Z4X.B1", "Z4X-B1", True),
    ],
)
def test_accepted_forms_all_canonicalise_equivalently(
    raw: str, bare: str, broker: str, yahoo: str, is_class_share: bool
) -> None:
    symbol = CanonicalSymbol.parse(raw)
    assert symbol.bare == bare
    assert symbol.broker == broker
    assert symbol.yahoo == yahoo
    assert symbol.is_class_share is is_class_share
    assert str(symbol) == bare


def test_aliases_compare_equal_as_domain_values() -> None:
    """Inbound aliases land on the same frozen value; comparisons cannot differ by notation."""

    assert (
        CanonicalSymbol.parse("BF.B")
        == CanonicalSymbol.parse("bf/b")
        == CanonicalSymbol.parse(" US.BF-B ")
        == CanonicalSymbol.parse("BF.B")
    )


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (None, SymbolNormalizationCode.NOT_A_STRING),
        (7, SymbolNormalizationCode.NOT_A_STRING),
        (True, SymbolNormalizationCode.NOT_A_STRING),
        ("", SymbolNormalizationCode.EMPTY),
        ("   ", SymbolNormalizationCode.EMPTY),
        ("US.", SymbolNormalizationCode.EMPTY),
        ("HK.0700", SymbolNormalizationCode.NON_US_MARKET),
        ("hk.aapl", SymbolNormalizationCode.NON_US_MARKET),
        ("JP.7203", SymbolNormalizationCode.NON_US_MARKET),
        ("AAPL US", SymbolNormalizationCode.BAD_CHARACTERS),
        ("BF..B", SymbolNormalizationCode.BAD_CHARACTERS),
        (".AAPL", SymbolNormalizationCode.BAD_CHARACTERS),
        ("AAPL.", SymbolNormalizationCode.BAD_CHARACTERS),
        ("-BF", SymbolNormalizationCode.BAD_CHARACTERS),
        ("BF//B", SymbolNormalizationCode.BAD_CHARACTERS),
        ("AAPL$", SymbolNormalizationCode.BAD_CHARACTERS),
        ("1ABC", SymbolNormalizationCode.BAD_CHARACTERS),
        ("123", SymbolNormalizationCode.BAD_CHARACTERS),
        ("A.B.C", SymbolNormalizationCode.MULTI_SUFFIX),
        ("US.A.B.C", SymbolNormalizationCode.MULTI_SUFFIX),
        ("BF.B.C", SymbolNormalizationCode.MULTI_SUFFIX),
        ("TOOLONGTICKERX.B", SymbolNormalizationCode.TOO_LONG),
        ("ABCDEFGHIJKLMNOP", SymbolNormalizationCode.TOO_LONG),
    ],
)
def test_malformed_inputs_reject_with_exact_code(raw, code) -> None:
    with pytest.raises(SymbolNormalizationError) as excinfo:
        CanonicalSymbol.parse(raw)
    assert excinfo.value.code is code
    assert isinstance(excinfo.value, ValueError)


def test_error_carries_the_closed_code_not_a_bare_regex() -> None:
    try:
        CanonicalSymbol.parse("A.B.C")
    except SymbolNormalizationError as exc:
        assert exc.code is SymbolNormalizationCode.MULTI_SUFFIX
        assert str(exc)


def test_direct_construction_validates_each_field() -> None:
    with pytest.raises(SymbolNormalizationError):
        CanonicalSymbol(base="1ABC")
    with pytest.raises(SymbolNormalizationError):
        CanonicalSymbol(base="AAPL", suffix="x-y")
    with pytest.raises(SymbolNormalizationError):
        CanonicalSymbol(base="TOOLONGTICKERX", suffix="B")
    assert CanonicalSymbol(base="BRK", suffix="B").bare == "BRK.B"


def test_canonical_broker_form_requires_the_exact_wire_form() -> None:
    assert canonical_broker_form("US.AAPL") == "US.AAPL"
    assert canonical_broker_form("US.BRK.B") == "US.BRK.B"
    for value in ("AAPL", "us.aapl", "US.AAPL ", "US.A/B", "US.A-B", "HK.AAPL", "", None, 7):
        assert canonical_broker_form(value) is None, value


def test_bare_and_broker_round_trip() -> None:
    symbol = CanonicalSymbol.parse("BRK-B")
    assert CanonicalSymbol.parse(symbol.bare) == symbol
    assert CanonicalSymbol.parse(symbol.broker) == symbol
    assert CanonicalSymbol.parse(symbol.yahoo) == symbol


# -- 11-24 regression: venue codes as real tickers ------------------------------------


def test_venue_code_is_a_valid_lone_ticker_but_never_a_recursive_prefix() -> None:
    from foundry.domain.symbol import (
        CanonicalSymbol,
        SymbolNormalizationError,
        canonical_broker_form,
    )

    # JP (Jefferson-Pilot) is in the point-in-time S&P membership.
    assert canonical_broker_form("US.JP") == "US.JP"
    assert CanonicalSymbol.parse("JP").broker == "US.JP"
    for recursive in ("US.US.AAPL", "US.HK.700", "US.JP.7203", "US", "US.US"):
        try:
            CanonicalSymbol.parse(recursive)
        except SymbolNormalizationError:
            continue
        raise AssertionError(f"{recursive} must not parse")


def test_committed_membership_file_loads() -> None:
    """Every row of the live universe file must pass point-in-time validation."""
    import csv
    from datetime import date
    from pathlib import Path

    from foundry.data.point_in_time import MembershipInterval

    path = Path(__file__).resolve().parents[1] / "data/universe/sp500_membership_available_5y.csv"
    if not path.exists():
        pytest.skip("needs the local universe file under data/ (git-ignored)")
    with path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            MembershipInterval(
                canonical_security_id=row["canonical_security_id"],
                symbol=row["symbol"],
                effective_from=date.fromisoformat(row["effective_from"]),
                effective_to=(
                    date.fromisoformat(row["effective_to"]) if row["effective_to"] else None
                ),
            )
