"""F63-2 — basis-point rate arithmetic and the jurisdiction lookup.

Covers success criteria 1–5 and 7–8 of ``docs/loop/f63/CONTRACT-F63-2.md``.
The arithmetic and label tests are pure. The lookup runs against a fake
session that answers from a table of rows by reading the requested scope out
of the compiled WHERE clause, so a test fails when the service asks for the
wrong scope rather than when a mock was handed the wrong answer.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal

import pytest

from src.models.tax import TaxJurisdiction
from src.services.tax_rate_service import (
    bp_percent,
    find_rate,
    rate_bp,
    tax_from_gross,
    tax_from_net,
    uk_label_to_bp,
    AmbiguousTaxRate,
)


def _jurisdiction(
    country: str,
    state: str | None = None,
    locality: str | None = None,
    label: str = "",
    rate_bp: int = 0,
    recoverable: bool = False,
) -> TaxJurisdiction:
    return TaxJurisdiction(
        id=uuid.uuid4(),
        country=country,
        state=state,
        locality=locality,
        label=label,
        rate_bp=rate_bp,
        recoverable=recoverable,
    )


def _asked(sql: str, column: str) -> str | None:
    found = re.search(rf"{column} = '([^']*)'", sql)
    return found.group(1) if found else None


def _matches(row: TaxJurisdiction, sql: str) -> bool:
    asked_label = _asked(sql, "label")
    if asked_label is not None and asked_label != row.label:
        return False
    if _asked(sql, "country") != row.country:
        return False
    for column in ("state", "locality"):
        if f"{column} IS NULL" in sql:
            if getattr(row, column) is not None:
                return False
        elif _asked(sql, column) != getattr(row, column):
            return False
    return True


class _Scalars:
    def __init__(self, rows: list[TaxJurisdiction]) -> None:
        self._rows = rows

    def all(self) -> list[TaxJurisdiction]:
        return list(self._rows)


class _Result:
    def __init__(self, rows: list[TaxJurisdiction]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> TaxJurisdiction | None:
        return self._rows[0] if self._rows else None

    def scalars(self) -> _Scalars:
        return _Scalars(self._rows)


class FakeTaxSession:
    """A session that answers rate lookups from a list of rows."""

    def __init__(self, rows: list[TaxJurisdiction]) -> None:
        self.rows = list(rows)
        self.queries: list[str] = []

    async def execute(self, stmt) -> _Result:
        sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        self.queries.append(sql)
        # Every match, because a jurisdiction HAS several rates and the
        # service is responsible for refusing an ambiguous scope.
        return _Result([row for row in self.rows if _matches(row, sql)])


UK_20 = _jurisdiction("GB", label="20%", rate_bp=2000, recoverable=True)
OHIO = _jurisdiction("US", "OH", label="Ohio (state + local, blended)", rate_bp=725)


# ---------------------------------------------------------------------------
# Criterion 1 — 8.25% is expressible
# ---------------------------------------------------------------------------


def test_tax_from_net_charges_twenty_percent_and_eight_and_a_quarter() -> None:
    assert tax_from_net(100_00, 2000) == 2000
    assert tax_from_net(100_00, 825) == 825


# ---------------------------------------------------------------------------
# Criterion 2 — the tax is floored at the boundary
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("net_minor", "expected"),
    [(1, 0), (12, 0), (120, 9), (121, 9), (122, 10), (100_00, 825)],
)
def test_tax_from_net_floors_at_the_boundary(net_minor: int, expected: int) -> None:
    assert tax_from_net(net_minor, 825) == expected


# ---------------------------------------------------------------------------
# Criterion 3 — net + tax == gross, exactly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("net_minor", "bp"),
    [
        (10000, 2000),
        (121, 825),
        (1, 825),
        (12345, 725),
        (99, 875),
        (100_00, 0),
    ],
)
def test_tax_from_gross_returns_the_split_that_produced_the_gross(net_minor: int, bp: int) -> None:
    tax = tax_from_net(net_minor, bp)
    assert tax_from_gross(net_minor + tax, bp) == (net_minor, tax)


def test_tax_from_gross_splits_a_known_total() -> None:
    assert tax_from_gross(130, 825) == (121, 9)
    assert tax_from_gross(12000, 2000) == (10000, 2000)
    assert tax_from_gross(500, 0) == (500, 0)


# ---------------------------------------------------------------------------
# Criterion 4 — rate_bp reads a fraction, bp_percent prints a Decimal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate", "expected"),
    [(0.0825, 825), (0.2, 2000), (0.19, 1900), (0.23, 2300), (0.0, 0), (None, 0)],
)
def test_rate_bp_reads_a_fraction_as_basis_points(rate: float | None, expected: int) -> None:
    assert rate_bp(rate) == expected


@pytest.mark.parametrize(
    ("bp", "expected"),
    [
        (825, Decimal("8.25")),
        (2000, Decimal("20.00")),
        (0, Decimal("0.00")),
        (725, Decimal("7.25")),
    ],
)
def test_bp_percent_is_a_decimal_for_display(bp: int, expected: Decimal) -> None:
    assert bp_percent(bp) == expected


# ---------------------------------------------------------------------------
# Criterion 5 — the four UK labels, and nothing else
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "expected"),
    [("20%", 2000), ("5%", 500), ("0%", 0), ("exempt", 0)],
)
def test_uk_label_to_bp_maps_the_four_existing_labels(label: str, expected: int) -> None:
    assert uk_label_to_bp(label) == expected


@pytest.mark.parametrize("label", ["19%", "12.5%", "zero", ""])
def test_uk_label_to_bp_refuses_a_label_the_engine_does_not_know(label: str) -> None:
    assert uk_label_to_bp(label) is None


def test_uk_label_to_bp_treats_a_missing_label_as_unknown() -> None:
    """No label is not the same fact as '0%' — 0 means a real zero rate."""
    assert uk_label_to_bp(None) is None


# ---------------------------------------------------------------------------
# Criterion 7 — the most specific row wins, and a country alone does not
# ---------------------------------------------------------------------------


async def test_find_rate_prefers_the_state_row_over_another_country() -> None:
    db = FakeTaxSession([UK_20, OHIO])

    assert await find_rate(db, country="US", state="OH") is OHIO
    # No US country-level row exists, so "US" alone is not answered by OH.
    assert await find_rate(db, country="US") is None


async def test_find_rate_prefers_the_locality_row_over_the_state_row() -> None:
    columbus = _jurisdiction("US", "OH", "Columbus", "Columbus (state + local, blended)", 800)
    db = FakeTaxSession([OHIO, columbus])

    assert await find_rate(db, country="US", state="OH", locality="Columbus") is columbus
    assert await find_rate(db, country="US", state="OH") is OHIO


async def test_find_rate_does_not_borrow_another_states_rate() -> None:
    db = FakeTaxSession([UK_20, OHIO])

    assert await find_rate(db, country="US", state="CA") is None


async def test_find_rate_accepts_a_lower_case_lookup() -> None:
    db = FakeTaxSession([OHIO])

    assert await find_rate(db, country=" us ", state="oh") is OHIO


async def test_find_rate_finds_a_country_level_row() -> None:
    db = FakeTaxSession([OHIO, UK_20])

    assert await find_rate(db, country="GB") is UK_20


# ---------------------------------------------------------------------------
# Criterion 8 — no rate is None, never an exception
# ---------------------------------------------------------------------------


async def test_find_rate_returns_none_for_an_unknown_country() -> None:
    db = FakeTaxSession([UK_20, OHIO])

    assert await find_rate(db, country="ZZ", state="OH") is None


async def test_find_rate_returns_none_for_an_empty_country() -> None:
    db = FakeTaxSession([UK_20])

    assert await find_rate(db, country="   ") is None
    assert db.queries == []  # nothing to ask the database about


# ---------------------------------------------------------------------------
# Criterion 10 (added after a real-database run) — a jurisdiction HAS several
# rates, so the lookup takes a label or refuses.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_find_rate_returns_the_labelled_row_for_the_uk() -> None:
    uk_5 = _jurisdiction("GB", label="5%", rate_bp=500, recoverable=True)
    session = FakeTaxSession([UK_20, uk_5])

    row = await find_rate(session, country="GB", label="5%")

    assert row is not None and row.rate_bp == 500


@pytest.mark.asyncio
async def test_find_rate_refuses_an_ambiguous_scope_instead_of_guessing() -> None:
    """Found on real Postgres: scalar_one_or_none raised MultipleResultsFound.
    The UK legitimately holds four country-level rates, so the service must
    name the problem, not pick one."""
    uk_5 = _jurisdiction("GB", label="5%", rate_bp=500, recoverable=True)
    session = FakeTaxSession([UK_20, uk_5])

    with pytest.raises(AmbiguousTaxRate):
        await find_rate(session, country="GB")
