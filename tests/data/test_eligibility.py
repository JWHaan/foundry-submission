"""Eligibility filtering and membership override tests."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from foundry.data.eligibility import (
    EligibilityResult,
    MembershipOverride,
    OverrideConflict,
    YahooMarketCapSource,
    apply_membership_overrides,
    filter_eligible,
    load_overrides_csv,
)
from foundry.domain.risk import COMPETITION_MIN_MARKET_CAP, COMPETITION_MIN_PRICE

# --- membership overrides CSV loader ---


def test_load_overrides_csv_empty_file(tmp_path: Path) -> None:
    """CSV with header only loads as empty tuple."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text("symbol,action,effective_date,source_note\n", encoding="utf-8")
    result = load_overrides_csv(csv_file)
    assert result == ()


def test_load_overrides_csv_valid_rows(tmp_path: Path) -> None:
    """CSV with valid rows parses correctly and is sorted."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\n"
        "US.B,remove,2026-11-20,removed in Nov\n"
        "US.A,add,2026-11-19,added in Nov\n",
        encoding="utf-8",
    )
    result = load_overrides_csv(csv_file)
    assert len(result) == 2
    # Sorted by symbol, then effective_date.
    assert result[0].symbol == "US.A"
    assert result[0].action == "add"
    assert result[0].effective_date == date(2026, 11, 19)
    assert result[0].source_note == "added in Nov"
    assert result[1].symbol == "US.B"
    assert result[1].action == "remove"


def test_load_overrides_csv_missing_header_field(tmp_path: Path) -> None:
    """CSV with missing header field is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text("symbol,action,effective_date\n", encoding="utf-8")
    with pytest.raises(ValueError, match="header mismatch"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_extra_header_field(tmp_path: Path) -> None:
    """CSV with extra header field is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note,extra\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="header mismatch"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_missing_symbol(tmp_path: Path) -> None:
    """Row with missing symbol is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\n,add,2026-11-19,note\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="symbol is required"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_missing_source_note(tmp_path: Path) -> None:
    """Row with missing source_note is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\nUS.A,add,2026-11-19,\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="source_note is required"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_invalid_date(tmp_path: Path) -> None:
    """Row with invalid date is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\nUS.A,add,2026-13-45,note\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid effective_date"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_invalid_action(tmp_path: Path) -> None:
    """Row with invalid action is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\nUS.A,replace,2026-11-19,note\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="action must be"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_duplicate_on_same_date(tmp_path: Path) -> None:
    """Duplicate symbol+date pairs are rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\n"
        "US.A,add,2026-11-19,first\n"
        "US.A,remove,2026-11-19,second\n",
        encoding="utf-8",
    )
    with pytest.raises(OverrideConflict, match="duplicate override"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_missing_file() -> None:
    """Missing file raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        load_overrides_csv("/nonexistent/path.csv")


def test_load_overrides_csv_non_us_symbol(tmp_path: Path) -> None:
    """CSV with non-US symbol is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\nAAPL,add,2026-11-19,note\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must be US-listed"):
        load_overrides_csv(csv_file)


def test_load_overrides_csv_extra_row_cells(tmp_path: Path) -> None:
    """CSV row with extra cells beyond header is rejected."""
    csv_file = tmp_path / "overrides.csv"
    csv_file.write_text(
        "symbol,action,effective_date,source_note\nUS.A,add,2026-11-19,note,extra_field\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="extra fields"):
        load_overrides_csv(csv_file)


# --- membership override application ---


def test_apply_membership_overrides_no_overrides() -> None:
    """No overrides returns base members unchanged."""
    members = ("US.A", "US.B", "US.C")
    result = apply_membership_overrides(members, (), date(2026, 11, 20))
    assert result == members


def test_apply_membership_overrides_add_before_date() -> None:
    """'add' action on date adds symbol to members."""
    members = ("US.A", "US.B")
    overrides = (
        MembershipOverride(
            symbol="US.C",
            action="add",
            effective_date=date(2026, 11, 19),
            source_note="test",
        ),
    )
    result = apply_membership_overrides(members, overrides, date(2026, 11, 20))
    assert result == ("US.A", "US.B", "US.C")


def test_apply_membership_overrides_remove_on_date() -> None:
    """'remove' action on date removes symbol from members."""
    members = ("US.A", "US.B", "US.C")
    overrides = (
        MembershipOverride(
            symbol="US.B",
            action="remove",
            effective_date=date(2026, 11, 19),
            source_note="test",
        ),
    )
    result = apply_membership_overrides(members, overrides, date(2026, 11, 20))
    assert result == ("US.A", "US.C")


def test_apply_membership_overrides_future_override_ignored() -> None:
    """Override effective after as_of date is ignored."""
    members = ("US.A", "US.B")
    overrides = (
        MembershipOverride(
            symbol="US.C",
            action="add",
            effective_date=date(2026, 11, 21),
            source_note="test",
        ),
    )
    result = apply_membership_overrides(members, overrides, date(2026, 11, 20))
    assert result == ("US.A", "US.B")


def test_apply_membership_overrides_multiple_actions_last_wins() -> None:
    """Later override for same symbol supersedes earlier one."""
    members = ("US.A", "US.B")
    overrides = (
        MembershipOverride(
            symbol="US.C",
            action="add",
            effective_date=date(2026, 11, 19),
            source_note="add first",
        ),
        MembershipOverride(
            symbol="US.C",
            action="remove",
            effective_date=date(2026, 11, 20),
            source_note="remove later",
        ),
    )
    result = apply_membership_overrides(members, overrides, date(2026, 11, 21))
    # First add US.C, then remove it.
    assert result == ("US.A", "US.B")


def test_apply_membership_overrides_reversed_input_same_result() -> None:
    """Reversed override input produces same result due to internal sorting."""
    members = ("US.A", "US.B")
    overrides_fwd = (
        MembershipOverride(
            symbol="US.C",
            action="add",
            effective_date=date(2026, 11, 19),
            source_note="add",
        ),
        MembershipOverride(
            symbol="US.C",
            action="remove",
            effective_date=date(2026, 11, 20),
            source_note="remove",
        ),
    )
    overrides_rev = tuple(reversed(overrides_fwd))
    result_fwd = apply_membership_overrides(members, overrides_fwd, date(2026, 11, 21))
    result_rev = apply_membership_overrides(members, overrides_rev, date(2026, 11, 21))
    assert result_fwd == result_rev


# --- eligibility filtering ---


def test_filter_eligible_all_pass() -> None:
    """All members pass eligibility checks."""
    members = ("US.A", "US.B", "US.C")
    prices = {"US.A": 50.0, "US.B": 100.0, "US.C": 25.0}
    caps = {
        "US.A": 1.0e12,
        "US.B": 2.0e12,
        "US.C": 600.0e6,
    }
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(members)
    assert result.excluded_low_price == frozenset()
    assert result.excluded_low_cap == frozenset()
    assert result.excluded_non_us == frozenset()
    assert result.excluded_missing_cap == frozenset()


def test_filter_eligible_low_price() -> None:
    """Members with price < $1 are excluded."""
    members = ("US.A", "US.B")
    prices = {"US.A": 0.50, "US.B": 50.0}
    caps = {"US.A": 1.0e12, "US.B": 2.0e12}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.B",))
    assert result.excluded_low_price == frozenset(("US.A",))


def test_filter_eligible_exact_min_price() -> None:
    """Member with price == $1 is eligible."""
    members = ("US.A",)
    prices = {"US.A": 1.0}
    caps = {"US.A": 1.0e12}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.A",))


def test_filter_eligible_missing_price() -> None:
    """Member with missing price fails to be eligible."""
    members = ("US.A", "US.B")
    prices = {"US.B": 50.0}
    caps = {"US.A": 1.0e12, "US.B": 2.0e12}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.B",))
    # US.A is not in excluded_low_price because price check only tracks low values, not missing
    assert result.excluded_low_price == frozenset()


def test_filter_eligible_low_market_cap() -> None:
    """Members with cap < $500M are excluded."""
    members = ("US.A", "US.B")
    prices = {"US.A": 50.0, "US.B": 50.0}
    caps = {"US.A": 400.0e6, "US.B": 600.0e6}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.B",))
    assert result.excluded_low_cap == frozenset(("US.A",))


def test_filter_eligible_exact_min_market_cap() -> None:
    """Member with cap == $500M is eligible."""
    members = ("US.A",)
    prices = {"US.A": 50.0}
    caps = {"US.A": 500.0e6}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.A",))


def test_filter_eligible_missing_market_cap() -> None:
    """Member with missing cap is excluded."""
    members = ("US.A", "US.B")
    prices = {"US.A": 50.0, "US.B": 50.0}
    caps = {"US.B": 1.0e12}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.B",))
    assert result.excluded_missing_cap == frozenset(("US.A",))


def test_filter_eligible_non_us_listed() -> None:
    """Members not in us_listed are excluded."""
    members = ("US.A", "US.B", "US.C")
    prices = {"US.A": 50.0, "US.B": 50.0, "US.C": 50.0}
    caps = {"US.A": 1.0e12, "US.B": 1.0e12, "US.C": 1.0e12}
    us_listed = frozenset(("US.A", "US.C"))

    result = filter_eligible(members, prices, caps, us_listed)
    # US.B excluded for non-US, so it doesn't reach other checks.
    assert result.eligible == frozenset(("US.A", "US.C"))
    assert result.excluded_non_us == frozenset(("US.B",))


def test_filter_eligible_multiple_failures_per_name() -> None:
    """Name in multiple exclusion buckets when it fails multiple checks."""
    members = ("US.A", "US.B", "US.C")
    prices = {"US.A": 0.50, "US.B": 50.0, "US.C": 75.0}  # US.A low price, US.B/C good prices.
    caps = {"US.B": 400.0e6, "US.C": 1.0e12}  # US.A missing cap, US.B low cap, US.C good.
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.C",))
    assert result.excluded_low_price == frozenset(("US.A",))
    assert result.excluded_missing_cap == frozenset(("US.A",))
    assert result.excluded_low_cap == frozenset(("US.B",))


def test_filter_eligible_custom_thresholds() -> None:
    """Custom min_price and min_cap thresholds are respected."""
    members = ("US.A", "US.B")
    prices = {"US.A": 1.5, "US.B": 50.0}
    caps = {"US.A": 300.0e6, "US.B": 1.0e12}
    us_listed = frozenset(members)

    result = filter_eligible(
        members,
        prices,
        caps,
        us_listed,
        min_price=2.0,
        min_cap=600.0e6,
    )
    assert result.eligible == frozenset(("US.B",))
    assert result.excluded_low_price == frozenset(("US.A",))
    assert result.excluded_low_cap == frozenset(("US.A",))


def test_filter_eligible_competition_defaults() -> None:
    """Competition defaults are applied correctly."""
    members = ("US.A",)
    prices = {"US.A": 1.0}
    caps = {"US.A": 500.0e6}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset(("US.A",))
    # Verify defaults were used.
    assert COMPETITION_MIN_PRICE == 1.0
    assert COMPETITION_MIN_MARKET_CAP == 500.0e6


@pytest.mark.parametrize("price", [float("nan"), float("inf"), -50.0, 0.0, True])
def test_filter_eligible_invalid_price(price: object) -> None:
    result = filter_eligible(("US.A",), {"US.A": price}, {"US.A": 1.0e12}, frozenset({"US.A"}))
    assert not result.eligible
    assert result.excluded_missing_price == frozenset({"US.A"})
    assert not result.excluded_missing_cap


def test_filter_eligible_nan_cap() -> None:
    """NaN cap excludes symbol."""
    members = ("US.A",)
    prices = {"US.A": 50.0}
    caps = {"US.A": float("nan")}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset()
    assert result.excluded_missing_cap == frozenset(("US.A",))


def test_filter_eligible_inf_cap() -> None:
    """Infinity cap (not low, but invalid) excludes symbol."""
    members = ("US.A",)
    prices = {"US.A": 50.0}
    caps = {"US.A": float("inf")}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset()
    assert result.excluded_missing_cap == frozenset(("US.A",))


def test_filter_eligible_negative_cap() -> None:
    """Negative cap excludes symbol."""
    members = ("US.A",)
    prices = {"US.A": 50.0}
    caps = {"US.A": -1.0e12}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset()
    assert result.excluded_missing_cap == frozenset(("US.A",))


def test_filter_eligible_zero_cap() -> None:
    """Zero cap excludes symbol."""
    members = ("US.A",)
    prices = {"US.A": 50.0}
    caps = {"US.A": 0.0}
    us_listed = frozenset(members)

    result = filter_eligible(members, prices, caps, us_listed)
    assert result.eligible == frozenset()
    assert result.excluded_missing_cap == frozenset(("US.A",))


# --- membership override data class ---


def test_membership_override_valid() -> None:
    """Valid override constructs without error."""
    override = MembershipOverride(
        symbol="US.A",
        action="add",
        effective_date=date(2026, 11, 19),
        source_note="test",
    )
    assert override.symbol == "US.A"
    assert override.action == "add"


def test_membership_override_invalid_action() -> None:
    """Invalid action raises ValueError."""
    with pytest.raises(ValueError, match="action must be"):
        MembershipOverride(
            symbol="US.A",
            action="replace",
            effective_date=date(2026, 11, 19),
            source_note="test",
        )


def test_membership_override_empty_source_note() -> None:
    """Empty source_note raises ValueError."""
    with pytest.raises(ValueError, match="source_note is required"):
        MembershipOverride(
            symbol="US.A",
            action="add",
            effective_date=date(2026, 11, 19),
            source_note="",
        )


# --- eligibility result ---


def test_eligibility_result_construction() -> None:
    """EligibilityResult freezes its frozensets."""
    result = EligibilityResult(
        eligible=frozenset(("US.A",)),
        excluded_low_price=frozenset(("US.B",)),
        excluded_low_cap=frozenset(),
        excluded_non_us=frozenset(),
        excluded_missing_cap=frozenset(),
        excluded_missing_price=frozenset(),
    )
    assert result.eligible == frozenset(("US.A",))
    assert result.excluded_low_price == frozenset(("US.B",))


# --- Yahoo market cap source ---


def test_yahoo_symbol_conversion() -> None:
    """Symbol conversion US.BRK.B <-> BRK-B works bidirectionally."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )
    assert source._convert_symbol_to_yahoo("US.BRK.B") == "BRK-B"
    assert source._convert_symbol_to_yahoo("US.AAPL") == "AAPL"
    assert source._convert_symbol_from_yahoo("BRK-B") == "US.BRK.B"
    assert source._convert_symbol_from_yahoo("AAPL") == "US.AAPL"


def test_yahoo_market_caps_success() -> None:
    """Successful Yahoo response returns caps and listings."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )
    response = {
        "quoteResponse": {
            "result": [
                {
                    "symbol": "AAPL",
                    "marketCap": 2.5e12,
                    "quoteType": "EQUITY",
                    "exchange": "NYQ",
                    "currency": "USD",
                },
                {
                    "symbol": "BRK-B",
                    "marketCap": 7.5e11,
                    "quoteType": "EQUITY",
                    "exchange": "NYQ",
                    "currency": "USD",
                },
            ],
            "error": None,
        }
    }

    mock_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=response),
        )
    )

    result = source.market_caps_and_listings(
        ("US.AAPL", "US.BRK.B"),
        date(2026, 11, 19),
        client=mock_client,
    )

    assert result.market_caps == {"US.AAPL": 2.5e12, "US.BRK.B": 7.5e11}
    assert result.us_listed == frozenset(("US.AAPL", "US.BRK.B"))
    mock_client.close()


