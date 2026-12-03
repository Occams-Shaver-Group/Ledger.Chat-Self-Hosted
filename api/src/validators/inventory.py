"""Pydantic schemas for the stock ledger (point 6).

Money is integer pence, like every other amount in the API. The response
models mirror the stored row: ``quantity_on_hand`` is whole units and
``unit_cost_pence`` is the weighted average the next sale will consume.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class InventoryItemCreate(BaseModel):
    """Schema for creating a stocked item.

    The two account codes are optional because most charts use the same pair
    (1200 Stock, 5000 Cost of Sales); an item on a chart where 1200 means
    something else must name its own.
    """

    sku: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Stock-keeping unit, unique within the entity",
        examples=["WIDGET-01"],
    )
    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable product name",
        examples=["Blue widget"],
    )
    inventory_account_code: str = Field(
        default="1200",
        min_length=1,
        max_length=10,
        description=(
            "COA code of the stock asset account (must be "
            "Asset/CurrentAsset); default 1200"
        ),
    )
    cogs_account_code: str = Field(
        default="5000",
        min_length=1,
        max_length=10,
        description=(
            "COA code of the cost-of-sales account (must be "
            "Expense/DirectCost); default 5000"
        ),
    )


class InventoryItemResponse(BaseModel):
    """A stored item, with its current quantity and weighted-average cost."""

    id: uuid.UUID
    entity_id: Optional[uuid.UUID] = None
    sku: str
    name: str
    quantity_on_hand: int
    unit_cost_pence: int
    inventory_account_code: str
    cogs_account_code: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class InventoryItemListResponse(BaseModel):
    """Wrapper for listing items."""

    items: list[InventoryItemResponse]
    total: int


class StockReceipt(BaseModel):
    """One receipt of stock at a stated unit cost."""

    quantity: int = Field(
        ...,
        gt=0,
        description="Whole units received (must be positive)",
    )
    unit_cost_pence: int = Field(
        ...,
        ge=0,
        description="Unit cost paid, in pence (>= 0)",
    )
    note: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Optional note (supplier, delivery reference)",
    )


class StockMovementResponse(BaseModel):
    """One movement in the stock ledger."""

    id: uuid.UUID
    entity_id: Optional[uuid.UUID] = None
    item_id: uuid.UUID
    quantity_delta: int
    cost_pence: int
    movement_type: str
    invoice_line_id: Optional[uuid.UUID] = None
    note: Optional[str] = None
    created_at: datetime
    created_by: Optional[uuid.UUID] = None

    model_config = {"from_attributes": True}


class StockMovementListResponse(BaseModel):
    """Wrapper for listing an item's movements."""

    movements: list[StockMovementResponse]
    total: int
