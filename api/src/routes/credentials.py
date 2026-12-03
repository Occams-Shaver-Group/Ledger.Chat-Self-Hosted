"""Admin credential API (CONTRACT-KEYS-2).

WHAT THIS ROUTER IS
-------------------
The HTTP surface over F1's encrypted store: a provider catalog, a user's own
keys, an owner/admin's company keys, and the audit trail.  Secrets go *in*
only.  Every response model is metadata; there is no schema here that can
serialize a field value, and the error mapping below names a code and at most
a field *name*.

TWO ISOLATION SHAPES, AND WHY
-----------------------------
* ``scope="self"`` on the catalog and every ``/user``/``/audit/user`` route:
  any authenticated role may keep its own key, and the service constrains
  every query to the caller's ``user_id``.  There is no admin override.
* ``scope="entity:required"`` on every ``/entity`` and ``/audit/entity``
  route, plus ``require_role("owner", "admin")``: a company key is the
  company's, and a viewer or accountant must not touch it.

The entity handler resolves the entity itself with
``resolve_entity_id(request, required=True)``.  That is deliberate: the
declaration binds an entity for T3's listener, but the handler must not
depend on ``ENTITY_SCOPE_MODE`` being armed to know which company it is
writing for.  A missing or contradictory signal is a 400 either way.
"""

from __future__ import annotations

import uuid
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, require_role
from src.middleware.permissions import PermissionRoute
from src.models.user import User
from src.services import credential_catalog as catalog
from src.services.credential_service import (
    CredentialAuditEntry,
    CredentialError,
    CredentialMetadata,
    create_credential,
    list_audit_entries,
    list_credentials,
    revoke_credential,
    rotate_credential,
)
from src.tenancy.context import resolve_entity_id
from src.tenancy.scope import isolated
from src.validators.credential import (
    AuditEntryResponse,
    AuditListResponse,
    CredentialCreateRequest,
    CredentialListResponse,
    CredentialMetadataResponse,
    CredentialRotateRequest,
    ProviderListResponse,
    ProviderResponse,
)

router = APIRouter(
    prefix="/api/v1/admin/credentials",
    tags=["Admin credentials"],
    route_class=PermissionRoute,
)

#: Human-readable text for each service code.  A field *name* may be appended;
#: a field value, ciphertext, nonce or key never is -- none of them is in scope
#: here, because the exception carries only ``code`` and ``field``.
_ERROR_MESSAGES: dict[str, str] = {
    "unknown_provider": "unknown provider",
    "duplicate_name": "an active credential with this name already exists",
    "credential_not_found": "credential not found",
    "vault_unavailable": "the credential vault is not configured",
    "required_field": "a required field is missing",
    "unknown_field": "an unknown field was supplied",
    "invalid_type": "a field value has the wrong type",
    "invalid_fields": "the fields payload is invalid",
    "too_large": "the credential payload is too large",
    "scope_not_allowed": "this provider does not allow that scope",
    "invalid_scope": "invalid credential scope",
    "invalid_name": "invalid credential name",
    "rate_limited": "too many credential writes; try again later",
}

#: The hourly budget refills in at most one hour; a refused caller is told
#: when to come back with the same fixed interval, never with a countdown
#: derived from another actor's rows.
_RETRY_AFTER_SECONDS = "3600"


def _credential_error(exc: CredentialError) -> HTTPException:
    """Map a known service refusal to its declared status and safe detail."""
    message = _ERROR_MESSAGES.get(exc.code, "the credential request was refused")
    if exc.field:
        message = f"{message} (field: {exc.field})"
    headers = (
        {"Retry-After": _RETRY_AFTER_SECONDS} if exc.status_code == 429 else None
    )
    return HTTPException(
        status_code=exc.status_code,
        detail={"type": exc.code, "message": message, "field": exc.field},
        headers=headers,
    )


def _metadata(meta: CredentialMetadata) -> CredentialMetadataResponse:
    """Build the metadata response; ``from_attributes`` touches known fields only."""
    return CredentialMetadataResponse.model_validate(meta)


def _audit_entry(entry: CredentialAuditEntry) -> AuditEntryResponse:
    return AuditEntryResponse(
        id=entry.id,
        credential_id=entry.credential_id,
        actor_user_id=entry.actor_user_id,
        action=entry.action,
        provider_id=entry.provider_id,
        scope_type=entry.scope_type,
        name=entry.name,
        detail=entry.detail,
        created_at=entry.created_at,
    )


def _entity_id(request: Request) -> uuid.UUID:
    """The entity this request acts for; ``required=True`` always yields one."""
    return cast(uuid.UUID, resolve_entity_id(request, required=True))


# ---------------------------------------------------------------------------
# Provider catalog
# ---------------------------------------------------------------------------


@router.get(
    "/providers",
    response_model=ProviderListResponse,
    summary="List credential providers",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="self", module="credentials", access="read")
async def list_providers(
    current_user: User = Depends(get_current_user),
) -> ProviderListResponse:
    """The catalog: labels, scopes, field names and env-fallback variable names.

    The catalog is code and holds no values; ``env_fallback`` is the *name* of
    an environment variable, never its contents.
    """
    return ProviderListResponse(
        providers=[ProviderResponse.model_validate(row) for row in catalog.provider_rows()]
    )


# ---------------------------------------------------------------------------
# User-scope credentials (self only)
# ---------------------------------------------------------------------------


@router.get(
    "/user",
    response_model=CredentialListResponse,
    summary="List my credentials",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="self", module="credentials", access="read")
