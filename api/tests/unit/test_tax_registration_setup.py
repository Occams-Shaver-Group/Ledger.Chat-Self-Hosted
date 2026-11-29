"""F63-3 — writing an entity's tax registrations after a successful setup.

The registration is the entity's own fact and lands only once the books exist.
A US create with ``["OH"]`` makes exactly one row; repeating it adds nothing;
GB/EU with a VAT number makes the country-level row and stores the number.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.entity import Entity
from src.models.tax import TaxJurisdiction
from src.services.tax_registration_service import (
    TaxRegistrationError,
    register,
    resolve_state_jurisdictions,
)

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


class _Scalars:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _Result:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> _Scalars:
        return _Scalars(self._rows)


def make_db(*results: list) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.execute = AsyncMock(side_effect=[_Result(rows) for rows in results])
    return db


def make_jurisdiction(
    *,
    country: str = "US",
    state: str | None = "OH",
    label: str = "Ohio (state + local, blended)",
    rate_bp: int = 725,
) -> TaxJurisdiction:
    return TaxJurisdiction(
        id=uuid.uuid4(),
        country=country,
        state=state,
        locality=None,
        label=label,
        rate_bp=rate_bp,
        recoverable=False,
    )


def make_entity(
    *,
    vat_registered: bool = False,
    vat_number: str | None = None,
    jurisdiction: str = "US",
) -> Entity:
    return Entity(
        id=uuid.uuid4(),
        name="Buckeye Widgets LLC",
        legal_type="llc" if jurisdiction == "US" else "limited_company",
        framework="us-gaap" if jurisdiction == "US" else "uk-gaap",
        fiscal_year_start="01-01" if jurisdiction == "US" else "04-06",
        vat_registered=vat_registered,
        vat_number=vat_number,
        vat_scheme=None,
        currency="USD" if jurisdiction == "US" else "GBP",
        jurisdiction=jurisdiction,
        tax_system="sales_tax" if jurisdiction == "US" else "vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=uuid.uuid4(),
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# resolve_state_jurisdictions
# ---------------------------------------------------------------------------


async def test_state_codes_are_normalised_and_deduplicated() -> None:
    ohio = make_jurisdiction()
    db = make_db([ohio])

    resolved = await resolve_state_jurisdictions(db, "US", [" oh ", "OH"])

    assert resolved == [ohio]
    stmt = db.execute.await_args.args[0]
    assert stmt.compile().params == {"country_1": "US", "state_1": ["OH"]}


async def test_an_unknown_state_refuses_the_whole_batch() -> None:
    db = make_db([make_jurisdiction()])

    with pytest.raises(TaxRegistrationError) as excinfo:
        await resolve_state_jurisdictions(db, "US", ["OH", "ZZ"])

    assert excinfo.value.missing == ["ZZ"]
    assert "US-ZZ" in str(excinfo.value)


async def test_no_state_codes_is_an_empty_resolution_without_a_query() -> None:
    db = make_db()
    assert await resolve_state_jurisdictions(db, "US", []) == []
    assert db.execute.await_count == 0


# ---------------------------------------------------------------------------
# register — US states
# ---------------------------------------------------------------------------


async def test_us_ohio_creates_exactly_one_row() -> None:
    ohio = make_jurisdiction()
    entity = make_entity()
    db = make_db([ohio], [])  # jurisdictions, then existing registrations

    created = await register(db, entity, "US", ["OH"])

    assert len(created) == 1
    row = created[0]
    assert row.entity_id == entity.id
    assert row.tax_jurisdiction_id == ohio.id
    assert row.registration_number is None  # a state permit is not a VAT number
    db.add.assert_called_once_with(row)
    db.commit.assert_awaited_once()


async def test_repeating_the_registration_is_idempotent() -> None:
    ohio = make_jurisdiction()
    entity = make_entity()
    db = make_db([ohio], [ohio.id])  # already registered

    created = await register(db, entity, "US", ["OH"])

    assert created == []
    db.add.assert_not_called()
    db.commit.assert_not_awaited()


async def test_two_states_create_two_rows() -> None:
    ohio = make_jurisdiction()
    california = make_jurisdiction(
        state="CA", label="California (state + local, blended)", rate_bp=875
    )
    entity = make_entity()
    db = make_db([california, ohio], [])

    created = await register(db, entity, "US", ["OH", "CA"])

    assert {row.tax_jurisdiction_id for row in created} == {ohio.id, california.id}
    assert db.add.call_count == 2


# ---------------------------------------------------------------------------
# register — country-level VAT
# ---------------------------------------------------------------------------


async def test_gb_with_a_vat_number_creates_the_country_level_row() -> None:
    gb_vat = make_jurisdiction(
        country="GB", state=None, label="20%", rate_bp=2000
    )
    entity = make_entity(
        vat_registered=True, vat_number="GB123456789", jurisdiction="GB"
    )
    db = make_db([gb_vat], [])

    created = await register(db, entity, "GB")

    assert len(created) == 1
    assert created[0].tax_jurisdiction_id == gb_vat.id
    assert created[0].registration_number == "GB123456789"


async def test_eu_with_a_vat_id_creates_the_country_level_row() -> None:
    de_vat = make_jurisdiction(
        country="DE", state=None, label="EU standard — Germany", rate_bp=1900
    )
    entity = make_entity(
        vat_registered=True, vat_number="DE123456789", jurisdiction="DE"
    )
    db = make_db([de_vat], [])

    created = await register(db, entity, "DE")

    assert len(created) == 1
    assert created[0].registration_number == "DE123456789"


async def test_vat_registered_without_a_number_registers_nothing() -> None:
    entity = make_entity(vat_registered=True, vat_number=None, jurisdiction="GB")
    db = make_db()

    assert await register(db, entity, "GB") == []
    assert db.execute.await_count == 0


async def test_not_vat_registered_registers_nothing() -> None:
    entity = make_entity(vat_registered=False, vat_number="GB123", jurisdiction="GB")
    db = make_db()

    assert await register(db, entity, "GB") == []
    assert db.execute.await_count == 0


async def test_a_country_without_a_country_level_row_registers_nothing() -> None:
    entity = make_entity(vat_registered=True, vat_number="XX1", jurisdiction="GB")
    db = make_db([])  # no country-level rate row

    assert await register(db, entity, "GB") == []
    db.add.assert_not_called()
