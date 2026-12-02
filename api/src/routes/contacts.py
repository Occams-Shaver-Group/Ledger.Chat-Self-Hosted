"""FastAPI router for Contact Management endpoints."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.user import User
from src.services.contact_service import (
    ContactMergeError,
    ContactNotFoundError,
    ContactService,
    ContactServiceError,
)
from src.validators.contact import (
    ContactCreate,
    ContactListResponse,
    ContactMergeRequest,
    ContactMergeResponse,
    ContactResponse,
    ContactUpdate,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/contacts", tags=["Contacts"], route_class=PermissionRoute)


# ---------------------------------------------------------------------------
# POST / — Create contact
# ---------------------------------------------------------------------------

@router.post(
    "/",
    response_model=ContactResponse,
    summary="Create a new contact",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Duplicate contact detected"}},
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="write")
async def create_contact(
    data: ContactCreate,
    db: AsyncSession = Depends(get_db),
) -> ContactResponse:
    """Create a new contact. Name, email, and VAT number must be unique
    within the contact's company (issue #6 — ``entity_id`` in the body)."""
    try:
        return await ContactService.create_contact(db, data)
    except ContactServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET / — List contacts
# ---------------------------------------------------------------------------

@router.get(
    "/",
    response_model=ContactListResponse,
    summary="List contacts with optional filters",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="read")
async def list_contacts(
    type: Optional[str] = Query(
        None,
        description="Filter by contact type: customer, supplier, or both",
    ),
    status_filter: str = Query(
        "active",
        alias="status",
        description="Filter by status: active (default) or archived",
    ),
    search: Optional[str] = Query(
        None,
        description="Search contacts by name, company, or email",
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose contact book is read (issue #6). The Contacts "
            "panel always sends the selected company, so a newly formed "
            "company starts empty."
        ),
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> ContactListResponse:
    """List contacts with optional type, status, search and company filters."""
    items, total = await ContactService.list_contacts(
        db,
        type=type,
        status=status_filter,
        search=search,
        limit=limit,
        offset=offset,
        entity_id=entity_id,
    )
    return ContactListResponse(contacts=items, total=total)


# ---------------------------------------------------------------------------
# GET /{contact_id} — Get contact by ID
# ---------------------------------------------------------------------------

@router.get(
    "/{contact_id}",
    response_model=ContactResponse,
    summary="Get contact by ID",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Contact not found"}},
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="read")
async def get_contact(
    contact_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Only return the card when it belongs to this company"
    ),
    db: AsyncSession = Depends(get_db),
) -> ContactResponse:
    """Return a single contact by its UUID (scoped to ``entity_id`` when given)."""
    contact = await ContactService.get_contact(
        db, contact_id, entity_id=entity_id
    )
    if contact is None:
        raise HTTPException(
            status_code=404,
            detail=f"Contact '{contact_id}' not found",
        )
    return contact


# ---------------------------------------------------------------------------
# PATCH /{contact_id} — Update contact
# ---------------------------------------------------------------------------

@router.patch(
    "/{contact_id}",
    response_model=ContactResponse,
    summary="Partially update a contact",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Contact not found"},
        409: {"description": "Duplicate contact detected"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="write")
async def update_contact(
    contact_id: uuid.UUID,
    data: ContactUpdate,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Only update the card when it belongs to this company"
    ),
    db: AsyncSession = Depends(get_db),
) -> ContactResponse:
    """Update one or more fields on an existing contact."""
    try:
        return await ContactService.update_contact(
            db, contact_id, data, entity_id=entity_id
        )
    except ContactServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{contact_id}/archive — Archive contact
# ---------------------------------------------------------------------------

@router.post(
    "/{contact_id}/archive",
    response_model=ContactResponse,
    summary="Archive a contact",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Contact not found"}},
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="write")
async def archive_contact(
    contact_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Only archive the card when it belongs to this company"
    ),
    db: AsyncSession = Depends(get_db),
) -> ContactResponse:
    """Archive a contact by setting status='archived'."""
    try:
        return await ContactService.archive_contact(
            db, contact_id, entity_id=entity_id
        )
    except ContactNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{contact_id}/merge — Merge a duplicate contact (F51)
# ---------------------------------------------------------------------------

@router.post(
    "/{contact_id}/merge",
    response_model=ContactMergeResponse,
    summary="Merge a duplicate contact into this one (owner/admin)",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Requires an owner or admin"},
        404: {"description": "Contact not found"},
        422: {"description": "Self-merge, cross-type merge or archived contact"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="write")
async def merge_contacts(
    contact_id: uuid.UUID,
    data: ContactMergeRequest,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Only merge cards inside this company's book"
    ),
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> ContactMergeResponse:
    """Fold ``source_id`` into ``contact_id``: move its history, sum its
    balances, and archive the source. Nothing is deleted, and both cards
    must belong to the same company."""
    try:
        result = await ContactService.merge(
            db, contact_id, data.source_id, current_user.id, entity_id=entity_id
        )
    except ContactNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ContactMergeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return ContactMergeResponse(**result)


# ---------------------------------------------------------------------------
# POST /find-or-create — Find or create contact
# ---------------------------------------------------------------------------

@router.post(
    "/find-or-create",
    response_model=ContactResponse,
    summary="Find or create a contact",
    responses={200: {"description": "Contact found"}, 201: {"description": "Contact created"}},
)
@isolated(auth="authenticated", scope="entity:required", module="contacts", access="write")
async def find_or_create_contact(
    response: Response,
    name: str = Query(..., description="Contact name to find or create"),
    email: Optional[str] = Query(None, description="Email for lookup"),
    vat_number: Optional[str] = Query(None, description="VAT number for lookup"),
    entity_id: Optional[uuid.UUID] = Query(
        None, description="The company whose contact book is searched"
    ),
    db: AsyncSession = Depends(get_db),
) -> ContactResponse:
    """Find a contact by email, VAT number, or name; auto-create if not found.

    The search and the new card stay inside ``entity_id``'s company (issue
    #6), so a capture cannot attach to another company's card.
    """
    contact, created = await ContactService.find_or_create(
        db,
        name=name,
        email=email,
        vat_number=vat_number,
        entity_id=entity_id,
    )
    if created:
        response.status_code = status.HTTP_201_CREATED
    return contact
