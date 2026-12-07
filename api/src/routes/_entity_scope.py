"""Shared entity-scope dependency for resource routers.

Contract F19/F20: an explicit ``entity_id`` selects one company; an omitted
one resolves the single active company; several active companies is a 409;
a company store that exists but has no active company is also a 409.  A
deployment with no company rows at all (the legacy single ledger) keeps the
``None`` scope.

The dependency is deliberately fail-closed for an explicit id: an unknown or
inactive company is a 404, never a silent fallback to the global book.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.entity_service import (
    AmbiguousEntityError,
    EntityNotFoundError,
    NoActiveEntityError,
    require_active_entity,
    resolve_required_entity_scope,
)

#: The entity context a proxying front end sets for the selected company.
ENTITY_HEADER = "x-entity-id"


def header_entity_id(request: Request) -> Optional[uuid.UUID]:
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


async def resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
    request: Optional[Request] = None,
) -> Optional[uuid.UUID]:
    """Resolve a request's book, failing closed on an explicit bad id."""
    explicit = entity_id
    if explicit is None and request is not None:
        explicit = header_entity_id(request)
    try:
        if explicit is not None:
            await require_active_entity(db, explicit)
        return await resolve_required_entity_scope(db, explicit)
    except (AmbiguousEntityError, NoActiveEntityError) as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": exc.error_type or "entity_scope_error",
                "message": exc.message,
            },
        ) from exc
    except EntityNotFoundError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": exc.error_type or "entity_not_found",
                "message": exc.message,
            },
        ) from exc


async def entity_scope(
    request: Request,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book the request acts on. The app sends the "
            "selected company as this query parameter or as the X-Entity-Id "
            "header; omitted resolves the single active company, and is a "
            "409 when several are active."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> Optional[uuid.UUID]:
    """FastAPI dependency: the request's resolved company scope."""
    return await resolve_scope(db, entity_id, request)
