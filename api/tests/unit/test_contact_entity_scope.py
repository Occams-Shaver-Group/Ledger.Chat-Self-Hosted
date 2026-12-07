"""Regression tests for Kolega H2 — a contact is created in the SELECTED book.

At HEAD ``ContactService.create_contact`` took the write target from
``data.entity_id`` and the POST route passed no scope at all, so an
authenticated caller could stamp a card into any company whose id it knew.
The route's server-resolved selected entity is now the only write target and
the body's ``entity_id`` is ignored entirely.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.contact import Contact
from src.services.contact_service import ContactService
from src.validators.contact import ContactCreate, ContactResponse

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 6, 12, 0, 0)


def _mock_result(return_value: object = None) -> MagicMock:
    """A result whose duplicate lookup finds nothing."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = return_value
    return result


@pytest.fixture
def mock_db() -> AsyncMock:
    """An async session double that can create a contact."""
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.execute.return_value = _mock_result(None)
    db.get.return_value = MagicMock()  # the entity named by the scope exists

    async def _refresh(contact: Contact) -> None:
        if contact.id is None:
            contact.id = uuid.uuid4()
        if contact.status is None:
            contact.status = "active"
        if contact.total_invoiced is None:
            contact.total_invoiced = 0
        if contact.total_paid is None:
            contact.total_paid = 0
        if contact.total_owing is None:
            contact.total_owing = 0
        if contact.created_at is None:
            contact.created_at = NOW
        if contact.updated_at is None:
            contact.updated_at = NOW

    db.refresh = _refresh
    return db


def _body(entity_id: uuid.UUID | None = None) -> ContactCreate:
    return ContactCreate(
        name="Acme Corp",
        type="customer",
        entity_id=entity_id,
    )


# ---------------------------------------------------------------------------
# Service: the selected entity is authoritative
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_selected_entity_wins_and_the_body_book_is_ignored(
    mock_db: AsyncMock,
) -> None:
    """A body naming another company must not override the route scope.

    At HEAD the body won (scope = data.entity_id), so any company's id was a
    valid write target.  The selected company wins; the body is not an
    assertion and does not cause a refusal — it simply does not decide.
    """
    response = await ContactService.create_contact(
        mock_db, _body(ENTITY_A), entity_id=ENTITY_B
    )

    assert response.name == "Acme Corp"
    created = mock_db.add.call_args.args[0]
    assert created.entity_id == ENTITY_B


@pytest.mark.asyncio
async def test_selected_entity_is_stamped_when_body_is_silent(
    mock_db: AsyncMock,
) -> None:
    """The route scope, not the legacy NULL fallback, stamps the card."""
    response = await ContactService.create_contact(
        mock_db, _body(), entity_id=ENTITY_B
    )

    assert response.name == "Acme Corp"
    created = mock_db.add.call_args.args[0]
    assert created.entity_id == ENTITY_B


@pytest.mark.asyncio
async def test_body_scope_is_ignored_without_a_selected_entity(
    mock_db: AsyncMock,
) -> None:
    """No server scope means the legacy NULL book — never the body's company.

    This is the reproduced product path: the caller names a company in the
    JSON body and no selected company reaches the service.
    """
    response = await ContactService.create_contact(
        mock_db, _body(ENTITY_A), entity_id=None
    )

    assert response.name == "Acme Corp"
    created = mock_db.add.call_args.args[0]
    assert created.entity_id is None


@pytest.mark.asyncio
async def test_find_or_create_stamps_the_entity_it_searched(
    mock_db: AsyncMock,
) -> None:
    """The capture path passes its scope through, never through the body."""
    response, created = await ContactService.find_or_create(
        mock_db, name="Acme Corp", entity_id=ENTITY_B
    )

    assert created is True
    assert response.name == "Acme Corp"
    stored = mock_db.add.call_args.args[0]
    assert stored.entity_id == ENTITY_B


# ---------------------------------------------------------------------------
# Route: the selected entity reaches the service
# ---------------------------------------------------------------------------


