"""Round-5 scan — orchestrator auth/entity scope, entity email, VAT scope.

* 3f0926b4 — ``/message``, ``/document`` and ``/pending`` are mounted behind
  ``get_current_user`` and each handler now declares that dependency itself,
  so a bare router mount still answers 401.  The entity scope is resolved
  (explicit > single active > NULL legacy) and an explicit id must name an
  ACTIVE company (404 otherwise); an ``X-Entity-Id`` context header that
  disagrees with the resolved scope is a 409.  Role gating stays with
  ``ModulePermissionMiddleware`` (POST is a transactions write), which the
  existing module-permission tests already pin.

* 888b2be9 — the entity (seller) email is printed on invoices and used in
  outbound invoice mail headers, so CREATE and PATCH parse it as an address
  and refuse CR/LF, other control characters and over-long values.

* d90b2f81 — VAT period creation validates an explicit ``entity_id`` through
  ``resolve_vat_scope`` → ``require_active_entity`` (unknown/inactive → 404),
  the same rule the other VAT endpoints use.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.index import app
from src.models.entity import Entity
from src.routes.orchestrator import router as orchestrator_router
from src.services.entity_service import EntityNotFoundError
from src.services.vat_service import VatServiceError, resolve_vat_scope
from src.validators.entity import EntityCreate, EntityUpdate

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()


def _client() -> TestClient:
    return TestClient(app)


# ---------------------------------------------------------------------------
# Handler-level authentication (the router mount is not the only guard)
# ---------------------------------------------------------------------------


def _bare_client() -> TestClient:
    """The orchestrator router mounted WITHOUT the app's ``_AUTH`` list."""
    bare = FastAPI()
    bare.include_router(orchestrator_router)
    return TestClient(bare)


def test_message_requires_a_user_even_without_the_router_mount() -> None:
    response = _bare_client().post(
        "/api/v1/orchestrator/message", json={"message": "pay the supplier"}
    )

    assert response.status_code == 401


def test_document_requires_a_user_even_without_the_router_mount() -> None:
    response = _bare_client().post(
        "/api/v1/orchestrator/document",
        files={"file": ("bill.pdf", b"%PDF-1.4", "application/pdf")},
    )

    assert response.status_code == 401


def test_pending_requires_a_user_even_without_the_router_mount() -> None:
    assert _bare_client().get("/api/v1/orchestrator/pending").status_code == 401


# ---------------------------------------------------------------------------
# Entity scope: an explicit id must be an ACTIVE company
# ---------------------------------------------------------------------------


def test_message_refuses_an_inactive_explicit_entity() -> None:
    with (
        patch(
            "src.routes.orchestrator.require_active_entity",
            new_callable=AsyncMock,
            side_effect=EntityNotFoundError(ENTITY_A),
        ),
        patch(
            "src.routes.orchestrator.orchestrate_message", new_callable=AsyncMock
        ) as orchestrate,
    ):
        response = _client().post(
            "/api/v1/orchestrator/message",
            json={"message": "pay the supplier", "entity_id": str(ENTITY_A)},
        )

    assert response.status_code == 404
    assert response.json()["type"] == "entity_not_found"
    orchestrate.assert_not_awaited()


def test_pending_refuses_an_unknown_explicit_entity() -> None:
    with (
        patch(
            "src.routes.orchestrator.require_active_entity",
            new_callable=AsyncMock,
            side_effect=EntityNotFoundError(ENTITY_A),
        ),
        patch(
            "src.routes.orchestrator.TransactionService.list_transactions",
            new_callable=AsyncMock,
        ) as listing,
    ):
        response = _client().get(
            f"/api/v1/orchestrator/pending?entity_id={ENTITY_A}"
        )

    assert response.status_code == 404
    assert response.json()["type"] == "entity_not_found"
    listing.assert_not_awaited()


# ---------------------------------------------------------------------------
# Entity scope: the X-Entity-Id context header must agree with the scope
# ---------------------------------------------------------------------------


def test_pending_refuses_a_conflicting_entity_header() -> None:
    with (
        patch(
            "src.routes.orchestrator.resolve_entity_scope",
            new_callable=AsyncMock,
            return_value=ENTITY_A,
        ),
        patch(
            "src.routes.orchestrator.TransactionService.list_transactions",
            new_callable=AsyncMock,
        ) as listing,
    ):
        response = _client().get(
            "/api/v1/orchestrator/pending",
            headers={"X-Entity-Id": str(ENTITY_B)},
        )

    assert response.status_code == 409
    assert response.json()["type"] == "entity_mismatch"
    listing.assert_not_awaited()


def test_pending_accepts_a_matching_entity_header() -> None:
    with (
        patch(
            "src.routes.orchestrator.resolve_entity_scope",
            new_callable=AsyncMock,
            return_value=ENTITY_A,
        ),
        patch(
            "src.routes.orchestrator.TransactionService.list_transactions",
            new_callable=AsyncMock,
        ) as listing,
    ):
        listing.return_value = ([], 0)
        response = _client().get(
            "/api/v1/orchestrator/pending",
            headers={"X-Entity-Id": str(ENTITY_A)},
        )

    assert response.status_code == 200
    assert listing.await_args.kwargs["entity_id"] == ENTITY_A


