"""Invoice entity isolation and credit-note bounds (workstream
``financial-idor-approval``, baseline ef29aa0).

Red at ef29aa0:

- ``InvoiceService.get_invoice`` / ``get_invoice_pdf`` never looked at the
  request's entity: one company could read another company's invoice (and
  download its PDF) by id. ``list_invoices`` already accepted ``entity_id``
  but the read routes did not carry the scope; both now answer 404.
- ``create_invoice`` / ``update_invoice`` accepted any ``contact_id``: a
  customer card owned by company B could be stamped on company A's invoice,
  and the AR ledger followed it. A contact stamped with another entity is
  refused (422 ``contact_entity_mismatch``); a NULL legacy contact is allowed.
- ``create_credit_note`` priced arbitrary lines and could credit MORE than
  the invoice charged (negative totals are money). A credit note total above
  the invoice's own total is refused (422 ``credit_note_exceeds_invoice``).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.contact import Contact
from src.models.invoice import Invoice
from src.services.invoice_service import (
    InvoiceNotFoundError,
    InvoiceService,
    InvoiceServiceError,
)
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate, InvoiceUpdate

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _invoice(
    *,
    entity_id: uuid.UUID | None = ENTITY_A,
    status: str = "draft",
    total: int = 12_000,
) -> Invoice:
    return Invoice(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        contact_id=uuid.uuid4(),
        entity_id=entity_id,
        status=status,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31),
        subtotal=total,
        vat_total=0,
        total=total,
        currency="GBP",
        created_at=NOW,
        updated_at=NOW,
        lines=[],
    )


def _contact(entity_id: uuid.UUID | None) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        entity_id=entity_id,
        type="customer",
        name="Acme Ltd",
        status="active",
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _client(db) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="accountant", is_active=True
    )
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


# ---------------------------------------------------------------------------
# 2. Scoped reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_invoice_hides_another_entitys_row() -> None:
    invoice = _invoice(entity_id=ENTITY_A)
    db = AsyncMock()
    db.get = AsyncMock(return_value=invoice)

    with patch(
        "src.services.invoice_service._invoice_to_response",
        return_value="response",
    ) as mapper:
        own = await InvoiceService.get_invoice(
            db, invoice.id, entity_id=ENTITY_A
        )
        foreign = await InvoiceService.get_invoice(
            db, invoice.id, entity_id=ENTITY_B
        )

    assert own == "response"
    assert mapper.call_count == 1
    assert foreign is None


def test_get_invoice_route_answers_404_for_another_books_invoice() -> None:
    invoice = _invoice(entity_id=ENTITY_A)
    db = AsyncMock()
    db.get = AsyncMock(return_value=invoice)
    client = _client(db)

    with patch(
        "src.services.invoice_service._invoice_to_response",
        return_value=None,
    ):
        foreign = client.get(
            f"/api/v1/invoices/{invoice.id}",
            params={"entity_id": str(ENTITY_B)},
        )

    assert foreign.status_code == 404


def test_get_invoice_route_passes_the_requested_scope() -> None:
    client = _client(SimpleNamespace())

    with patch(
        "src.services.invoice_service.InvoiceService.get_invoice",
        new_callable=AsyncMock,
        return_value=None,
    ) as reading:
        response = client.get(
            f"/api/v1/invoices/{uuid.uuid4()}",
            params={"entity_id": str(ENTITY_B)},
        )

    assert response.status_code == 404
    assert reading.await_args.kwargs["entity_id"] == ENTITY_B


@pytest.mark.asyncio
async def test_get_invoice_pdf_refuses_another_entitys_invoice() -> None:
    invoice = _invoice(entity_id=ENTITY_A)
    db = AsyncMock()
    db.get = AsyncMock(return_value=invoice)

    with pytest.raises(InvoiceNotFoundError):
        await InvoiceService.get_invoice_pdf(
            db, invoice.id, entity_id=ENTITY_B
        )


def test_the_pdf_route_answers_404_before_serving_bytes() -> None:
    invoice = _invoice(entity_id=ENTITY_A)
    db = AsyncMock()
    db.get = AsyncMock(return_value=invoice)
    client = _client(db)

    response = client.get(
        f"/api/v1/invoices/{invoice.id}/pdf",
        params={"entity_id": str(ENTITY_B)},
    )

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 3. A contact from another entity cannot be invoiced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_invoice_refuses_another_entitys_contact() -> None:
    contact = _contact(ENTITY_B)
    entity = SimpleNamespace(tax_system="vat", currency="GBP", name="A Ltd")
    db = AsyncMock()

    async def _get(model, ident, **kwargs):
        if model is Contact:
            return contact
        return entity

    db.get = AsyncMock(side_effect=_get)
    data = InvoiceCreate(
        contact_id=contact.id,
        entity_id=ENTITY_A,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31),
        lines=[
            InvoiceLineCreate(
                description="Consulting", unit_price=10_000, vat_rate="20%"
            )
        ],
    )

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.create_invoice(db, data)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "contact_entity_mismatch"


@pytest.mark.asyncio
async def test_a_legacy_contact_without_an_entity_is_still_allowed() -> None:
    """The guard must not refuse the legacy NULL scope."""
    contact = _contact(None)
    InvoiceService._assert_contact_entity(contact, ENTITY_A)  # does not raise


@pytest.mark.asyncio
async def test_update_invoice_refuses_another_entitys_contact() -> None:
    invoice = _invoice(entity_id=ENTITY_A)
    contact = _contact(ENTITY_B)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_FirstResult(invoice))

    async def _get(model, ident, **kwargs):
        return contact

    db.get = AsyncMock(side_effect=_get)

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.update_invoice(
            db, invoice.id, InvoiceUpdate(contact_id=contact.id)
        )

    assert exc_info.value.error_type == "contact_entity_mismatch"


class _FirstResult:
    """A SELECT ... FOR UPDATE result for the single invoice row."""

    def __init__(self, value) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value


# ---------------------------------------------------------------------------
# 4. A credit note cannot exceed the invoice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_credit_note_cannot_exceed_the_invoice_total() -> None:
    invoice = _invoice(entity_id=ENTITY_A, status="sent", total=10_000)
    entity = SimpleNamespace(tax_system="vat")
    db = AsyncMock()
    db.get = AsyncMock(side_effect=lambda model, ident, **kwargs: (
        invoice if model is Invoice else entity
    ))

    # 2 × £100 at 20% = £240 credited against a £100 invoice.
    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[
                InvoiceLineCreate(
                    description="Over-credit", unit_price=10_000, quantity=2,
                    vat_rate="20%",
                )
            ],
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "credit_note_exceeds_invoice"
    # Nothing was written: the refusal is before the credit note row.
    db.add.assert_not_called()


# ---------------------------------------------------------------------------
# Entity-scope residual — an OMITTED ?entity_id= used to mean "any book"
# ---------------------------------------------------------------------------
# The routes scoped only when the caller sent the parameter; omitting it left
# ``entity_id=None`` at the service, which is "no filter". The request's book
# is now resolved (explicit > single active > 409 ambiguous) first, and a row
# from another book answers 404 on reads and writes alike.


class _ActiveEntity:
    def __init__(self, entity_id: uuid.UUID) -> None:
        self.id = entity_id
        self.is_active = True


class _ScalarResult:
    def __init__(self, value=None) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalar_one(self):
        return self._value

    def first(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return []


class _EntityRows:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _ScopedInvoiceSession:
    """Answers the active-entity lookup, the invoice load and settlement probe."""

    def __init__(self, entities, invoice) -> None:
        self.entities = list(entities)
        self.invoice = invoice

    async def execute(self, statement):
        sql = str(statement)
        if "FROM entities" in sql:
            return _EntityRows(self.entities)
        return _ScalarResult(None)

    async def get(self, model, pk, **kwargs):
        from src.models.invoice import Invoice

        if model is Invoice:
            return self.invoice
        return None


def test_a_read_without_the_parameter_is_scoped_to_the_active_company() -> None:
    foreign = _invoice(entity_id=ENTITY_B)
    client = _client(_ScopedInvoiceSession([_ActiveEntity(ENTITY_A)], foreign))

    response = client.get(f"/api/v1/invoices/{foreign.id}")

    assert response.status_code == 404, response.text


def test_a_read_without_the_parameter_answers_the_active_books_invoice() -> None:
    own = _invoice(entity_id=ENTITY_A)
    client = _client(_ScopedInvoiceSession([_ActiveEntity(ENTITY_A)], own))

    response = client.get(f"/api/v1/invoices/{own.id}")

    assert response.status_code == 200, response.text


def test_a_write_without_the_parameter_cannot_reach_another_books_invoice() -> None:
    """Sending company B's invoice from company A's session is a 404."""
    foreign = _invoice(entity_id=ENTITY_B, status="draft")
    client = _client(_ScopedInvoiceSession([_ActiveEntity(ENTITY_A)], foreign))

    with patch(
        "src.routes.invoices.InvoiceService.send_invoice",
        new_callable=AsyncMock,
    ) as sending:
        response = client.post(f"/api/v1/invoices/{foreign.id}/send")

    assert response.status_code == 404, response.text
    sending.assert_not_awaited()


def test_a_list_without_the_parameter_scopes_to_the_active_company() -> None:
    client = _client(_ScopedInvoiceSession([_ActiveEntity(ENTITY_A)], None))

    with patch(
        "src.routes.invoices.InvoiceService.list_invoices",
        new_callable=AsyncMock,
        return_value=([], 0),
    ) as listing:
        response = client.get("/api/v1/invoices/")

    assert response.status_code == 200, response.text
    assert listing.await_args.kwargs["entity_id"] == ENTITY_A


def test_a_create_without_a_body_entity_is_stamped_with_the_active_company() -> None:
    client = _client(_ScopedInvoiceSession([_ActiveEntity(ENTITY_A)], None))

    with patch(
        "src.routes.invoices.InvoiceService.create_invoice",
        new_callable=AsyncMock,
        return_value=_invoice(entity_id=ENTITY_A),
    ) as creating:
        response = client.post(
            "/api/v1/invoices/",
            json={
                "contact_id": str(uuid.uuid4()),
                "issue_date": "2026-12-01",
                "due_date": "2026-12-31",
                "lines": [
                    {
                        "description": "Consulting",
                        "unit_price": 10_000,
                        "vat_rate": "20%",
                    }
                ],
            },
        )

    assert response.status_code == 201, response.text
    assert creating.await_args.args[1].entity_id == ENTITY_A
