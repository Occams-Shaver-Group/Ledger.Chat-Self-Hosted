"""F52 — every seller-identity field round-trips through the entities API.

pydantic v2 silently drops unknown kwargs and a validator field that the
service never assigns disappears with no error, so this test posts, patches
and re-reads EACH new field through the HTTP API and against the database row.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config.database import get_db
from src.index import app
from src.models.entity import Entity

_SQLITE_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS entities (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        name VARCHAR(255) NOT NULL,
        legal_type VARCHAR(30) NOT NULL DEFAULT 'limited_company',
        framework VARCHAR(20) NOT NULL DEFAULT 'uk-gaap',
        jurisdiction CHAR(2) NOT NULL DEFAULT 'GB',
        tax_system VARCHAR(16) NOT NULL DEFAULT 'vat',
        accounting_basis VARCHAR(8) NOT NULL DEFAULT 'accrual',
        fiscal_year_start VARCHAR(5) NOT NULL DEFAULT '04-06',
        accounting_reference_date DATE,
        migration_mode BOOLEAN NOT NULL DEFAULT 0,
        inventory_unmanaged BOOLEAN NOT NULL DEFAULT 0,
        vat_registered BOOLEAN NOT NULL DEFAULT 0,
        vat_number VARCHAR(20),
        vat_scheme VARCHAR(10),
        address_line1 VARCHAR(255),
        address_line2 VARCHAR(255),
        city VARCHAR(100),
        postcode VARCHAR(20),
        country VARCHAR(100) NOT NULL DEFAULT 'United Kingdom',
        company_number VARCHAR(20),
        email VARCHAR(255),
        phone VARCHAR(50),
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        ledger_name VARCHAR(64) NOT NULL,
        setup_state VARCHAR(16) NOT NULL DEFAULT 'none',
        created_by CHAR(36) NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]

CREATE_FIELDS = {
    "address_line1": "12 High Street",
    "address_line2": "Unit 4",
    "city": "Harrogate",
    "postcode": "HG1 1AA",
    "country": "United Kingdom",
    "company_number": "01234567",
    "email": "hello@harrogatejoinery.co.uk",
    "phone": "01423 000000",
}

UPDATE_FIELDS = {
    "address_line1": "99 New Road",
    "address_line2": "Floor 2",
    "city": "York",
    "postcode": "YO1 7AA",
    "country": "United Kingdom",
    "company_number": "07654321",
    "email": "accounts@harrogatejoinery.co.uk",
    "phone": "01904 111222",
}


@pytest.fixture
async def api():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    db = factory()

    app.dependency_overrides[get_db] = lambda: db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, db
    finally:
        app.dependency_overrides.pop(get_db, None)
        await db.close()
        await engine.dispose()


async def test_seller_identity_fields_round_trip_through_the_api(api) -> None:
    client, db = api

    created = await client.post(
        "/api/v1/entities/",
        json={"name": "Harrogate Joinery Ltd", "vat_registered": True,
              "vat_number": "GB123456789", **CREATE_FIELDS},
    )
    assert created.status_code == 201, created.text
    entity = created.json()["entity"]
    entity_id = entity["id"]
    for field, value in CREATE_FIELDS.items():
        assert entity[field] == value, field

    # Saved, not just echoed.
    row = (
        await db.execute(select(Entity).where(Entity.id == uuid.UUID(entity_id)))
    ).scalar_one()
    assert row.address_line1 == "12 High Street"
    assert row.company_number == "01234567"

    patched = await client.patch(
        f"/api/v1/entities/{entity_id}", json=UPDATE_FIELDS
    )
    assert patched.status_code == 200, patched.text
    for field, value in UPDATE_FIELDS.items():
        assert patched.json()[field] == value, field

    fetched = await client.get(f"/api/v1/entities/{entity_id}")
    assert fetched.status_code == 200, fetched.text
    for field, value in UPDATE_FIELDS.items():
        assert fetched.json()[field] == value, field

    listed = await client.get("/api/v1/entities/")
    assert listed.status_code == 200
    assert listed.json()[0]["postcode"] == "YO1 7AA"


async def test_country_defaults_when_not_supplied(api) -> None:
    """A create without a country still names one (never NULL/None)."""
    client, _db = api

    created = await client.post(
        "/api/v1/entities/", json={"name": "No Country Ltd"}
    )
    assert created.status_code == 201, created.text
    assert created.json()["entity"]["country"] == "United Kingdom"
