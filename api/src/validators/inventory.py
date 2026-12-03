"""Pydantic schemas for the stock ledger (point 6).

Money is integer pence, like every other amount in the API. The response
models mirror the stored row: ``quantity_on_hand`` is whole units and
``unit_cost_pence`` is the weighted average the next sale will consume.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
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
    """One receipt of stock at a stated NET unit cost — the purchase document.

    A receipt moves the units and posts the purchase journal in one
    transaction, so it must name where the money went: a supplier (credit
    purchase — Cr Accounts Payable) or a bank account (cash purchase — Cr
    Bank). ``unit_cost_pence`` is the NET cost; ``vat_rate`` is the
    recoverable input-tax label, and the gross is net + the same
    ``vat_from_net`` the other constructors use.
    """

    quantity: int = Field(
        ...,
        gt=0,
        description="Whole units received (must be positive)",
    )
    unit_cost_pence: int = Field(
        ...,
        ge=0,
        description="NET unit cost paid, in pence (>= 0)",
    )
    supplier_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Credit purchase: the supplier contact in the receipt's entity. "
            "The gross is credited to Accounts Payable 2000 and the journal "
            "carries this contact. Exactly one of supplier_id / "
            "bank_account_code is required"
        ),
    )
    bank_account_code: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=10,
        description=(
            "Cash purchase: the COA code of the bank account the gross was "
            "paid from (must be Asset/Bank). Exactly one of supplier_id / "
            "bank_account_code is required"
        ),
    )
    vat_rate: Optional[str] = Field(
        default=None,
        max_length=20,
        description=(
            "Recoverable input-tax rate label ('20%', '5%', '0%', 'exempt'); "
            "unit_cost_pence is NET. A 'vat' entity that names no rate buys "
            "with no recoverable tax; a 'none'/'sales_tax' entity that names "
            "a rate is refused — only VAT has a recoverable input account"
        ),
    )
    received_on: date = Field(
        default_factory=date.today,
        description="Business date of the receipt; the journal's effective date",
    )
    idempotency_key: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Retry key: a repeat with the same key returns the ORIGINAL "
            "movement and journal instead of receiving twice. Without one, a "
            "retry receives again (a keyless retry can double-receive)"
        ),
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
    transaction_id: Optional[uuid.UUID] = None
    invoice_line_id: Optional[uuid.UUID] = None
    note: Optional[str] = None
    created_at: datetime
    created_by: Optional[uuid.UUID] = None

    model_config = {"from_attributes": True}


class StockMovementListResponse(BaseModel):
    """Wrapper for listing an item's movements."""

    movements: list[StockMovementResponse]
    total: int