def test_yahoo_market_caps_missing_cap() -> None:
    """Missing marketCap in response omits the symbol."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )
    response = {
        "quoteResponse": {
            "result": [
                {
                    "symbol": "AAPL",
                    "marketCap": 2.5e12,
                    "quoteType": "EQUITY",
                    "exchange": "NYQ",
                    "currency": "USD",
                },
                {
                    "symbol": "BRK-B",
                    "quoteType": "EQUITY",
                    "exchange": "NYQ",
                    "currency": "USD",
                },  # No marketCap
            ],
            "error": None,
        }
    }

    mock_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=response),
        )
    )

    result = source.market_caps_and_listings(
        ("US.AAPL", "US.BRK.B"),
        date(2026, 11, 19),
        client=mock_client,
    )

    assert result.market_caps == {"US.AAPL": 2.5e12}
    assert "US.BRK.B" not in result.market_caps
    mock_client.close()


def test_yahoo_market_caps_missing_listing_status() -> None:
    """Non-EQUITY/ETF quoteType is not added to us_listed."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )
    response = {
        "quoteResponse": {
            "result": [
                {
                    "symbol": "AAPL",
                    "marketCap": 2.5e12,
                    "quoteType": "EQUITY",
                    "exchange": "NYQ",
                    "currency": "USD",
                },
                {"symbol": "UNKNOWN", "marketCap": 1.0e9, "quoteType": "FUND"},
            ],
            "error": None,
        }
    }

    mock_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=response),
        )
    )

    result = source.market_caps_and_listings(
        ("US.AAPL", "US.UNKNOWN"),
        date(2026, 11, 19),
        client=mock_client,
    )

    assert result.us_listed == frozenset(("US.AAPL",))
    assert "US.UNKNOWN" not in result.us_listed
    mock_client.close()


