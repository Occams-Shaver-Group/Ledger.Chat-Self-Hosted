"""F64-2d — official validation against a REAL Postgres-seeded invoice."""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_e_invoice_pg import _seed, URL

pytestmark = pytest.mark.skipif(
    not URL,
    reason="CASH_BASIS_TEST_DATABASE_URL is not set (needs a scratch Postgres)",
)

_TABLES = (
    "documents",
    "invoice_settlements",
    "bill_settlements",
    "bill_fx_revaluations",
    "fx_revaluations",
    "invoice_lines",
    "credit_notes",
    "postings",
    "invoices",
    "transactions",
    "accounts",
    "contacts",
    "entities",
    "users",
)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        existing = await session.scalar(text("select count(*) from entities"))
        if existing and os.environ.get("CASH_BASIS_ALLOW_NONEMPTY") != "1":
            raise RuntimeError(
                "refusing to run against a database that holds entities: point "
                "CASH_BASIS_TEST_DATABASE_URL at a schema-only scratch clone"
            )
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
        yield session
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_postgres_seeded_invoice_passes_the_official_layers(db) -> None:
    from src.services.einvoice_validation import EInvoiceValidationService

    _, _, invoice = await _seed(db)
    # The PG seed's means code is a credit transfer; without an account
    # identifier CII-SR-470 / BR-61 fire. That is the documented limit (the
    # validator reports it) — clear it to prove the clean path.
    invoice.payment_means_code = None
    await db.commit()

    for syntax in ("cii", "ubl"):
        report = await EInvoiceValidationService.validate(
            db, invoice.id, syntax=syntax
        )
        assert report.xsd["status"] == "pass", report.xsd["errors"][:3]
        assert report.schematron["violations"] == [], (
            syntax,
            report.schematron["violations"][:3],
        )
        assert report.status == "pass"
