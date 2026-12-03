"""FastAPI router for the stock ledger (point 6).

Four endpoints: create an item, list items, receive stock, and read an item's
movements. Every one declares ``module="inventory"`` and an
``entity:required`` scope, like the other entity-scoped business routes; the
service reads the request-bound entity and a cross-entity id is a 404.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.permissions import PermissionRoute
from src.services.inventory_service import (
    InventoryService,
    InventoryServiceError,
)
from src.tenancy.scope import isolated
from src.validators.inventory import (
    InventoryItemCreate,
    InventoryItemListResponse,
    InventoryItemResponse,
    StockMovementListResponse,
    StockMovementResponse,
    StockReceipt,
)

router = APIRouter(
    prefix="/api/v1/inventory",
    tags=["Inventory"],
    route_class=PermissionRoute,
)


def _inventory_error(exc: InventoryServiceError) -> HTTPException:
    """A refusal that names the rule, in the invoice route's error shape."""
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "type": exc.error_type,
            "code": exc.error_type,
            "message": exc.message,
        },
    )


# ---------------------------------------------------------------------------
# POST /items — create a stocked item
# ---------------------------------------------------------------------------


@router.post(
    "/items",
    response_model=InventoryItemResponse,
    summary="Create a stocked item",
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "SKU already exists in this entity"},
        422: {"description": "Validation error"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="inventory", access="write")
async def create_item(
    data: InventoryItemCreate,
    db: AsyncSession = Depends(get_db),
) -> InventoryItemResponse:
    """Create an item at zero quantity; stock arrives through ``/receive``."""
    try:
        return await InventoryService.create_item(db, data)
    except InventoryServiceError as exc:
        raise _inventory_error(exc) from exc


# ---------------------------------------------------------------------------
# GET /items — list items
# ---------------------------------------------------------------------------


@router.get(
    "/items",
    response_model=InventoryItemListResponse,
    summary="List stocked items",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="inventory", access="read")
async def list_items(
    db: AsyncSession = Depends(get_db),
) -> InventoryItemListResponse:
    """Return the caller's items with their quantity and weighted cost."""
    return await InventoryService.list_items(db)


# ---------------------------------------------------------------------------
# POST /items/{item_id}/receive — receive stock
# ---------------------------------------------------------------------------


@router.post(
    "/items/{item_id}/receive",
    response_model=StockMovementResponse,
    summary="Receive stock at a unit cost",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Item not found in this entity"},
        422: {"description": "Validation error"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="inventory", access="write")
async def receive_stock(
    item_id: uuid.UUID,
    data: StockReceipt,
    db: AsyncSession = Depends(get_db),
) -> StockMovementResponse:
    """Receive stock; the item's unit cost becomes the weighted average and
    the receipt posts its purchase journal (Dr stock / Cr AP or bank)."""
    try:
        return await InventoryService.receive_stock(
            db,
            item_id,
            data.quantity,
            data.unit_cost_pence,
            note=data.note,
            supplier_id=data.supplier_id,
            bank_account_code=data.bank_account_code,
            vat_rate=data.vat_rate,
            received_on=data.received_on,
            idempotency_key=data.idempotency_key,
        )
    except InventoryServiceError as exc:
        raise _inventory_error(exc) from exc


# ---------------------------------------------------------------------------
# GET /items/{item_id}/movements — an item's ledger
# ---------------------------------------------------------------------------


@router.get(
    "/items/{item_id}/movements",
    response_model=StockMovementListResponse,
    summary="List an item's stock movements",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Item not found in this entity"}},
)
@isolated(auth="authenticated", scope="entity:required", module="inventory", access="read")
async def list_movements(
    item_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> StockMovementListResponse:
    """Return every receipt, sale, return and adjustment for one item."""
    try:
        movements = await InventoryService.list_movements(db, item_id)
    except InventoryServiceError as exc:
        raise _inventory_error(exc) from exc
    return StockMovementListResponse(movements=movements, total=len(movements))