def test_yahoo_market_caps_malformed_json() -> None:
    """Malformed JSON response raises ValueError."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )

    mock_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="invalid json {"),
        )
    )

    with pytest.raises(ValueError, match="fetch failed"):
        source.market_caps_and_listings(
            ("US.AAPL",),
            date(2026, 11, 19),
            client=mock_client,
        )
    mock_client.close()


def test_yahoo_market_caps_api_error() -> None:
    """API error in response raises ValueError."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )
    response = {
        "quoteResponse": {
            "result": [],
            "error": {"code": "invalid_symbols", "description": "No data found"},
        }
    }

    mock_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=response),
        )
    )

    with pytest.raises(ValueError, match="API error"):
        source.market_caps_and_listings(
            ("US.INVALID",),
            date(2026, 11, 19),
            client=mock_client,
        )
    mock_client.close()


def test_yahoo_market_caps_empty_symbols() -> None:
    """Empty symbol list returns empty result."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )

    result = source.market_caps_and_listings(
        (),
        date(2026, 11, 19),
    )

    assert result.market_caps == {}
    assert result.us_listed == frozenset()


def test_yahoo_market_caps_negative_cap() -> None:
    """Negative marketCap value is excluded."""
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC), sleep=lambda _: None
    )
    response = {
        "quoteResponse": {
            "result": [
                {
                    "symbol": "AAPL",
                    "marketCap": -1.0e9,
                    "quoteType": "EQUITY",
                    "exchange": "NYQ",
                    "currency": "USD",
                },
            ],
            "error": None,
        }
    }

    mock_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=response),
        )
    )

    result = source.market_caps_and_listings(
        ("US.AAPL",),
        date(2026, 11, 19),
        client=mock_client,
    )

    assert "US.AAPL" not in result.market_caps
    mock_client.close()


@pytest.mark.parametrize(
    "metadata", [{}, {"exchange": "LSE", "currency": "USD"}, {"exchange": "NYQ"}]
)
def test_quote_type_alone_does_not_prove_us_listing(metadata: dict) -> None:
    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC),
        sleep=lambda _: None,
    )
    payload = {
        "quoteResponse": {
            "error": None,
            "result": [
                {
                    "symbol": "AAPL",
                    "quoteType": "EQUITY",
                    "marketCap": 1e12,
                    **metadata,
                }
            ],
        }
    }
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as client:
        result = source.market_caps_and_listings(("US.AAPL",), date(2026, 11, 19), client)
    assert not result.us_listed
    assert result.retrieved_at == datetime(2026, 11, 19, 12, tzinfo=UTC)


def test_market_cap_protocol_matches_client() -> None:
    from foundry.data.eligibility import MarketCapSource

    assert isinstance(YahooMarketCapSource(), MarketCapSource)


@pytest.mark.parametrize("price,cap", [(0.5, 5e8), (1.0, 4e8), (float("nan"), 5e8)])
def test_cannot_weaken_eligibility_floors(price: float, cap: float) -> None:
    with pytest.raises(ValueError, match="floors"):
        filter_eligible((), {}, {}, frozenset(), price, cap)


def test_direct_override_conflict_is_rejected() -> None:
    overrides = tuple(
        MembershipOverride(
            symbol="US.A",
            action=action,
            effective_date=date(2026, 11, 19),
            source_note="test",
        )
        for action in ("add", "remove")
    )
    with pytest.raises(OverrideConflict):
        apply_membership_overrides((), overrides, date(2026, 11, 19))


@pytest.mark.parametrize(
    "payload", [{}, [], {"quoteResponse": {}}, {"quoteResponse": {"result": [None]}}]
)
def test_malformed_quotes_fail_closed(payload: object) -> None:
    from foundry.data.eligibility import MarketCapFetchError

    source = YahooMarketCapSource(
        clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC),
        sleep=lambda _: None,
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as client, pytest.raises(MarketCapFetchError):
        source.market_caps_and_listings(("US.AAPL",), date(2026, 11, 19), client)


def test_yahoo_does_not_claim_historical_caps() -> None:
    source = YahooMarketCapSource(clock=lambda: datetime(2026, 11, 19, 12, tzinfo=UTC))
    with pytest.raises(ValueError, match="current-only"):
        source.market_caps_and_listings(("US.AAPL",), date(2026, 11, 18))
