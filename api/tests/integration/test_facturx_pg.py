"""F64-2c — the hybrid Factur-X document against a REAL Postgres."""

from __future__ import annotations

import os
from io import BytesIO

import pytest
import pytest_asyncio
from pypdf import PdfReader, PdfWriter
from sqlalchemy import select, text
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


def _stub_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_the_hybrid_is_archived_once_on_real_postgres(db) -> None:
    from src.models.document import Document
    from src.services.document_service import DocumentService
    from src.services.e_invoice import EInvoiceService
    from src.services.factur_x import FacturXService

    _, _, invoice = await _seed(db)
    await DocumentService.store_document(
        db, _stub_pdf(), "invoice.pdf", "application/pdf", invoice_id=invoice.id
    )

    first, document = await FacturXService.build(db, invoice.id)
    second, _ = await FacturXService.build(db, invoice.id)
    assert first == second

    reader = PdfReader(BytesIO(first))
    cii = EInvoiceService.render(
        await EInvoiceService.build(db, invoice.id, profile="facturx"), "cii"
    )
    assert reader.attachments["factur-x.xml"][0] == cii
    assert document.number == "INV-2026-0001"

    rows = (
        await db.execute(
            select(Document).where(
                Document.invoice_id == invoice.id,
                Document.filename.like("%-factur-x.pdf"),
            )
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].content == first
