"""F63 phase 0 — jurisdiction, tax system, accounting basis, and the tax tables.

Covers success criteria 2–7 of ``docs/loop/f63/CONTRACT-F63-1.md``. The unit
suite has no database (the session is mocked, the database is PostgreSQL), so
the contract is carried by the things that are true without one: the model
metadata, the migration's recorded operations, and the validators that turn a
bad value into a 422 instead of a 500 from a CHECK constraint.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from src.models.entity import (
    VALID_ACCOUNTING_BASES,
    VALID_FRAMEWORKS,
    VALID_TAX_SYSTEMS,
    Entity,
)
from src.models.tax import EntityTaxRegistration, TaxJurisdiction
from src.services.entity_service import EntityService, EntityServiceError
from src.validators.entity import EntityCreate, EntityResponse, EntityUpdate
from tests.conftest import NOW

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"

ENTITY_DEFAULTS = (
    ("jurisdiction", "GB"),
    ("tax_system", "vat"),
    ("accounting_basis", "accrual"),
)


# ---------------------------------------------------------------------------
# Criterion 4 — omitting the fields yields GB / vat / accrual
# ---------------------------------------------------------------------------


def test_create_omitting_the_new_fields_yields_the_uk_defaults() -> None:
    data = EntityCreate(name="Acme Holdings Ltd")
    assert data.jurisdiction == "GB"
    assert data.tax_system == "vat"
    assert data.accounting_basis == "accrual"
    # An old client keeps the framework and the printed country it had.
    assert data.framework == "uk-gaap"
    assert data.country == "United Kingdom"


def test_entity_columns_carry_the_same_defaults_in_the_model() -> None:
    table = Entity.__table__
    for name, default in ENTITY_DEFAULTS:
        column = table.c[name]
        assert column.nullable is False
        assert column.default.arg == default
        assert str(column.server_default.arg).strip("'") == default
    assert isinstance(table.c.jurisdiction.type, sa.CHAR)
    assert table.c.jurisdiction.type.length == 2
    assert table.c.tax_system.type.length == 16
    assert table.c.accounting_basis.type.length == 8


def test_the_entity_check_constraints_name_the_allowed_values() -> None:
    checks = {
        c.name: str(c.sqltext)
        for c in Entity.__table__.constraints
        if isinstance(c, sa.CheckConstraint)
    }
    assert "sales_tax" in checks["ck_entities_tax_system"]
    assert "accrual" in checks["ck_entities_accounting_basis"]
    assert "[A-Z]{2}" in checks["ck_entities_jurisdiction"]
    for value in VALID_TAX_SYSTEMS:
        assert value in checks["ck_entities_tax_system"]
    for value in VALID_ACCOUNTING_BASES:
        assert value in checks["ck_entities_accounting_basis"]


# ---------------------------------------------------------------------------
# Criterion 2 — framework="us-gaap" succeeds and round-trips
# ---------------------------------------------------------------------------


@pytest.fixture
def owner_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def mock_db() -> AsyncMock:
    """A mocked session: no name collision, and refresh fills server defaults."""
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
        for stamp in ("created_at", "updated_at"):
            if getattr(obj, stamp, None) is None:
                setattr(obj, stamp, NOW)

    db.refresh = _refresh
    return db


async def test_us_gaap_and_us_fields_round_trip_through_create(
    mock_db: AsyncMock, owner_id: uuid.UUID
) -> None:
    data = EntityCreate(
        name="Buckeye Widgets LLC",
        # F63-3: a US legal type is required — the UK default
        # "limited_company" is refused for a US jurisdiction.
        legal_type="llc",
        framework="us-gaap",
        jurisdiction="us",
        tax_system="sales_tax",
        accounting_basis="cash",
        country="United States",
    )
    entity = await EntityService.create_entity(mock_db, data, created_by=owner_id)

    assert entity.framework == "us-gaap"
    assert entity.jurisdiction == "US"
    assert entity.tax_system == "sales_tax"
    assert entity.accounting_basis == "cash"
    assert entity.country == "United States"

    response = EntityResponse.model_validate(entity)
    assert (response.jurisdiction, response.tax_system) == ("US", "sales_tax")
    assert response.accounting_basis == "cash"


def test_valid_frameworks_include_us_gaap() -> None:
    assert VALID_FRAMEWORKS == ("uk-gaap", "ifrs", "us-gaap")


async def test_update_passes_the_new_fields_through_and_obeys_country(
    mock_db: AsyncMock, owner_id: uuid.UUID
) -> None:
    """``country`` is the printed address: a caller that sets it is obeyed."""
    entity = Entity(
        id=uuid.uuid4(),
        name="Acme Holdings Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name="entity-acme",
        country="United Kingdom",
        created_by=owner_id,
        is_active=True,
    )
    def _execute(stmt, *args, **kwargs):
        result = MagicMock()
        if "fiscal_year_closes" in str(stmt):
            # Slice 2 guard: no close row exists, so the change is allowed.
            result.scalar_one_or_none.return_value = None
        else:
            result.scalar_one_or_none.return_value = entity
        return result

    mock_db.execute = AsyncMock(side_effect=_execute)

    # F63-3: a jurisdiction move is only valid with the whole new profile —
    # the effective-value check (below) refuses a half-moved entity.
    updated = await EntityService.update_entity(
        mock_db,
        entity.id,
        EntityUpdate(
            jurisdiction="US",
            legal_type="llc",
            framework="us-gaap",
            currency="USD",
            tax_system="sales_tax",
            accounting_basis="cash",
            fiscal_year_start="01-01",
            country="United States",
        ),
    )
    assert updated.jurisdiction == "US"
    assert updated.tax_system == "sales_tax"
    assert updated.accounting_basis == "cash"
    # F63: no longer forced back to "United Kingdom".
    assert updated.country == "United States"


async def test_update_omitting_country_leaves_the_stored_value(
    mock_db: AsyncMock, owner_id: uuid.UUID
) -> None:
    entity = Entity(
        id=uuid.uuid4(),
        name="Acme Holdings Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name="entity-acme",
        country="Ireland",
        created_by=owner_id,
        is_active=True,
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = entity
    mock_db.execute = AsyncMock(return_value=result)

    updated = await EntityService.update_entity(
        mock_db, entity.id, EntityUpdate(tax_system="vat")
    )
    assert updated.country == "Ireland"
    assert updated.tax_system == "vat"


# ---------------------------------------------------------------------------
# F63-3 — PATCH validates the EFFECTIVE values, not just the sent ones
# ---------------------------------------------------------------------------


@pytest.fixture
def stored_gb_entity() -> Entity:
    """A GB row exactly as the database returns one after migration 036."""
    return Entity(
        id=uuid.uuid4(),
        name="Acme Holdings Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name="entity-acme",
        country="United Kingdom",
        created_by=uuid.uuid4(),
        is_active=True,
    )


def _stored(mock_db: AsyncMock, entity: Entity) -> Entity:
    result = MagicMock()
    result.scalar_one_or_none.return_value = entity
    mock_db.execute = AsyncMock(return_value=result)
    return entity


async def test_patch_with_an_invalid_legal_type_is_422_and_changes_nothing(
    mock_db: AsyncMock, stored_gb_entity: Entity
) -> None:
    """Migration 037 dropped the CHECK; the service must refuse instead."""
    entity = _stored(mock_db, stored_gb_entity)

    with pytest.raises(EntityServiceError) as excinfo:
        await EntityService.update_entity(
            mock_db, entity.id, EntityUpdate(legal_type="nonsense")
        )

    assert excinfo.value.status_code == 422
    assert "legal_type" in excinfo.value.message
    # The row is untouched: nothing was setattr'd and nothing was committed.
    assert entity.legal_type == "limited_company"
    assert mock_db.commit.await_count == 0


async def test_patch_to_us_with_gbp_currency_is_422(
    mock_db: AsyncMock, stored_gb_entity: Entity
) -> None:
    """A half-moved entity: US jurisdiction and legal type, UK currency."""
    entity = _stored(mock_db, stored_gb_entity)

    with pytest.raises(EntityServiceError) as excinfo:
        await EntityService.update_entity(
            mock_db,
            entity.id,
            EntityUpdate(
                jurisdiction="US", legal_type="llc", framework="us-gaap"
            ),
        )

    assert excinfo.value.status_code == 422
    assert "currency" in excinfo.value.message
    assert entity.jurisdiction == "GB"
    assert entity.currency == "GBP"
    assert mock_db.commit.await_count == 0


async def test_patch_of_a_valid_uk_legal_type_still_passes(
    mock_db: AsyncMock, stored_gb_entity: Entity
) -> None:
    """The existing PATCH contract survives: a valid GB change is a 200."""
    entity = _stored(mock_db, stored_gb_entity)

    updated = await EntityService.update_entity(
        mock_db, entity.id, EntityUpdate(legal_type="partnership")
    )

    assert updated.legal_type == "partnership"
    assert mock_db.commit.await_count == 1


def test_patch_with_an_impossible_fiscal_year_is_refused() -> None:
    with pytest.raises(ValidationError):
        EntityUpdate(fiscal_year_start="99-99")


# ---------------------------------------------------------------------------
# Slice 2 — legal-type-aware defaults and accounting_reference_date
# ---------------------------------------------------------------------------


def test_limited_company_defaults_to_ct_year_1_april() -> None:
    data = EntityCreate(name="Acme Holdings Ltd")
    assert data.legal_type == "limited_company"
    assert data.fiscal_year_start == "04-01"


def test_limited_company_with_ard_defaults_to_day_after_ard() -> None:
    data = EntityCreate(
        name="Acme Holdings Ltd",
        accounting_reference_date=date(2026, 6, 30),
    )
    assert data.fiscal_year_start == "07-01"
    assert data.accounting_reference_date == date(2026, 6, 30)


@pytest.mark.parametrize("legal_type", ["sole_trader", "partnership"])
def test_sole_trader_and_partnership_default_to_uk_tax_year(legal_type: str) -> None:
    data = EntityCreate(name="Acme Trade", legal_type=legal_type)
    assert data.fiscal_year_start == "04-06"


def test_explicit_fiscal_year_start_is_preserved() -> None:
    data = EntityCreate(
        name="Acme Holdings Ltd",
        legal_type="limited_company",
        fiscal_year_start="01-01",
    )
    assert data.fiscal_year_start == "01-01"


def test_accounting_reference_date_round_trips_through_response() -> None:
    ard = date(2026, 6, 30)
    entity = Entity(
        id=uuid.uuid4(),
        name="Acme Holdings Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="07-01",
        accounting_reference_date=ard,
        vat_registered=False,
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name="entity-acme",
        country="United Kingdom",
        created_by=uuid.uuid4(),
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    response = EntityResponse.model_validate(entity)
    assert response.accounting_reference_date == ard


async def test_create_and_update_carry_accounting_reference_date(
    mock_db: AsyncMock, owner_id: uuid.UUID
) -> None:
    ard = date(2026, 6, 30)
    data = EntityCreate(name="Acme Holdings Ltd", accounting_reference_date=ard)
    created = await EntityService.create_entity(
        mock_db, data, created_by=owner_id
    )
    assert created.accounting_reference_date == ard

    updated_ard = date(2027, 3, 31)
    result = MagicMock()
    result.scalar_one_or_none.return_value = created
    mock_db.execute = AsyncMock(return_value=result)
    updated = await EntityService.update_entity(
        mock_db, created.id, EntityUpdate(accounting_reference_date=updated_ard)
    )
    assert updated.accounting_reference_date == updated_ard


# ---------------------------------------------------------------------------
# Criterion 3 — framework="frs-102" is a validated 422, not a CHECK 500
# ---------------------------------------------------------------------------


def test_unknown_framework_is_rejected_by_the_validator() -> None:
    with pytest.raises(ValidationError):
        EntityCreate(name="Acme Holdings Ltd", framework="frs-102")


def test_the_framework_check_admits_us_gaap_and_not_frs_102() -> None:
    check = next(
        c
        for c in Entity.__table__.constraints
        if c.name == "ck_entities_framework"
    )
    sql = str(check.sqltext)
    assert "us-gaap" in sql
    assert "frs-102" not in sql


def test_unknown_tax_system_and_basis_are_rejected() -> None:
    with pytest.raises(ValidationError):
        EntityCreate(name="Acme Holdings Ltd", tax_system="gst")
    with pytest.raises(ValidationError):
        EntityCreate(name="Acme Holdings Ltd", accounting_basis="modified")


# ---------------------------------------------------------------------------
# Criterion 5 — jurisdiction is exactly two letters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["USA", "G1", "", "U", "12", "G B"])
def test_a_jurisdiction_that_is_not_two_letters_is_a_422(bad: str) -> None:
    with pytest.raises(ValidationError):
        EntityCreate(name="Acme Holdings Ltd", jurisdiction=bad)
    with pytest.raises(ValidationError):
        EntityUpdate(jurisdiction=bad)


def test_jurisdiction_is_normalised_to_upper_case() -> None:
    assert EntityCreate(name="Acme Holdings Ltd", jurisdiction="gb").jurisdiction == "GB"


def test_an_explicit_null_jurisdiction_on_update_is_refused() -> None:
    # NOT NULL in the database: refuse it in Python rather than 500 later.
    with pytest.raises(ValidationError):
        EntityUpdate(jurisdiction=None)
    with pytest.raises(ValidationError):
        EntityUpdate(tax_system=None)
    # Omitting them stays legal — a partial update touches nothing else.
    assert EntityUpdate().model_dump(exclude_unset=True) == {}


# ---------------------------------------------------------------------------
# Criterion 6 — tax_jurisdictions refuses a duplicate (country, state, locality)
# ---------------------------------------------------------------------------


def test_tax_jurisdiction_uniqueness_is_declared_on_the_model() -> None:
    """Uniqueness is a functional INDEX, not a UNIQUE constraint.

    A plain UNIQUE(country, state, locality) is NULL-permissive in Postgres, so
    the country-level rows (state NULL) could be inserted twice — which is
    exactly the shape the UK VAT seed takes. COALESCE makes "no state" a value.
    """
    indexes = {
        index.name: index for index in TaxJurisdiction.__table__.indexes
    }
    scope = indexes["ux_tax_jurisdictions_scope"]
    assert scope.unique is True
    rendered = str(scope.expressions[0])
    assert "country" in rendered
    assert any("COALESCE" in str(expr) for expr in scope.expressions)


def test_tax_jurisdiction_rate_is_an_integer_in_basis_points() -> None:
    table = TaxJurisdiction.__table__
    assert isinstance(table.c.rate_bp.type, sa.Integer)
    assert table.c.rate_bp.nullable is False
    assert isinstance(table.c.country.type, sa.CHAR)
    assert table.c.country.type.length == 2
    assert table.c.state.nullable is True
    assert table.c.locality.nullable is True
    assert table.c.recoverable.nullable is False
    assert table.c.recoverable.default.arg is False


# ---------------------------------------------------------------------------
# Criterion 7 — CASCADE with the entity, RESTRICT on the jurisdiction
# ---------------------------------------------------------------------------


def test_registration_foreign_keys_declare_cascade_and_restrict() -> None:
    fks = {fk.parent.name: fk for fk in EntityTaxRegistration.__table__.foreign_keys}
    assert fks["entity_id"].target_fullname == "entities.id"
    assert fks["entity_id"].ondelete == "CASCADE"
    assert fks["tax_jurisdiction_id"].target_fullname == "tax_jurisdictions.id"
    assert fks["tax_jurisdiction_id"].ondelete == "RESTRICT"


def test_one_registration_per_entity_and_jurisdiction() -> None:
    uniques = [
        [column.name for column in c.columns]
        for c in EntityTaxRegistration.__table__.constraints
        if isinstance(c, sa.UniqueConstraint)
    ]
    assert ["entity_id", "tax_jurisdiction_id"] in uniques


# ---------------------------------------------------------------------------
# Migration 036 — recorded operations (no database)
# ---------------------------------------------------------------------------


class _RecordingOp:
    """Records alembic operations instead of running them against a database."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_column(self, table, column):
        self.calls.append(("add_column", table, column))

    def alter_column(self, table, name, **kw):
        self.calls.append(("alter_column", table, name, kw))

    def drop_column(self, table, name):
        self.calls.append(("drop_column", table, name))

    def drop_constraint(self, name, table, type_):
        self.calls.append(("drop_constraint", name, table, type_))

    def create_check_constraint(self, name, table, condition):
        self.calls.append(("create_check_constraint", name, table, condition))

    def create_index(self, name, table, columns, **kw):
        self.calls.append(("create_index", name, table, columns, kw))

    def drop_index(self, name, table=None, **kw):
        self.calls.append(("drop_index", name, table, kw))

    def create_table(self, name, *items, **kw):
        # Build the real Table so FKs and UNIQUE constraints resolve against
        # the columns exactly as alembic would attach them.
        table = sa.Table(name, sa.MetaData(), *items, **kw)
        self.calls.append(("create_table", name, table))

    def drop_table(self, name):
        self.calls.append(("drop_table", name))

    def execute(self, statement):
        self.calls.append(("execute", str(statement)))


