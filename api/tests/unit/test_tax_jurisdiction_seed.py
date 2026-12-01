"""F63-2 — the tax jurisdiction seed: 17 rows, inserted exactly once.

Covers success criterion 6 of ``docs/loop/f63/CONTRACT-F63-2.md``, plus the
table's own shape (the rates and labels the contract fixes). No database: the
session is a fake that keeps the rows it was given.
"""

from __future__ import annotations

import pytest

from src.models.tax import TaxJurisdiction
from src.services import tax_jurisdiction_seed
from src.services.tax_jurisdiction_seed import SEED, seed_tax_jurisdictions


class _Rows:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class FakeSeedSession:
    """A session with just enough behaviour for the seed to run twice."""

    def __init__(self, rows: tuple = ()) -> None:
        self.rows: list[TaxJurisdiction] = list(rows)
        self.added: list[TaxJurisdiction] = []
        self.commits = 0

    def add(self, obj: TaxJurisdiction) -> None:
        self.rows.append(obj)
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def execute(self, stmt) -> _Rows:
        return _Rows([(row.country, row.state, row.locality, row.label) for row in self.rows])


# ---------------------------------------------------------------------------
# Criterion 6 — idempotent
# ---------------------------------------------------------------------------


async def test_seeding_twice_inserts_the_rows_once() -> None:
    db = FakeSeedSession()

    assert await seed_tax_jurisdictions(db) == (17, 0)
    assert await seed_tax_jurisdictions(db) == (0, 17)

    assert len(db.rows) == 17
    assert len(db.added) == 17
    # The second run had nothing to insert, so nothing was committed.
    assert db.commits == 1


async def test_seeding_a_partially_seeded_database_inserts_only_the_gap() -> None:
    db = FakeSeedSession()
    db.add(TaxJurisdiction(**SEED[4]))  # Ohio is already there

    assert await seed_tax_jurisdictions(db) == (16, 1)
    assert len(db.rows) == 17


async def test_seeding_keeps_an_edited_row_instead_of_overwriting_it() -> None:
    edited = TaxJurisdiction(**{**SEED[4], "rate_bp": 700})
    db = FakeSeedSession((edited,))

    assert await seed_tax_jurisdictions(db) == (16, 1)
    assert edited.rate_bp == 700
    assert db.added[0] is not edited


async def test_seeding_an_already_seeded_database_does_not_touch_it() -> None:
    db = FakeSeedSession()
    await seed_tax_jurisdictions(db)

    assert await seed_tax_jurisdictions(db) == (0, 17)
    assert db.commits == 1


# ---------------------------------------------------------------------------
# The content the contract fixes
# ---------------------------------------------------------------------------


def test_the_seed_has_seventeen_rows() -> None:
    assert len(SEED) == 17


def test_the_four_uk_labels_share_one_country_level_scope() -> None:
    """The UK's four rates are four rows at the same place, split by label.

    ``ux_tax_jurisdictions_scope`` is unique on ``(country,
    COALESCE(state,''), COALESCE(locality,''), label)``: a rate is identified
    by its label as well as its place, which is what lets one country carry
    several rates.
    """
    keys = {
        (row["country"], row["state"] or "", row["locality"] or "", row["label"])
        for row in SEED
    }
    gb = [row for row in SEED if row["country"] == "GB"]

    assert len(keys) == len(SEED)
    assert len(gb) == 4
    assert {(row["state"], row["locality"]) for row in gb} == {(None, None)}
    assert {row["label"] for row in gb} == {"20%", "5%", "0%", "exempt"}


def test_every_seed_row_is_a_whole_rate_in_basis_points() -> None:
    for row in SEED:
        assert set(row) == {
            "country",
            "state",
            "locality",
            "label",
            "rate_bp",
            "recoverable",
        }
        assert isinstance(row["rate_bp"], int) and not isinstance(row["rate_bp"], bool)
        assert row["rate_bp"] >= 0
        assert isinstance(row["recoverable"], bool)
        assert row["label"]
        assert len(row["country"]) == 2
        assert row["country"] == row["country"].upper()


