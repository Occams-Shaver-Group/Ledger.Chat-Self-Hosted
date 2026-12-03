"""Unit tests for Invoice routes using FastAPI TestClient with mocked service layer."""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

# Ensure DATABASE_URL is set before importing app (mirrors conftest.py)
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/test_db",
)

from src.index import app
from src.services.invoice_service import (
    ContactNotFoundError,
    InvoiceLifecycleError,
    InvoiceNotFoundError,
)
from src.validators.invoice import (
    CreditNoteResponse,
    InvoiceLineResponse,
    InvoiceListResponse,
    InvoiceResponse,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

INVOICE_ID = uuid.uuid4()
CONTACT_ID = uuid.uuid4()
TX_ID = uuid.uuid4()
APPROVAL_ID = uuid.uuid4()
NOW = "2026-06-27T12:00:00Z"
TODAY = date(2026, 6, 27)

SAMPLE_LINE: dict = {
    "id": str(uuid.uuid4()),
    "invoice_id": str(INVOICE_ID),
    "description": "Consulting services",
    "quantity": 10,
    "unit_price": 8500,
    "vat_rate": "20%",
    "vat_amount": 17000,
    "line_total": 102000,
    "sort_order": 0,
}

SAMPLE_INVOICE_RESPONSE: dict = {
    "id": str(INVOICE_ID),
    "reference": None,
    "contact_id": str(CONTACT_ID),
    "status": "draft",
    "issue_date": "2026-06-27",
    "due_date": "2026-07-27",
    "subtotal": 85000,
    "vat_total": 17000,
    "total": 102000,
    "currency": "GBP",
    "notes": None,
    "sent_at": None,
    "viewed_at": None,
    "paid_at": None,
    "created_at": NOW,
    "updated_at": NOW,
    # F55 — NULL until the invoice is approved.
    "transaction_id": None,
    "transaction_status": None,
    "lines": [SAMPLE_LINE],
}

SAMPLE_CREDIT_NOTE_RESPONSE: dict = {
    "id": str(uuid.uuid4()),
    "invoice_id": str(INVOICE_ID),
    "reference": f"CN-{datetime.now(timezone.utc).year}-0001",
    "contact_id": str(CONTACT_ID),
    "total": -102000,
    "reason": "Duplicate invoice",
    "created_at": NOW,
}


def make_response(**overrides) -> InvoiceResponse:
    """Build an InvoiceResponse with defaults overridden."""
    data = SAMPLE_INVOICE_RESPONSE.copy()
    data.update(overrides)
    data["id"] = str(data.get("id", INVOICE_ID))
    data["contact_id"] = str(data.get("contact_id", CONTACT_ID))
    if "lines" not in data:
        data["lines"] = [SAMPLE_LINE]
    return InvoiceResponse(**data)


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI TestClient."""
    return TestClient(app)


# ---------------------------------------------------------------------------
# POST / — create_invoice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_invoice_success(client: TestClient) -> None:
    """Should create invoice and return 201."""
    with patch(
        "src.routes.invoices.InvoiceService.create_invoice",
        new_callable=AsyncMock,
    ) as mock_create:
        mock_create.return_value = make_response(status="draft")
        response = client.post(
            "/api/v1/invoices/",
            json={
                "contact_id": str(CONTACT_ID),
                "issue_date": "2026-06-27",
                "due_date": "2026-07-27",
                "lines": [
                    {
                        "description": "Test service",
                        "quantity": 1,
                        "unit_price": 85000,
                        "vat_rate": "20%",
                    }
                ],
            },
        )

    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "draft"
    assert data["total"] == 102000


@pytest.mark.asyncio
async def test_create_invoice_contact_not_found(client: TestClient) -> None:
    """Should return 404 when contact not found."""
    with patch(
        "src.routes.invoices.InvoiceService.create_invoice",
        new_callable=AsyncMock,
    ) as mock_create:
        mock_create.side_effect = ContactNotFoundError(CONTACT_ID)
        response = client.post(
            "/api/v1/invoices/",
            json={
                "contact_id": str(CONTACT_ID),
                "issue_date": "2026-06-27",
                "due_date": "2026-07-27",
                "lines": [
                    {
                        "description": "Test",
                        "unit_price": 1000,
                        "vat_rate": "20%",
                    }
                ],
            },
        )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_create_invoice_validation_error(client: TestClient) -> None:
    """Should return 422 for missing lines."""
    response = client.post(
        "/api/v1/invoices/",
        json={
            "contact_id": str(CONTACT_ID),
            "issue_date": "2026-06-27",
            "due_date": "2026-07-27",
            "lines": [],
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_create_invoice_invalid_vat_rate(client: TestClient) -> None:
    """Should return 422 for invalid VAT rate."""
    response = client.post(
        "/api/v1/invoices/",
        json={
            "contact_id": str(CONTACT_ID),
            "issue_date": "2026-06-27",
            "due_date": "2026-07-27",
            "lines": [
                {
                    "description": "Test",
                    "unit_price": 1000,
                    "vat_rate": "invalid",
                }
            ],
        },
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# POST /{id}/send — send_invoice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_invoice_success(client: TestClient) -> None:
    """Should send invoice and return 200."""
    with patch(
        "src.routes.invoices.InvoiceService.send_invoice",
        new_callable=AsyncMock,
    ) as mock_send:
        mock_send.return_value = make_response(
            status="sent",
            reference="INV-2026-0001",
            sent_at=NOW,
        )
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/send")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "sent"
    assert data["reference"] == "INV-2026-0001"


@pytest.mark.asyncio
async def test_send_invoice_not_found(client: TestClient) -> None:
    """Should return 404 when invoice not found."""
    with patch(
        "src.routes.invoices.InvoiceService.send_invoice",
        new_callable=AsyncMock,
    ) as mock_send:
        mock_send.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.post(f"/api/v1/invoices/{uuid.uuid4()}/send")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_send_invoice_wrong_status(client: TestClient) -> None:
    """Should return 422 when invoice is not draft."""
    with patch(
        "src.routes.invoices.InvoiceService.send_invoice",
        new_callable=AsyncMock,
    ) as mock_send:
        mock_send.side_effect = InvoiceLifecycleError(INVOICE_ID, "sent", "send")
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/send")

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_send_invoice_incomplete_seller_says_which_fields(
    client: TestClient,
) -> None:
    """F52: a seller-identity refusal is a 422 naming the missing fields."""
    from src.services.invoice_service import SellerIdentityError

    with patch(
        "src.routes.invoices.InvoiceService.send_invoice",
        new_callable=AsyncMock,
    ) as mock_send:
        mock_send.side_effect = SellerIdentityError(
            "seller identity is incomplete: the entity is missing city, postcode",
            missing_fields=["city", "postcode"],
        )
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/send")

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "seller_identity_incomplete"
    assert detail["missing_fields"] == ["city", "postcode"]
    assert "city" in detail["message"]


# ---------------------------------------------------------------------------
# GET /{id}/preview, POST /{id}/approve, POST /{id}/reject — F55
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preview_invoice_returns_legs_and_balances(client: TestClient) -> None:
    """The preview route returns the DR/CR legs and ``balanced`` as given."""
    preview = {
        "reference": None,
        "proposed_reference": "INV-2026-0007",
        "legs": [
            {
                "account_code": "1100",
                "account_name": "Accounts Receivable",
                "debit_pence": 102000,
                "credit_pence": 0,
                "description": "INV — Accounts Receivable",
            },
            {
                "account_code": "4000",
                "account_name": "Sales Revenue",
                "debit_pence": 0,
                "credit_pence": 85000,
                "description": "INV — Revenue",
            },
            {
                "account_code": "2210",
                "account_name": "VAT Output",
                "debit_pence": 0,
                "credit_pence": 17000,
                "description": "INV — Output VAT",
            },
        ],
        "subtotal": 85000,
        "vat_total": 17000,
        "total": 102000,
        "balanced": True,
    }
    with patch(
        "src.routes.invoices.InvoiceService.preview_invoice",
        new_callable=AsyncMock,
    ) as mock_preview:
        mock_preview.return_value = preview
        response = client.get(f"/api/v1/invoices/{INVOICE_ID}/preview")

    assert response.status_code == 200
    body = response.json()
    assert body["balanced"] is True
    assert [leg["account_code"] for leg in body["legs"]] == ["1100", "4000", "2210"]
    assert body["legs"][0]["debit_pence"] == 102000
    assert body["total"] == 102000
    # F59 — a draft with no reference carries the number approval would take.
    assert body["proposed_reference"] == "INV-2026-0007"


@pytest.mark.asyncio
async def test_preview_invoice_not_found(client: TestClient) -> None:
    """Unknown invoice: 404."""
    with patch(
        "src.routes.invoices.InvoiceService.preview_invoice",
        new_callable=AsyncMock,
    ) as mock_preview:
        mock_preview.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.get(f"/api/v1/invoices/{uuid.uuid4()}/preview")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_approve_invoice_posted(client: TestClient) -> None:
    """Approve returns ``posted`` with the transaction id and reference."""
    with patch(
        "src.routes.invoices.InvoiceService.approve_invoice",
        new_callable=AsyncMock,
    ) as mock_approve:
        mock_approve.return_value = {
            "status": "posted",
            "transaction_id": TX_ID,
            "reference": "INV-2026-0001",
        }
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/approve")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "posted"
    assert body["transaction_id"] == str(TX_ID)
    assert body["reference"] == "INV-2026-0001"
    # The route passes the CALLER's id: the gate needs a person, not a bot.
    assert mock_approve.await_args.args[1] == INVOICE_ID
    assert mock_approve.await_args.args[2] is not None


@pytest.mark.asyncio
async def test_approve_invoice_pending_carries_the_approval_id(
    client: TestClient,
) -> None:
    """``pending_approval`` is a 200 with the id to decide — not an error."""
    with patch(
        "src.routes.invoices.InvoiceService.approve_invoice",
        new_callable=AsyncMock,
    ) as mock_approve:
        mock_approve.return_value = {
            "status": "pending_approval",
            "transaction_id": TX_ID,
            "reference": "INV-2026-0001",
            "approval_id": APPROVAL_ID,
        }
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/approve")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "pending_approval"
    assert body["approval_id"] == str(APPROVAL_ID)
    assert body["transaction_id"] == str(TX_ID)


@pytest.mark.asyncio
async def test_reject_invoice_deletes_and_returns_204(client: TestClient) -> None:
    """A rejected draft is gone: 204 with no body."""
    with patch(
        "src.routes.invoices.InvoiceService.reject_invoice",
        new_callable=AsyncMock,
    ) as mock_reject:
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/reject")

    assert response.status_code == 204
    assert response.content == b""
    mock_reject.assert_awaited_once()


@pytest.mark.asyncio
async def test_reject_posted_invoice_is_422_invoice_already_posted(
    client: TestClient,
) -> None:
    """A posted journal cannot be deleted — the code says so."""
    from src.services.invoice_service import InvoiceAlreadyPostedError

    with patch(
        "src.routes.invoices.InvoiceService.reject_invoice",
        new_callable=AsyncMock,
    ) as mock_reject:
        mock_reject.side_effect = InvoiceAlreadyPostedError(INVOICE_ID, TX_ID)
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/reject")

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "invoice_already_posted"
    assert "credit note" in detail["message"]


@pytest.mark.asyncio
async def test_reject_sent_invoice_is_lifecycle_422(client: TestClient) -> None:
    """A sent invoice is refused by the status check first — a lifecycle 422.

    Order pinned: a sent invoice's journal is always posted, so a check that
    looked at the journal first would report ``invoice_already_posted``. The
    status check runs first, which is the correct answer for a sent invoice.
    """
    from src.services.invoice_service import InvoiceLifecycleError

    with patch(
        "src.routes.invoices.InvoiceService.reject_invoice",
        new_callable=AsyncMock,
    ) as mock_reject:
        mock_reject.side_effect = InvoiceLifecycleError(
            INVOICE_ID, "sent", "rejected"
        )
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/reject")

    assert response.status_code == 422
    assert "sent" in response.json()["detail"]
    assert "invoice_already_posted" not in response.text


@pytest.mark.asyncio
async def test_send_unapproved_invoice_is_422_invoice_not_approved(
    client: TestClient,
) -> None:
    """F55: send refuses an unapproved invoice with an actionable code."""
    from src.services.invoice_service import InvoiceNotApprovedError

    with patch(
        "src.routes.invoices.InvoiceService.send_invoice",
        new_callable=AsyncMock,
    ) as mock_send:
        mock_send.side_effect = InvoiceNotApprovedError(INVOICE_ID)
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/send")

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "invoice_not_approved"
    assert "Approve the invoice first" in detail["message"]


@pytest.mark.asyncio
async def test_get_invoice_reports_the_transaction_link(client: TestClient) -> None:
    """The response schema carries transaction_id and transaction_status."""
    with patch(
        "src.routes.invoices.InvoiceService.get_invoice",
        new_callable=AsyncMock,
    ) as mock_get:
        mock_get.return_value = make_response(
            transaction_id=TX_ID, transaction_status="posted"
        )
        response = client.get(f"/api/v1/invoices/{INVOICE_ID}")

    assert response.status_code == 200
    body = response.json()
    assert body["transaction_id"] == str(TX_ID)
    assert body["transaction_status"] == "posted"


# ---------------------------------------------------------------------------
# GET / — list_invoices
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_invoices_success(client: TestClient) -> None:
    """Should return list of invoices."""
    with patch(
        "src.routes.invoices.InvoiceService.list_invoices",
        new_callable=AsyncMock,
    ) as mock_list:
        mock_list.return_value = ([make_response()], 1)
        response = client.get("/api/v1/invoices/")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert len(data["invoices"]) == 1
    assert data["invoices"][0]["status"] == "draft"


@pytest.mark.asyncio
async def test_list_invoices_with_filters(client: TestClient) -> None:
    """Should pass filter params to service."""
    with patch(
        "src.routes.invoices.InvoiceService.list_invoices",
        new_callable=AsyncMock,
    ) as mock_list:
        mock_list.return_value = ([], 0)
        response = client.get(
            "/api/v1/invoices/?status=draft&contact_id="
            + str(CONTACT_ID)
            + "&date_from=2026-01-01&date_to=2026-06-30&limit=10&offset=0"
        )

    assert response.status_code == 200
    mock_list.assert_called_once()
    kwargs = mock_list.call_args.kwargs
    assert kwargs["status"] == "draft"
    assert kwargs["limit"] == 10


@pytest.mark.asyncio
async def test_list_invoices_forwards_the_entity_scope(client: TestClient) -> None:
    """Issue #5 — ``?entity_id=`` reaches the service, so the list is scoped.

    The Invoices panel sends the selected company; without this the route
    answered with every company's invoices (the reported defect).
    """
    entity_id = uuid.uuid4()
    with patch(
        "src.routes.invoices.InvoiceService.list_invoices",
        new_callable=AsyncMock,
    ) as mock_list:
        mock_list.return_value = ([], 0)
        response = client.get(f"/api/v1/invoices/?entity_id={entity_id}&limit=10")

    assert response.status_code == 200
    kwargs = mock_list.call_args.kwargs
    assert kwargs["entity_id"] == entity_id


@pytest.mark.asyncio
async def test_list_invoices_empty(client: TestClient) -> None:
    """Should return empty list."""
    with patch(
        "src.routes.invoices.InvoiceService.list_invoices",
        new_callable=AsyncMock,
    ) as mock_list:
        mock_list.return_value = ([], 0)
        response = client.get("/api/v1/invoices/")

    assert response.status_code == 200
    assert response.json()["total"] == 0


# ---------------------------------------------------------------------------
# GET /{id} — get_invoice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_invoice_success(client: TestClient) -> None:
    """Should return invoice when found."""
    with patch(
        "src.routes.invoices.InvoiceService.get_invoice",
        new_callable=AsyncMock,
    ) as mock_get:
        mock_get.return_value = make_response()
        response = client.get(f"/api/v1/invoices/{INVOICE_ID}")

    assert response.status_code == 200
    assert response.json()["id"] == str(INVOICE_ID)


@pytest.mark.asyncio
async def test_get_invoice_not_found(client: TestClient) -> None:
    """Should return 404 for non-existent invoice."""
    with patch(
        "src.routes.invoices.InvoiceService.get_invoice",
        new_callable=AsyncMock,
    ) as mock_get:
        mock_get.return_value = None
        response = client.get(f"/api/v1/invoices/{uuid.uuid4()}")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_get_invoice_route_round_trips_contact_name(
    client: TestClient,
) -> None:
    """F58: the customer's name is a declared field, not a dropped kwarg.

    Pydantic v2 validates the response model and would silently drop an
    undeclared ``contact_name``; a route that serializes it as null is the
    regression this pins.
    """
    with patch(
        "src.routes.invoices.InvoiceService.get_invoice",
        new_callable=AsyncMock,
    ) as mock_get:
        mock_get.return_value = make_response(contact_name="SweetMoments.me")
        response = client.get(f"/api/v1/invoices/{INVOICE_ID}")

    assert response.status_code == 200
    assert response.json()["contact_name"] == "SweetMoments.me"


# ---------------------------------------------------------------------------
# PATCH /{id} — update_invoice (F58)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_invoice_route_carries_contact_name_and_body(
    client: TestClient,
) -> None:
    """The edit route passes the validated fields and keeps contact_name."""
    with patch(
        "src.routes.invoices.InvoiceService.update_invoice",
        new_callable=AsyncMock,
    ) as mock_update:
        mock_update.return_value = make_response(
            contact_name="SweetMoments.me", notes="corrected"
        )
        response = client.patch(
            f"/api/v1/invoices/{INVOICE_ID}",
            json={"notes": "corrected", "due_date": "2026-07-27"},
        )

    assert response.status_code == 200
    assert response.json()["contact_name"] == "SweetMoments.me"
    assert response.json()["notes"] == "corrected"
    args = mock_update.await_args
    assert args.args[1] == INVOICE_ID
    assert args.args[2].notes == "corrected"
    assert args.args[2].due_date == date(2026, 7, 27)


@pytest.mark.asyncio
async def test_update_invoice_route_passes_replace_all_lines(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.invoices.InvoiceService.update_invoice",
        new_callable=AsyncMock,
    ) as mock_update:
        mock_update.return_value = make_response()
        response = client.patch(
            f"/api/v1/invoices/{INVOICE_ID}",
            json={
                "lines": [
                    {
                        "description": "Fixed line",
                        "quantity": 2,
                        "unit_price": 50000,
                        "vat_rate": "20%",
                        "revenue_account_code": "4010",
                    }
                ]
            },
        )

    assert response.status_code == 200
    lines = mock_update.await_args.args[2].lines
    assert len(lines) == 1
    assert lines[0].description == "Fixed line"
    assert lines[0].revenue_account_code == "4010"


@pytest.mark.asyncio
async def test_update_invoice_route_refuses_an_empty_patch(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.invoices.InvoiceService.update_invoice",
        new_callable=AsyncMock,
    ) as mock_update:
        response = client.patch(f"/api/v1/invoices/{INVOICE_ID}", json={})

    assert response.status_code == 422
    mock_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_invoice_route_maps_invoice_not_editable(
    client: TestClient,
) -> None:
    """A journal-bearing draft is a typed 422 the client can branch on."""
    from src.services.invoice_service import InvoiceServiceError

    with patch(
        "src.routes.invoices.InvoiceService.update_invoice",
        new_callable=AsyncMock,
    ) as mock_update:
        mock_update.side_effect = InvoiceServiceError(
            "its journal entry already exists — reject and recreate it",
            status_code=422,
            error_type="invoice_not_editable",
        )
        response = client.patch(
            f"/api/v1/invoices/{INVOICE_ID}", json={"notes": "late"}
        )

    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "invoice_not_editable"
    assert "reject" in response.json()["detail"]["message"]


@pytest.mark.asyncio
async def test_update_invoice_route_maps_unknown_contact_to_404(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.invoices.InvoiceService.update_invoice",
        new_callable=AsyncMock,
    ) as mock_update:
        mock_update.side_effect = ContactNotFoundError(uuid.uuid4())
        response = client.patch(
            f"/api/v1/invoices/{INVOICE_ID}",
            json={"contact_id": str(uuid.uuid4())},
        )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_update_invoice_route_maps_a_lifecycle_refusal_to_422(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.invoices.InvoiceService.update_invoice",
        new_callable=AsyncMock,
    ) as mock_update:
        mock_update.side_effect = InvoiceLifecycleError(
            INVOICE_ID, "sent", "edited"
        )
        response = client.patch(
            f"/api/v1/invoices/{INVOICE_ID}", json={"notes": "too late"}
        )

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# PATCH /{id}/viewed — mark_as_viewed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mark_viewed_success(client: TestClient) -> None:
    """Should mark invoice as viewed."""
    with patch(
        "src.routes.invoices.InvoiceService.mark_as_viewed",
        new_callable=AsyncMock,
    ) as mock_viewed:
        mock_viewed.return_value = make_response(status="viewed", viewed_at=NOW)
        response = client.patch(f"/api/v1/invoices/{INVOICE_ID}/viewed")

    assert response.status_code == 200
    assert response.json()["status"] == "viewed"


@pytest.mark.asyncio
async def test_mark_viewed_not_found(client: TestClient) -> None:
    """Should return 404 for non-existent invoice."""
    with patch(
        "src.routes.invoices.InvoiceService.mark_as_viewed",
        new_callable=AsyncMock,
    ) as mock_viewed:
        mock_viewed.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.patch(f"/api/v1/invoices/{uuid.uuid4()}/viewed")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# POST /{id}/mark-paid — mark_as_paid
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mark_paid_success(client: TestClient) -> None:
    """Should mark invoice as paid."""
    with patch(
        "src.routes.invoices.InvoiceService.mark_as_paid",
        new_callable=AsyncMock,
    ) as mock_paid:
        mock_paid.return_value = make_response(status="paid", paid_at=NOW)
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/mark-paid")

    assert response.status_code == 200
    assert response.json()["status"] == "paid"


@pytest.mark.asyncio
async def test_mark_paid_not_found(client: TestClient) -> None:
    """Should return 404 for non-existent invoice."""
    with patch(
        "src.routes.invoices.InvoiceService.mark_as_paid",
        new_callable=AsyncMock,
    ) as mock_paid:
        mock_paid.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.post(f"/api/v1/invoices/{uuid.uuid4()}/mark-paid")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_mark_paid_wrong_status(client: TestClient) -> None:
    """Should return 422 for invalid transition."""
    with patch(
        "src.routes.invoices.InvoiceService.mark_as_paid",
        new_callable=AsyncMock,
    ) as mock_paid:
        mock_paid.side_effect = InvoiceLifecycleError(INVOICE_ID, "draft", "paid")
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/mark-paid")

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# POST /{id}/cancel — cancel_invoice
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_invoice_success(client: TestClient) -> None:
    """Should cancel draft invoice."""
    with patch(
        "src.routes.invoices.InvoiceService.cancel_invoice",
        new_callable=AsyncMock,
    ) as mock_cancel:
        mock_cancel.return_value = make_response(status="cancelled")
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/cancel")

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_invoice_not_found(client: TestClient) -> None:
    """Should return 404."""
    with patch(
        "src.routes.invoices.InvoiceService.cancel_invoice",
        new_callable=AsyncMock,
    ) as mock_cancel:
        mock_cancel.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.post(f"/api/v1/invoices/{uuid.uuid4()}/cancel")

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# GET /overdue — check_overdue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_overdue_success(client: TestClient) -> None:
    """Should return overdue invoices."""
    with patch(
        "src.routes.invoices.InvoiceService.check_overdue",
        new_callable=AsyncMock,
    ) as mock_overdue:
        mock_overdue.return_value = [make_response(status="overdue")]
        response = client.get("/api/v1/invoices/overdue")

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["status"] == "overdue"


@pytest.mark.asyncio
async def test_check_overdue_empty(client: TestClient) -> None:
    """Should return empty list when no overdue invoices."""
    with patch(
        "src.routes.invoices.InvoiceService.check_overdue",
        new_callable=AsyncMock,
    ) as mock_overdue:
        mock_overdue.return_value = []
        response = client.get("/api/v1/invoices/overdue")

    assert response.status_code == 200
    assert response.json() == []


# ---------------------------------------------------------------------------
# POST /{id}/credit-note — create_credit_note
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_credit_note_success(client: TestClient) -> None:
    """Should create credit note and return 201."""
    with patch(
        "src.routes.invoices.InvoiceService.create_credit_note",
        new_callable=AsyncMock,
    ) as mock_cn:
        cn = CreditNoteResponse(**SAMPLE_CREDIT_NOTE_RESPONSE)
        mock_cn.return_value = cn
        response = client.post(
            f"/api/v1/invoices/{INVOICE_ID}/credit-note",
            params={"reason": "Duplicate invoice"},
        )

    assert response.status_code == 201
    data = response.json()
    assert data["total"] == -102000
    assert data["reason"] == "Duplicate invoice"


@pytest.mark.asyncio
async def test_create_credit_note_body_names_the_returned_lines(
    client: TestClient,
) -> None:
    """Point 7: the body's lines reach the service, with ids and quantities."""
    line_id = uuid.uuid4()
    with patch(
        "src.routes.invoices.InvoiceService.create_credit_note",
        new_callable=AsyncMock,
    ) as mock_cn:
        mock_cn.return_value = CreditNoteResponse(**SAMPLE_CREDIT_NOTE_RESPONSE)
        response = client.post(
            f"/api/v1/invoices/{INVOICE_ID}/credit-note",
            json={
                "reason": "one came back",
                "lines": [{"invoice_line_id": str(line_id), "quantity": 1}],
            },
        )

    assert response.status_code == 201
    kwargs = mock_cn.await_args.kwargs
    assert kwargs["reason"] == "one came back"
    assert kwargs["lines"][0].invoice_line_id == line_id
    assert kwargs["lines"][0].quantity == 1


@pytest.mark.asyncio
async def test_create_credit_note_not_found(client: TestClient) -> None:
    """Should return 404."""
    with patch(
        "src.routes.invoices.InvoiceService.create_credit_note",
        new_callable=AsyncMock,
    ) as mock_cn:
        mock_cn.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.post(f"/api/v1/invoices/{uuid.uuid4()}/credit-note")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_create_credit_note_wrong_status(client: TestClient) -> None:
    """Should return 422 for draft invoice."""
    with patch(
        "src.routes.invoices.InvoiceService.create_credit_note",
        new_callable=AsyncMock,
    ) as mock_cn:
        mock_cn.side_effect = InvoiceLifecycleError(INVOICE_ID, "draft", "credit-credited")
        response = client.post(f"/api/v1/invoices/{INVOICE_ID}/credit-note")

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# GET /{id}/pdf — get_invoice_pdf (archived copy wins, F53)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_pdf_success(client: TestClient) -> None:
    """Should serve the PDF and report its source."""
    with patch(
        "src.routes.invoices.InvoiceService.get_invoice_pdf",
        new_callable=AsyncMock,
    ) as mock_pdf:
        mock_pdf.return_value = (b"%PDF-1.4 fake pdf content", "archived")
        with patch(
            "src.routes.invoices.InvoiceService.get_invoice",
            new_callable=AsyncMock,
        ) as mock_get:
            mock_get.return_value = make_response(reference="INV-2026-0001")

            response = client.get(f"/api/v1/invoices/{INVOICE_ID}/pdf")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert "invoice-INV-2026-0001.pdf" in response.headers["content-disposition"]
    assert response.headers["X-Invoice-PDF-Source"] == "archived"


@pytest.mark.asyncio
async def test_generate_pdf_not_found(client: TestClient) -> None:
    """Should return 404 when invoice not found."""
    with patch(
        "src.routes.invoices.InvoiceService.get_invoice_pdf",
        new_callable=AsyncMock,
    ) as mock_pdf:
        mock_pdf.side_effect = InvoiceNotFoundError(str(uuid.uuid4()))
        response = client.get(f"/api/v1/invoices/{uuid.uuid4()}/pdf")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_generate_pdf_sent_without_archive_is_409(client: TestClient) -> None:
    """F53: a sent invoice with no archived copy is refused, not re-rendered."""
    from src.services.invoice_service import InvoiceServiceError

    with patch(
        "src.routes.invoices.InvoiceService.get_invoice_pdf",
        new_callable=AsyncMock,
    ) as mock_pdf:
        mock_pdf.side_effect = InvoiceServiceError(
            "invoice has no archived PDF",
            status_code=409,
            error_type="invoice_pdf_not_archived",
        )
        response = client.get(f"/api/v1/invoices/{INVOICE_ID}/pdf")

    assert response.status_code == 409
    assert "no archived PDF" in response.json()["detail"]["message"]
    assert response.json()["detail"]["type"] == "invoice_pdf_not_archived"
