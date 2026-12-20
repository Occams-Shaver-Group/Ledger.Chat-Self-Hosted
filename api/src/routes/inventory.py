"""Inventory ledger routes — items, receipts and issues (Contract F2 / D8).

Every route is entity-scoped: the request's resolved company is required
(``409 entity_required`` when the deployment has no company book at all).
Writes (creating an item, recording a receipt or issue) are owner/admin
operations; reads are open to any authenticated user through the router's
``_AUTH`` dependency.  A movement route answers ``201`` when it posts and
``200`` when the ``idempotency_key`` returns the movement already recorded.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.user import User
from src.routes._entity_scope import entity_scope
from src.services.inventory_service import InventoryError, InventoryService
from src.validators.inventory import (
    InventoryItemCreate,
    InventoryItemResponse,
    InventoryMovementCreate,
    InventoryMovementResponse,
    InventoryMovementResult,
)

router = APIRouter(prefix="/api/v1/inventory", tags=["Inventory"])


def _http_error(exc: InventoryError) -> HTTPException:
    """Map a typed inventory refusal to the structured HTTP contract."""
    return HTTPException(
        status_code=getattr(exc, "status_code", 422),
        detail={
            "error": getattr(exc, "message", str(exc)),
            "error_type": getattr(exc, "error_type", None),
            "details": getattr(exc, "details", None),
        },
    )


def _require_scope(scope: Optional[uuid.UUID]) -> uuid.UUID:
    """Inventory is per-company: a legacy unscoped book has no item ledger."""
    if scope is None:
        raise _http_error(
            InventoryError(
                "entity_required",
                "inventory is per-company: select an active entity before "
                "using the inventory ledger",
                status_code=409,
            )
        )
    return scope


@router.post(
    "/items",
    response_model=InventoryItemResponse,
    summary="Create an inventory item",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "Item created"},
        401: {"description": "Unauthenticated"},
        403: {"description": "Item creation is owner/admin only"},
        404: {"description": "Unknown or inactive entity"},
        409: {"description": "SKU already exists (case-insensitive) or entity required"},
        422: {"description": "Invalid SKU, name or posting account"},
    },
)
async def create_item(
    data: InventoryItemCreate,
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> InventoryItemResponse:
    """Create one inventory item for the request's entity."""
    entity_id = _require_scope(scope)
    try:
        item = await InventoryService.create_item(
            db,
            data,
            entity_id=entity_id,
            actor_id=current_user.id,
        )
    except InventoryError as exc:
        raise _http_error(exc)
    return InventoryItemResponse.from_item(item)


@router.get(
    "/items",
    response_model=list[InventoryItemResponse],
    summary="List the entity's inventory items",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Items ordered by SKU"},
        401: {"description": "Unauthenticated"},
        409: {"description": "Entity scope required or ambiguous"},
    },
)
async def list_items(
    include_inactive: bool = Query(
        False, description="Include soft-deleted items"
    ),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> list[InventoryItemResponse]:
    """List inventory items for the request's entity."""
    entity_id = _require_scope(scope)
    try:
        items = await InventoryService.list_items(
            db, entity_id=entity_id, include_inactive=include_inactive
        )
    except InventoryError as exc:
        raise _http_error(exc)
    return [InventoryItemResponse.from_item(item) for item in items]


@router.get(
    "/items/{item_id}",
    response_model=InventoryItemResponse,
    summary="Get one inventory item",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "The inventory item"},
        401: {"description": "Unauthenticated"},
        404: {"description": "Unknown item or out-of-scope entity"},
        409: {"description": "Entity scope required or ambiguous"},
    },
)
async def get_item(
    item_id: uuid.UUID,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> InventoryItemResponse:
    """Load one entity-scoped inventory item."""
    entity_id = _require_scope(scope)
    try:
        item = await InventoryService.get_item(
            db, item_id, entity_id=entity_id
        )
    except InventoryError as exc:
        raise _http_error(exc)
    return InventoryItemResponse.from_item(item)


@router.post(
    "/items/{item_id}/movements",
    response_model=InventoryMovementResult,
    summary="Record a stock receipt or issue (posts COGS)",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Idempotent replay: the recorded movement returned"},
        201: {"description": "Movement recorded and its journal posted"},
        401: {"description": "Unauthenticated"},
        403: {"description": "Recording a movement is owner/admin only"},
        404: {"description": "Unknown item or entity"},
        409: {
            "description": (
                "Insufficient stock, period closed, inactive item, "
                "idempotency conflict or entity required"
            )
        },
        422: {"description": "Invalid quantity, amount or posting account"},
    },
)
async def record_movement(
    item_id: uuid.UUID,
    data: InventoryMovementCreate,
    response: Response,
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> InventoryMovementResult:
    """Record a receipt or issue atomically with its balanced journal.

    ``201`` when a new movement posts; ``200`` when the same
    ``idempotency_key`` and payload return the recorded movement.
    """
    entity_id = _require_scope(scope)
    try:
        movement, reused = await InventoryService.record_movement(
            db,
            item_id,
            data,
            entity_id=entity_id,
            actor_id=current_user.id,
        )
    except InventoryError as exc:
        raise _http_error(exc)
    response.status_code = (
        status.HTTP_200_OK if reused else status.HTTP_201_CREATED
    )
    return InventoryMovementResult(
        movement=InventoryMovementResponse.from_movement(movement),
        reused=reused,
    )


@router.get(
    "/items/{item_id}/movements",
    response_model=list[InventoryMovementResponse],
    summary="List an item's inventory movements (newest first)",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Movements newest first"},
        401: {"description": "Unauthenticated"},
        404: {"description": "Unknown item or out-of-scope entity"},
        409: {"description": "Entity scope required or ambiguous"},
    },
)
async def list_movements(
    item_id: uuid.UUID,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> list[InventoryMovementResponse]:
    """List the entity-scoped movements of one inventory item."""
    entity_id = _require_scope(scope)
    try:
        movements = await InventoryService.list_movements(
            db, item_id, entity_id=entity_id
        )
    except InventoryError as exc:
        raise _http_error(exc)
    return [
        InventoryMovementResponse.from_movement(movement)
        for movement in movements
    ]


__all__ = ["router"]