def _response() -> ContactResponse:
    return ContactResponse(
        id=uuid.uuid4(),
        type="customer",
        name="Acme Corp",
        company=None,
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="GB",
        vat_number=None,
        payment_terms="Net 30",
        default_gl_account_id=None,
        currency="GBP",
        entity_id=ENTITY_B,
        status="active",
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )


def test_create_route_passes_the_selected_entity() -> None:
    """POST /contacts?entity_id=... must hand the scope to the service.

    At HEAD the route accepted no scope and called ``create_contact(db, data)``
    — the body alone decided the book.
    """
    client = TestClient(app)
    with patch(
        "src.routes._entity_scope.require_active_entity",
        new_callable=AsyncMock,
    ), patch(
        "src.routes.contacts.ContactService.create_contact",
        new_callable=AsyncMock,
    ) as mock_create:
        mock_create.return_value = _response()

        response = client.post(
            f"/api/v1/contacts/?entity_id={ENTITY_B}",
            json={"name": "Acme Corp", "type": "customer"},
        )

    assert response.status_code == 201
    call = mock_create.await_args
    assert call.kwargs["entity_id"] == ENTITY_B


def test_create_route_resolves_the_active_entity_over_the_body() -> None:
    """With no ?entity_id=, the server's active company beats the body.

    At HEAD the route passed no scope, so a caller that omitted the query
    chose the write target by naming any company in the JSON body.
    """
    client = TestClient(app)
    with patch(
        "src.routes._entity_scope.resolve_required_entity_scope",
        new_callable=AsyncMock,
        return_value=ENTITY_B,
    ) as mock_scope, patch(
        "src.routes.contacts.ContactService.create_contact",
        new_callable=AsyncMock,
    ) as mock_create:
        mock_create.return_value = _response()

        response = client.post(
            "/api/v1/contacts/",
            json={
                "name": "Acme Corp",
                "type": "customer",
                "entity_id": str(ENTITY_A),
            },
        )

    assert response.status_code == 201
    mock_scope.assert_awaited_once()
    # The body's ENTITY_A never reaches the service as the write target.
    assert mock_create.await_args.kwargs["entity_id"] == ENTITY_B


def test_create_route_honours_the_entity_context_header() -> None:
    """X-Entity-Id is the same explicit selected company as the query."""
    client = TestClient(app)
    with patch(
        "src.routes._entity_scope.require_active_entity",
        new_callable=AsyncMock,
    ), patch(
        "src.routes.contacts.ContactService.create_contact",
        new_callable=AsyncMock,
    ) as mock_create:
        mock_create.return_value = _response()
        response = client.post(
            "/api/v1/contacts/",
            headers={"X-Entity-Id": str(ENTITY_B)},
            json={
                "name": "Acme Corp",
                "type": "customer",
                "entity_id": str(ENTITY_A),
            },
        )

    assert response.status_code == 201
    assert mock_create.await_args.kwargs["entity_id"] == ENTITY_B


def test_create_route_refuses_a_malformed_entity_context_header() -> None:
    client = TestClient(app)
    with patch(
        "src.routes.contacts.ContactService.create_contact",
        new_callable=AsyncMock,
    ) as mock_create:
        response = client.post(
            "/api/v1/contacts/",
            headers={"X-Entity-Id": "not-a-uuid"},
            json={"name": "Acme Corp", "type": "customer"},
        )

    assert response.status_code == 422
    mock_create.assert_not_awaited()


def test_create_route_refuses_an_ambiguous_book() -> None:
    """Several active companies and no explicit id: 409, no card created."""
    from src.services.entity_service import AmbiguousEntityError

    client = TestClient(app)
    with patch(
        "src.routes._entity_scope.resolve_required_entity_scope",
        new_callable=AsyncMock,
        side_effect=AmbiguousEntityError([ENTITY_A, ENTITY_B]),
    ), patch(
        "src.routes.contacts.ContactService.create_contact",
        new_callable=AsyncMock,
    ) as mock_create:
        response = client.post(
            "/api/v1/contacts/",
            json={"name": "Acme Corp", "type": "customer"},
        )

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "ambiguous_entity"
    mock_create.assert_not_awaited()