def _load_migration():
    path = VERSIONS / "036_jurisdiction_and_tax.py"
    spec = importlib.util.spec_from_file_location("migration_036", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _columns_of(table: sa.Table) -> dict[str, sa.Column]:
    return {column.name: column for column in table.columns}


def _uniques_of(table: sa.Table) -> list[list[str]]:
    return [
        [column.name for column in c.columns]
        for c in table.constraints
        if isinstance(c, sa.UniqueConstraint)
    ]


def test_036_sits_on_035() -> None:
    migration = _load_migration()
    assert migration.revision == "036"
    assert migration.down_revision == "035"


def test_036_upgrade_adds_backfills_widens_and_creates() -> None:
    migration = _load_migration()
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    kinds = [call[0] for call in recorder.calls]
    # Nullable column → explicit backfill → NOT NULL + server default.
    assert kinds[:3] == ["add_column"] * 3
    assert kinds[3] == "execute"
    assert kinds[4:7] == ["alter_column"] * 3

    added = {
        call[2].name: call[2]
        for call in recorder.calls
        if call[0] == "add_column"
    }
    assert set(added) == {"jurisdiction", "tax_system", "accounting_basis"}
    assert all(column.nullable is True for column in added.values())

    backfill = next(call[1] for call in recorder.calls if call[0] == "execute")
    assert "UPDATE entities" in backfill
    for value in ("'GB'", "'vat'", "'accrual'"):
        assert value in backfill
    assert "COALESCE" in backfill  # a row that already has a value keeps it

    altered = {
        call[2]: call[3] for call in recorder.calls if call[0] == "alter_column"
    }
    for name, default in ENTITY_DEFAULTS:
        assert altered[name]["nullable"] is False
        assert str(altered[name]["server_default"]).strip("'") == default

    dropped = [
        call[1] for call in recorder.calls if call[0] == "drop_constraint"
    ]
    assert dropped == ["ck_entities_framework"]

    checks = {
        call[1]: call[3]
        for call in recorder.calls
        if call[0] == "create_check_constraint"
    }
    assert "us-gaap" in checks["ck_entities_framework"]
    assert "sales_tax" in checks["ck_entities_tax_system"]
    assert "accrual" in checks["ck_entities_accounting_basis"]
    assert "ck_entities_jurisdiction" in checks

    tables = [call[1] for call in recorder.calls if call[0] == "create_table"]
    assert tables == ["tax_jurisdictions", "entity_tax_registrations"]

    taxa = next(
        call for call in recorder.calls
        if call[0] == "create_table" and call[1] == "tax_jurisdictions"
    )
    taxa_columns = _columns_of(taxa[2])
    assert taxa_columns["rate_bp"].nullable is False
    assert isinstance(taxa_columns["rate_bp"].type, sa.Integer)
    # Uniqueness is a functional index created beside the table, because a
    # plain UNIQUE(country, state, locality) is NULL-permissive in Postgres.
    scope_index = next(
        call for call in recorder.calls
        if call[0] == "create_index" and call[1] == "ux_tax_jurisdictions_scope"
    )
    assert scope_index[2] == "tax_jurisdictions"
    rendered = [str(part) for part in scope_index[3]]
    assert rendered[0] == "country"
    assert all("COALESCE" in part for part in rendered[1:-1])
    # A jurisdiction HAS several rates (UK 20/5/0/exempt), so the key ends
    # with the label — without it a country could hold exactly one rate.
    assert rendered[-1] == "label"
    assert scope_index[4].get("unique") is True

    registrations = next(
        call for call in recorder.calls
        if call[0] == "create_table" and call[1] == "entity_tax_registrations"
    )
    reg_columns = _columns_of(registrations[2])
    reg_fks = {
        column.name: next(iter(column.foreign_keys))
        for column in reg_columns.values()
        if column.foreign_keys
    }
    assert ["entity_id", "tax_jurisdiction_id"] in _uniques_of(registrations[2])
    assert reg_fks["entity_id"].target_fullname == "entities.id"
    assert reg_fks["entity_id"].ondelete == "CASCADE"
    assert reg_fks["tax_jurisdiction_id"].target_fullname == "tax_jurisdictions.id"
    assert reg_fks["tax_jurisdiction_id"].ondelete == "RESTRICT"


def test_036_downgrade_returns_to_035_cleanly() -> None:
    migration = _load_migration()
    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()

    kinds = [call[0] for call in recorder.calls]
    # Registrations go before the jurisdiction they reference, and the
    # functional index goes before its table.
    assert kinds[:3] == ["drop_table", "drop_index", "drop_table"]
    assert recorder.calls[0][1] == "entity_tax_registrations"
    assert recorder.calls[1][1] == "ux_tax_jurisdictions_scope"
    assert recorder.calls[2][1] == "tax_jurisdictions"

    dropped_checks = [
        call[1] for call in recorder.calls if call[0] == "drop_constraint"
    ]
    assert set(dropped_checks) == {
        "ck_entities_jurisdiction",
        "ck_entities_tax_system",
        "ck_entities_accounting_basis",
        "ck_entities_framework",
    }

    recreated = [
        call for call in recorder.calls if call[0] == "create_check_constraint"
    ]
    assert len(recreated) == 1
    assert recreated[0][1] == "ck_entities_framework"
    assert "us-gaap" not in recreated[0][3]  # back to the F11 two-value check

    dropped_columns = [
        call[2] for call in recorder.calls if call[0] == "drop_column"
    ]
    assert set(dropped_columns) == {"jurisdiction", "tax_system", "accounting_basis"}
