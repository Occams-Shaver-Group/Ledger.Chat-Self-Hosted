"""Issue #15 — a US company was marked as a UK company in the Company tab.

The live row (entity ``19d642f6-7139-4a1a-8ea8-5b76516f91c1``, "Trumpland")
was created through the API without a postal ``country``. Everything the
jurisdiction decides was right — ``US`` / ``llc`` / ``us-gaap`` / ``USD`` /
``01-01`` / ``sales_tax`` — but ``country`` was ``"United Kingdom"``, because
that literal was the default for every placeholder in the schema and in
:class:`EntityCreate`.

The Company tab prints the postal country inside the seller address
("Business address — printed on every invoice"), so the US company read as a
UK company in exactly the section the reporter named.

The cause is the same one F63-3 already removed for the currency, the fiscal
year and the tax system: a value the jurisdiction profile owns must come FROM
the profile when the caller omits it, not from a UK literal. The profile table
is the single source of truth:

* a US company with no address of its own is a United States company,
* a GB company is still a United Kingdom company,
* an explicit postal country (a US company with a UK establishment) is
  obeyed — it is free text, not a derived fact.

Migration 047 repairs the rows the old default already wrote; these tests pin
both halves: the default and the correction.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.entity_service import EntityService
from src.services.jurisdiction_profiles import JURISDICTION_PROFILES
from src.validators.entity import EntityCreate

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


# ---------------------------------------------------------------------------
# The create default: the jurisdiction names the postal country
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", sorted(JURISDICTION_PROFILES))
def test_a_company_without_a_postal_country_takes_its_jurisdictions_name(
    code: str,
) -> None:
    """Every profile supplies its own name — never the UK literal."""
    profile = JURISDICTION_PROFILES[code]
    data = EntityCreate(
        name=f"{profile.name} Trading Co",
        jurisdiction=code,
        legal_type=profile.legal_types[0],
        framework=profile.frameworks[0],
    )

    assert data.country == profile.name


def test_the_reported_trumpland_create_is_a_united_states_company() -> None:
    """The exact payload shape that produced the reported row, minus country.

    ``POST /api/v1/entities/`` from the Add company form before it asked for
    the seller address: jurisdiction, legal type, framework, currency, fiscal
    year and tax system were all sent; ``country`` was not, so the schema
    default decided it.
    """
    data = EntityCreate(
        name="Trumpland",
        jurisdiction="US",
        legal_type="llc",
        framework="us-gaap",
        tax_system="sales_tax",
        accounting_basis="accrual",
        currency="USD",
        fiscal_year_start="01-01",
    )

    assert data.country == "United States"


def test_a_gb_company_is_still_a_united_kingdom_company() -> None:
    """The legacy default stays true for the legacy book."""
    assert EntityCreate(name="Acme Holdings Ltd").country == "United Kingdom"


def test_an_explicit_postal_country_is_still_obeyed() -> None:
    """``country`` is the printed postal address, free text (F63-1).

    A US company registered in the UK prints the UK — the profile name is a
    DEFAULT, never an override of a caller that named the address.
    """
    data = EntityCreate(
        name="Trumpland Ltd",
        jurisdiction="US",
        legal_type="llc",
        framework="us-gaap",
        country="United Kingdom",
    )

    assert data.country == "United Kingdom"


# ---------------------------------------------------------------------------
# The service's own default (defence in depth)
# ---------------------------------------------------------------------------


@pytest.fixture
def owner_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)

    async def _refresh(obj: object) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()  # type: ignore[attr-defined]
        if getattr(obj, "is_active", None) is None:
            obj.is_active = True  # type: ignore[attr-defined]

    db.refresh = _refresh
    return db


async def test_create_persists_the_jurisdictions_postal_country(
    mock_db: AsyncMock, owner_id: uuid.UUID
) -> None:
    data = EntityCreate(
        name="Trumpland",
        jurisdiction="US",
        legal_type="llc",
        framework="us-gaap",
    )

    entity = await EntityService.create_entity(mock_db, data, created_by=owner_id)

    assert entity.country == "United States"


async def test_the_service_does_not_invent_a_uk_country(
    mock_db: AsyncMock, owner_id: uuid.UUID
) -> None:
    """A caller that never resolved the profile must not get the UK literal.

    The validator fills ``country`` in the normal path; this pins the
    service-level default so a future caller cannot reintroduce the defect by
    constructing a model with the field left empty.
    """
    data = EntityCreate(
        name="Trumpland",
        jurisdiction="US",
        legal_type="llc",
        framework="us-gaap",
    )
    data.country = None

    entity = await EntityService.create_entity(mock_db, data, created_by=owner_id)

    assert entity.country == "United States"


# ---------------------------------------------------------------------------
# Migration 047 repairs the rows the old default already wrote
# ---------------------------------------------------------------------------


class _RecordingOp:
    """Records executed statements without touching a database."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement) -> None:
        self.statements.append(str(statement))


def _load_migration_047():
    path = VERSIONS / "047_entity_country_follows_jurisdiction.py"
    spec = importlib.util.spec_from_file_location("migration_047", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_the_migration_corrects_only_non_gb_rows_carrying_the_uk_default(
    monkeypatch,
) -> None:
    migration = _load_migration_047()
    op = _RecordingOp()
    monkeypatch.setattr(migration, "op", op)

    migration.upgrade()

    assert len(op.statements) == 1
    sql = op.statements[0]
    # The guarded population: a non-GB company still holding the untouched
    # UK placeholder. A GB company, a non-GB company with a real postal
    # country, and any jurisdiction this migration cannot name are left
    # alone (the CASE has no ELSE, so an unlisted code must not be selected
    # — that would write NULL into a NOT NULL column).
    assert "country = 'United Kingdom'" in sql
    assert "jurisdiction IN (" in sql
    assert "'GB'" not in sql
    assert "ELSE" not in sql
    # Each supported jurisdiction is repaired to its own profile name.
    for profile in JURISDICTION_PROFILES.values():
        if profile.code == "GB":
            continue
        assert f"'{profile.name}'" in sql, profile.code
        assert f"'{profile.code}'" in sql, profile.code


def test_the_migration_is_chained_after_046() -> None:
    migration = _load_migration_047()
    assert migration.revision == "047"
    assert migration.down_revision == "046"


def test_the_migration_downgrade_is_a_documented_no_op(monkeypatch) -> None:
    """Reverting would restore a false country on a real company."""
    migration = _load_migration_047()
    op = _RecordingOp()
    monkeypatch.setattr(migration, "op", op)

    migration.downgrade()

    assert op.statements == []
    assert "No-op" in (migration.downgrade.__doc__ or "")
