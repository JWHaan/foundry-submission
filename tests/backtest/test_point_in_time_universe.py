from __future__ import annotations

from datetime import date

import pytest

from foundry.data.point_in_time import (
    MembershipInterval,
    PointInTimeUniverse,
    load_membership_csv,
)


def test_point_in_time_universe_resolves_membership_by_date() -> None:
    universe = PointInTimeUniverse(
        [
            MembershipInterval(
                canonical_security_id="security-a",
                symbol="US.A",
                effective_from=date(2020, 1, 1),
                effective_to=date(2020, 6, 30),
            ),
            MembershipInterval(
                canonical_security_id="security-b",
                symbol="US.B",
                effective_from=date(2020, 7, 1),
            ),
        ]
    )

    assert universe.members_on(date(2020, 3, 1)) == ("US.A",)
    assert universe.members_on(date(2020, 8, 1)) == ("US.B",)
    assert universe.active_ranges("US.A", date(2019, 1, 1), date(2021, 1, 1)) == (
        (date(2020, 1, 1), date(2020, 6, 30)),
    )


def test_point_in_time_universe_rejects_overlapping_history_and_unknown_symbols() -> None:
    with pytest.raises(ValueError, match="overlapping"):
        PointInTimeUniverse(
            [
                MembershipInterval(
                    canonical_security_id="security-a",
                    symbol="US.A",
                    effective_from=date(2020, 1, 1),
                    effective_to=date(2020, 6, 30),
                ),
                MembershipInterval(
                    canonical_security_id="security-a",
                    symbol="US.A",
                    effective_from=date(2020, 6, 30),
                ),
            ]
        )

    universe = PointInTimeUniverse(
        [
            MembershipInterval(
                canonical_security_id="security-a",
                symbol="US.A",
                effective_from=date(2020, 1, 1),
            )
        ]
    )
    with pytest.raises(ValueError, match="not active"):
        universe.validate_symbols(date(2020, 1, 2), ["US.UNKNOWN"])

    with pytest.raises(ValueError, match="overlapping"):
        PointInTimeUniverse(
            [
                MembershipInterval(
                    canonical_security_id="security-a",
                    symbol="US.A",
                    effective_from=date(2020, 1, 1),
                ),
                MembershipInterval(
                    canonical_security_id="security-b",
                    symbol="US.A",
                    effective_from=date(2020, 2, 1),
                ),
            ]
        )


def test_membership_csv_loader_validates_and_resolves_intervals(tmp_path) -> None:
    path = tmp_path / "membership.csv"
    path.write_text(
        "canonical_security_id,symbol,effective_from,effective_to,listing_date,delisting_date,sector,industry\n"
        "security-a,US.A,2020-01-01,2020-06-30,2010-01-01,,,\n"
        "security-a,US.A,2020-07-01,,2010-01-01,,,\n"
        "security-b,US.B,2020-01-01,,2010-01-01,,,\n",
        encoding="utf-8",
    )

    universe = load_membership_csv(path)

    assert universe.symbols == ("US.A", "US.B")
    assert universe.members_on(date(2020, 3, 1)) == ("US.A", "US.B")
    assert universe.members_on(date(2020, 8, 1)) == ("US.A", "US.B")
    assert len(universe.content_hash) == 64