def test_the_uk_rows_carry_the_four_existing_vat_labels() -> None:
    gb = {row["label"]: row for row in SEED if row["country"] == "GB"}

    assert set(gb) == {"20%", "5%", "0%", "exempt"}
    assert {label: row["rate_bp"] for label, row in gb.items()} == {
        "20%": 2000,
        "5%": 500,
        "0%": 0,
        "exempt": 0,
    }
    assert all(row["state"] is None for row in gb.values())
    assert gb["20%"]["recoverable"] is True
    assert gb["5%"]["recoverable"] is True
    assert gb["0%"]["recoverable"] is True
    assert gb["exempt"]["recoverable"] is False


def test_the_us_rows_are_blended_state_defaults_and_not_recoverable() -> None:
    us = {row["state"]: row for row in SEED if row["country"] == "US"}

    assert set(us) == {"OH", "CA", "NY", "TX", "FL", "WA"}
    assert {state: row["rate_bp"] for state, row in us.items()} == {
        "OH": 725,
        "CA": 875,
        "NY": 850,
        "TX": 825,
        "FL": 700,
        "WA": 890,
    }
    for row in us.values():
        assert "blended" in row["label"]  # the approximation is on the label
        assert row["recoverable"] is False
        assert row["locality"] is None


def test_the_eu_rows_are_country_level_standard_rates() -> None:
    eu = {
        (row["country"], row["label"]): row
        for row in SEED
        if row["country"] in {"DE", "FR", "IE", "NL"}
    }

    # The label IS the rate: the entity-scoped prompt and the facts validator
    # read it directly, so a descriptive label cannot be offered as a rate.
    assert set(eu) == {
        ("DE", "19%"),
        ("DE", "7%"),
        ("DE", "0%"),
        ("DE", "exempt"),
        ("FR", "20%"),
        ("IE", "23%"),
        ("NL", "21%"),
    }
    assert {key: row["rate_bp"] for key, row in eu.items()} == {
        ("DE", "19%"): 1900,
        ("DE", "7%"): 700,
        ("DE", "0%"): 0,
        ("DE", "exempt"): 0,
        ("FR", "20%"): 2000,
        ("IE", "23%"): 2300,
        ("NL", "21%"): 2100,
    }
    for row in eu.values():
        assert row["state"] is None
        assert row["locality"] is None


def test_the_module_says_the_rates_are_approximate() -> None:
    doc = tax_jurisdiction_seed.__doc__ or ""

    assert "approximate" in doc
    assert "not tax advice" in doc


@pytest.mark.parametrize("row", SEED)
def test_no_seed_row_uses_a_lower_case_scope(row: dict) -> None:
    assert row["state"] is None or row["state"] == row["state"].upper()


# ---------------------------------------------------------------------------
# Boot seeding — a fresh install must not need a command nobody documented
# ---------------------------------------------------------------------------


async def test_boot_seeding_uses_a_session_and_reports_what_it_inserted(monkeypatch) -> None:
    from src.services import tax_jurisdiction_seed as module

    seen = {}

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(
        "src.config.database.get_session_factory", lambda: (lambda: _Session())
    )

    async def fake_seed(db):
        seen["db"] = db
        return (14, 0)

    monkeypatch.setattr(module, "seed_tax_jurisdictions", fake_seed)

    assert await module.seed_tax_jurisdictions_safely() == (14, 0)
    assert isinstance(seen["db"], _Session)


async def test_a_seed_failure_does_not_stop_boot(monkeypatch) -> None:
    from src.services import tax_jurisdiction_seed as module

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(
        "src.config.database.get_session_factory", lambda: (lambda: _Session())
    )

    async def boom(db):
        raise RuntimeError("database down")

    monkeypatch.setattr(module, "seed_tax_jurisdictions", boom)

    assert await module.seed_tax_jurisdictions_safely() == (0, 0)
