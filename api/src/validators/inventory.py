"""Pydantic schemas for the inventory item ledger (Contract F2 / D8).

``InventoryItemCreate`` creates one stock-keeping unit.  There is no
``opening_quantity`` / ``opening_unit_cost_minor`` field: opening stock is
recorded as a normal ``receipt`` movement with a chosen offset account, so
the opening journal balances through the ledger like every later receipt.

``InventoryMovementCreate`` is one receipt or issue.  A receipt supplies the
per-unit cost in minor units and (optionally) the credit offset account
(default 2000 Trade Creditors); an issue supplies neither — the weighted
average cost is computed by the engine and the item's COGS account is used.

Quantities are serialised as fixed-scale decimal strings (four decimal
places) so API clients see a stable representation independent of the
database's trailing-zero storage.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_serializer, field_validator

_Q4 = Decimal("0.0001")
_ONE = Decimal("1")


def _clean_required(value: str, field_name: str) -> str:
    """Strip surrounding whitespace; refuse an empty result."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be blank")
    return cleaned


def _clean_optional(value: Optional[str]) -> Optional[str]:
    """Strip surrounding whitespace; treat a blank string as absent."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class InventoryItemCreate(BaseModel):
    """Create one inventory item (SKU, name and posting accounts)."""

    sku: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Stock-keeping unit code, unique per entity (case-insensitive)",
    )
    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable item name",
    )
    inventory_account_code: str = Field(
        default="1200",
        min_length=1,
        max_length=10,
        description="COA code of the inventory asset account (must be Asset)",
    )
    cogs_account_code: str = Field(
        default="5000",
        min_length=1,
        max_length=10,
        description="COA code of the cost-of-sales account (must be Expense)",
    )

    @field_validator("sku", "name")
    @classmethod
    def _required_text(cls, value: str, info) -> str:
        return _clean_required(value, info.field_name)

    @field_validator("inventory_account_code", "cogs_account_code")
    @classmethod
    def _account_code(cls, value: str, info) -> str:
        return _clean_required(value, info.field_name)


class InventoryMovementCreate(BaseModel):
    """Record one stock receipt or issue; both post a balanced journal."""

    kind: Literal["receipt", "issue"] = Field(
        ...,
        description="Movement kind: receipt (in) or issue (out, posts COGS)",
    )
    quantity: Decimal = Field(
        ...,
        gt=0,
        description="Quantity moved (> 0, at most 4 decimal places)",
    )
    unit_cost_minor: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Receipt only: per-unit cost in minor units. Issues must omit "
            "it — the engine computes the weighted-average cost"
        ),
    )
    movement_date: date = Field(
        ...,
        description="Business date of the movement (journal effective date)",
    )
    offset_account_code: Optional[str] = Field(
        default=None,
        max_length=10,
        description=(
            "Receipt only: credit account code (default 2000). Issues must "
            "omit it — the item's COGS account is used"
        ),
    )
    memo: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Optional movement narrative",
    )
    idempotency_key: uuid.UUID = Field(
        ...,
        description="Client-supplied UUID making the movement safe to retry",
    )

    @field_validator("quantity")
    @classmethod
    def _quantity_precision(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("quantity must be a finite decimal")
        try:
            quantized = value.quantize(_Q4)
        except InvalidOperation:
            raise ValueError("quantity must have at most 4 decimal places") from None
        if quantized != value:
            raise ValueError("quantity must have at most 4 decimal places")
        return quantized

    @field_validator("offset_account_code", "memo")
    @classmethod
    def _optional_text(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional(value)


class InventoryItemResponse(BaseModel):
    """One inventory item with its computed weighted-average cost."""

    id: uuid.UUID
    entity_id: uuid.UUID
    sku: str
    name: str
    quantity_on_hand: Decimal
    value_on_hand_minor: int
    weighted_average_cost_minor: Optional[int] = None
    inventory_account_code: str
    cogs_account_code: str
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @field_serializer("quantity_on_hand")
    def _serialize_quantity(self, value: Decimal) -> str:
        return format(Decimal(value).quantize(_Q4), "f")

    @classmethod
    def weighted_average_cost_minor_for(
        cls, quantity_on_hand: Decimal, value_on_hand_minor: int
    ) -> Optional[int]:
        """Weighted-average cost per unit in minor units, or None at qty 0."""
        quantity = Decimal(quantity_on_hand or 0)
        if quantity <= 0:
            return None
        return int(
            (Decimal(int(value_on_hand_minor)) / quantity).quantize(
                _ONE, rounding=ROUND_HALF_UP
            )
        )

    @classmethod
    def from_item(cls, item) -> "InventoryItemResponse":
        return cls(
            id=item.id,
            entity_id=item.entity_id,
            sku=item.sku,
            name=item.name,
            quantity_on_hand=Decimal(item.quantity_on_hand or 0),
            value_on_hand_minor=int(item.value_on_hand_minor or 0),
            weighted_average_cost_minor=cls.weighted_average_cost_minor_for(
                item.quantity_on_hand or Decimal("0"),
                int(item.value_on_hand_minor or 0),
            ),
            inventory_account_code=item.inventory_account_code,
            cogs_account_code=item.cogs_account_code,
            is_active=bool(item.is_active),
            created_at=item.created_at,
            updated_at=item.updated_at,
        )


class InventoryMovementResponse(BaseModel):
    """One posted inventory receipt or issue."""

    id: uuid.UUID
    entity_id: uuid.UUID
    item_id: uuid.UUID
    kind: str
    quantity: Decimal
    unit_cost_minor: int
    value_minor: int
    quantity_after: Decimal
    value_after_minor: int
    movement_date: date
    offset_account_code: Optional[str] = None
    transaction_id: Optional[uuid.UUID] = None
    idempotency_key: uuid.UUID
    memo: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}

    @field_serializer("quantity", "quantity_after")
    def _serialize_quantity(self, value: Decimal) -> str:
        return format(Decimal(value).quantize(_Q4), "f")

    @classmethod
    def from_movement(cls, movement) -> "InventoryMovementResponse":
        return cls(
            id=movement.id,
            entity_id=movement.entity_id,
            item_id=movement.item_id,
            kind=movement.kind,
            quantity=Decimal(movement.quantity),
            unit_cost_minor=movement.unit_cost_minor,
            value_minor=movement.value_minor,
            quantity_after=Decimal(movement.quantity_after),
            value_after_minor=movement.value_after_minor,
            movement_date=movement.movement_date,
            offset_account_code=movement.offset_account_code,
            transaction_id=movement.transaction_id,
            idempotency_key=movement.idempotency_key,
            memo=movement.memo,
            created_at=movement.created_at,
        )


class InventoryMovementResult(BaseModel):
    """A movement and whether an idempotent replay returned it."""

    movement: InventoryMovementResponse
    reused: bool


__all__ = [
    "InventoryItemCreate",
    "InventoryMovementCreate",
    "InventoryItemResponse",
    "InventoryMovementResponse",
    "InventoryMovementResult",
]