def test_pending_refuses_a_malformed_entity_header() -> None:
    with patch(
        "src.routes.orchestrator.resolve_entity_scope",
        new_callable=AsyncMock,
        return_value=ENTITY_A,
    ):
        response = _client().get(
            "/api/v1/orchestrator/pending",
            headers={"X-Entity-Id": "not-a-uuid"},
        )

    assert response.status_code == 422


def test_message_refuses_a_conflicting_entity_header() -> None:
    with (
        patch(
            "src.routes.orchestrator.require_active_entity",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "src.routes.orchestrator.resolve_entity_scope",
            new_callable=AsyncMock,
            return_value=ENTITY_A,
        ),
        patch(
            "src.routes.orchestrator.screen_message",
            new_callable=AsyncMock,
        ) as screen,
        patch(
            "src.routes.orchestrator.orchestrate_message", new_callable=AsyncMock
        ) as orchestrate,
    ):
        response = _client().post(
            "/api/v1/orchestrator/message",
            json={"message": "pay the supplier", "entity_id": str(ENTITY_A)},
            headers={"X-Entity-Id": str(ENTITY_B)},
        )

    assert response.status_code == 409
    assert response.json()["type"] == "entity_mismatch"
    screen.assert_not_awaited()
    orchestrate.assert_not_awaited()


def test_document_refuses_a_conflicting_entity_header() -> None:
    with (
        patch(
            "src.routes.orchestrator.require_active_entity",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "src.routes.orchestrator.resolve_entity_scope",
            new_callable=AsyncMock,
            return_value=ENTITY_A,
        ),
        patch("src.routes.orchestrator.extract_document_text") as extract,
    ):
        response = _client().post(
            "/api/v1/orchestrator/document",
            files={"file": ("bill.pdf", b"%PDF-1.4", "application/pdf")},
            data={"entity_id": str(ENTITY_A)},
            headers={"X-Entity-Id": str(ENTITY_B)},
        )

    assert response.status_code == 409
    assert response.json()["type"] == "entity_mismatch"
    extract.assert_not_called()


# ---------------------------------------------------------------------------
# The entity (seller) email reaches invoice mail headers — validate it
# ---------------------------------------------------------------------------


def test_entity_create_refuses_crlf_in_the_email() -> None:
    with pytest.raises(ValidationError):
        EntityCreate(
            name="Acme Ltd",
            email="billing@acme.co.uk\r\nBcc: attacker@evil.co.uk",
        )


def test_entity_update_refuses_crlf_in_the_email() -> None:
    with pytest.raises(ValidationError):
        EntityUpdate(email="billing@acme.co.uk\nBcc: attacker@evil.co.uk")


def test_entity_update_refuses_a_malformed_email() -> None:
    with pytest.raises(ValidationError):
        EntityUpdate(email="not-an-email")


def test_entity_update_refuses_an_over_long_email() -> None:
    with pytest.raises(ValidationError):
        EntityUpdate(email="a" * 250 + "@acme.co.uk")


def test_entity_email_accepts_a_normal_address_and_blank_clears_it() -> None:
    assert EntityUpdate(email="billing@acme.co.uk").email == "billing@acme.co.uk"
    assert EntityUpdate(email="   ").email is None


# ---------------------------------------------------------------------------
# VAT period creation validates an explicit entity_id (service-level rule)
# ---------------------------------------------------------------------------


class _EntityLookup:
    """Session double answering ``EntityService.get_entity``'s lookup."""

    def __init__(self, entity: Entity | None) -> None:
        self._entity = entity

    async def execute(self, statement) -> MagicMock:
        result = MagicMock()
        result.scalar_one_or_none.return_value = self._entity
        return result


@pytest.mark.asyncio
async def test_vat_scope_refuses_an_unknown_explicit_entity() -> None:
    with pytest.raises(VatServiceError) as exc_info:
        await resolve_vat_scope(_EntityLookup(None), uuid.uuid4())

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_vat_scope_refuses_an_inactive_explicit_entity() -> None:
    entity_id = uuid.uuid4()
    inactive = Entity(id=entity_id, is_active=False)

    with pytest.raises(VatServiceError) as exc_info:
        await resolve_vat_scope(_EntityLookup(inactive), entity_id)

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_vat_scope_accepts_an_active_explicit_entity() -> None:
    entity_id = uuid.uuid4()
    active = Entity(id=entity_id, is_active=True)

    assert (
        await resolve_vat_scope(_EntityLookup(active), entity_id) == entity_id
    )


def test_vat_create_period_route_maps_a_refused_scope_to_404() -> None:
    with patch(
        "src.routes.vat.VatService.create_period",
        new_callable=AsyncMock,
        side_effect=VatServiceError("Entity not found", status_code=404),
    ):
        response = _client().post(
            f"/api/v1/vat/periods?entity_id={uuid.uuid4()}",
            json={
                "start_date": "2026-04-01",
                "end_date": "2026-06-30",
                "scheme": "standard",
            },
        )

    assert response.status_code == 404
