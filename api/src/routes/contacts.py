"""FastAPI router for Contact Management endpoints."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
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
from src.services.entity_service import (
    AmbiguousEntityError,
    resolve_entity_scope,
)
from src.validators.contact import (
    ContactCreate,
    ContactListResponse,
    ContactMergeRequest,
    ContactMergeResponse,
    ContactResponse,
    ContactUpdate,
)

router = APIRouter(prefix="/api/v1/contacts", tags=["Contacts"])

#: The entity context a proxying front end sets for the selected company.
#: It is a transport for the same explicit id a caller may send as
#: ``?entity_id=``; the request body is never a source of scope.
ENTITY_HEADER = "x-entity-id"


def _header_entity_id(request: Request) -> Optional[uuid.UUID]:
    """The ``X-Entity-Id`` context header, or None when it is absent."""
    raw = request.headers.get(ENTITY_HEADER)
    if not raw or not raw.strip():
        return None
    try:
        return uuid.UUID(raw.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "type": "invalid_entity_id",
                "message": f"X-Entity-Id '{raw}' is not a UUID",
            },
        ) from exc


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
async def create_contact(
    data: ContactCreate,
    request: Request,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book receives the card (Kolega H2). The "
            "Contacts panel sends the selected company as this query "
            "parameter or as the X-Entity-Id header; a body that names a "
            "different company is refused."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> ContactResponse:
    """Create a new contact. Name, email, and VAT number must be unique
    within the contact's company (issue #6 — ``entity_id`` in the body).

    The resolved selected company — the query's ``entity_id`` or
    ``X-Entity-Id`` header, else the single active company — is the ONLY
    write target.  The body's ``entity_id`` is IGNORED: a body naming
    another company cannot win (Kolega H2).  More than one active company
    with no explicit id is the same fail-loud 409 the orchestrator answers,
    never a silent pick."""
    try:
        scope_id = await resolve_entity_scope(
            db, entity_id if entity_id is not None else _header_entity_id(request)
        )
    except AmbiguousEntityError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "type": exc.error_type or "ambiguous_entity",
                "message": exc.message,
            },
        )
    try:
        return await ContactService.create_contact(
            db, data, entity_id=scope_id
        )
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