async def list_user_credentials(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CredentialListResponse:
    """Active metadata for the caller's own credentials only."""
    try:
        credentials = await list_credentials(
            db, scope_type="user", owner_id=current_user.id
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return CredentialListResponse(
        credentials=[_metadata(item) for item in credentials],
        total=len(credentials),
    )


@router.post(
    "/user",
    response_model=CredentialMetadataResponse,
    summary="Create my credential",
    status_code=status.HTTP_201_CREATED,
)
@isolated(auth="authenticated", scope="self", module="credentials", access="write")
async def create_user_credential(
    payload: CredentialCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CredentialMetadataResponse:
    """Store a credential owned by the caller; any authenticated role may."""
    try:
        meta = await create_credential(
            db,
            provider_id=payload.provider_id,
            scope_type="user",
            owner_id=current_user.id,
            name=payload.name,
            fields=payload.fields,
            actor_id=current_user.id,
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return _metadata(meta)


@router.put(
    "/user/{credential_id}",
    response_model=CredentialMetadataResponse,
    summary="Rotate my credential",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="self", module="credentials", access="write")
async def rotate_user_credential(
    credential_id: uuid.UUID,
    payload: CredentialRotateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CredentialMetadataResponse:
    """Replace every field of one of the caller's own credentials."""
    try:
        meta = await rotate_credential(
            db,
            credential_id=credential_id,
            scope_type="user",
            owner_id=current_user.id,
            fields=payload.fields,
            actor_id=current_user.id,
            name=payload.name,
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return _metadata(meta)


@router.delete(
    "/user/{credential_id}",
    response_model=CredentialMetadataResponse,
    summary="Revoke my credential",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="self", module="credentials", access="write")
async def revoke_user_credential(
    credential_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CredentialMetadataResponse:
    """Soft-revoke; a second call returns the same metadata and no new audit row."""
    try:
        meta = await revoke_credential(
            db,
            credential_id=credential_id,
            scope_type="user",
            owner_id=current_user.id,
            actor_id=current_user.id,
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return _metadata(meta)


# ---------------------------------------------------------------------------
# Entity-scope credentials (owner/admin only)
# ---------------------------------------------------------------------------


@router.get(
    "/entity",
    response_model=CredentialListResponse,
    summary="List company credentials",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="credentials", access="read")
async def list_entity_credentials(
    request: Request,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> CredentialListResponse:
    """Active metadata for the selected entity's credentials."""
    entity_id = _entity_id(request)
    try:
        credentials = await list_credentials(
            db, scope_type="entity", owner_id=entity_id
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return CredentialListResponse(
        credentials=[_metadata(item) for item in credentials],
        total=len(credentials),
    )


@router.post(
    "/entity",
    response_model=CredentialMetadataResponse,
    summary="Create a company credential",
    status_code=status.HTTP_201_CREATED,
)
@isolated(auth="authenticated", scope="entity:required", module="credentials", access="write")
async def create_entity_credential(
    payload: CredentialCreateRequest,
    request: Request,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> CredentialMetadataResponse:
    """Store a credential owned by the selected entity."""
    entity_id = _entity_id(request)
    try:
        meta = await create_credential(
            db,
            provider_id=payload.provider_id,
            scope_type="entity",
            owner_id=entity_id,
            name=payload.name,
            fields=payload.fields,
            actor_id=current_user.id,
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return _metadata(meta)


@router.put(
    "/entity/{credential_id}",
    response_model=CredentialMetadataResponse,
    summary="Rotate a company credential",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="credentials", access="write")
async def rotate_entity_credential(
    credential_id: uuid.UUID,
    payload: CredentialRotateRequest,
    request: Request,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> CredentialMetadataResponse:
    """Replace every field of one of the selected entity's credentials."""
    entity_id = _entity_id(request)
    try:
        meta = await rotate_credential(
            db,
            credential_id=credential_id,
            scope_type="entity",
            owner_id=entity_id,
            fields=payload.fields,
            actor_id=current_user.id,
            name=payload.name,
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return _metadata(meta)


@router.delete(
    "/entity/{credential_id}",
    response_model=CredentialMetadataResponse,
    summary="Revoke a company credential",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="credentials", access="write")
async def revoke_entity_credential(
    credential_id: uuid.UUID,
    request: Request,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> CredentialMetadataResponse:
    """Soft-revoke one of the selected entity's credentials (idempotent)."""
    entity_id = _entity_id(request)
    try:
        meta = await revoke_credential(
            db,
            credential_id=credential_id,
            scope_type="entity",
            owner_id=entity_id,
            actor_id=current_user.id,
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return _metadata(meta)


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------


@router.get(
    "/audit/user",
    response_model=AuditListResponse,
    summary="List my credential audit trail",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="self", module="credentials", access="read")
async def list_user_audit(
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> AuditListResponse:
    """Newest-first lifecycle events for the caller's own credentials."""
    try:
        entries = await list_audit_entries(
            db, scope_type="user", owner_id=current_user.id, limit=limit
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return AuditListResponse(
        entries=[_audit_entry(entry) for entry in entries], total=len(entries)
    )


@router.get(
    "/audit/entity",
    response_model=AuditListResponse,
    summary="List a company's credential audit trail",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="credentials", access="read")
async def list_entity_audit(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> AuditListResponse:
    """Newest-first lifecycle events for the selected entity's credentials."""
    entity_id = _entity_id(request)
    try:
        entries = await list_audit_entries(
            db, scope_type="entity", owner_id=entity_id, limit=limit
        )
    except CredentialError as exc:
        raise _credential_error(exc) from None
    return AuditListResponse(
        entries=[_audit_entry(entry) for entry in entries], total=len(entries)
    )


__all__ = ["router"]
