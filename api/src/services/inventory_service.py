"""Inventory item ledger and weighted-average COGS engine (Contract F2 / D8).

The ledger keeps integer minor units only.  A receipt adds value to the item
(``round_half_up(quantity * unit_cost_minor)``) and posts a balanced journal:

    receipt   Dr inventory account (1200)   Cr offset account (default 2000)
    issue     Dr COGS account (5000)        Cr inventory account (1200)

An issue removes value at the item's weighted-average cost
(``value_on_hand_minor / quantity_on_hand``) using ``ROUND_HALF_UP``; a full
issue returns the entire remaining value so the item zeroes exactly and no
one-penny residue is stranded.  Stock and value never go negative.

Every movement is written inside one database transaction with its posted
journal (and the item balance update); any failure rolls the whole unit back.
Idempotency is keyed on ``(entity_id, idempotency_key)``: an identical retry
returns the recorded movement without posting or changing stock, and a
different payload under the same key is a 409 conflict.

Approval gate: inventory movements are authenticated owner/admin entries
posted by this service.  ``orchestrator.ensure_approved`` is deliberately NOT
called for the movement or its COGS journal — the REST role gate (owner/admin)
is the control, and the journal is posted directly through
``TransactionService`` so an inventory movement can never stall as a draft
while the stock ledger says it happened.
"""

from __future__ import annotations

import logging
import os
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.entity import Entity
from src.models.inventory import (
    DEFAULT_COGS_ACCOUNT_CODE,
    DEFAULT_INVENTORY_ACCOUNT_CODE,
    DEFAULT_RECEIPT_OFFSET_CODE,
    VALID_MOVEMENT_KINDS,
    InventoryItem,
    InventoryMovement,
)
from src.services.coa_service import CoaService
from src.services.period_lock_service import PeriodClosedError
from src.services.transaction_service import (
    IdempotencyConflictError,
    TransactionService,
    TransactionServiceError,
)
from src.validators.inventory import (
    InventoryItemCreate,
    InventoryMovementCreate,
)
from src.validators.transaction import PostingCreate, TransactionCreate

logger = logging.getLogger(__name__)

_Q4 = Decimal("0.0001")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")


class InventoryError(Exception):
    """A typed refusal from the inventory service.

    Mirrors ``MigrationBatchError``: ``error_type`` is the stable name the
    API and chat can act on (``inventory_sku_exists``,
    ``inventory_insufficient_stock``, ``inventory_account_invalid``, ...),
    ``details`` carries a machine-readable payload when the refusal has one
    (available/requested stock, the offending account code and reason).
    """

    status_code: int = 422
    error_type: str = "inventory_invalid"

    def __init__(
        self,
        error_type: str = "inventory_invalid",
        message: Optional[str] = None,
        *,
        status_code: Optional[int] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.error_type = error_type
        self.message = message or error_type
        self.details = details
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)


# ---------------------------------------------------------------------------
# Pure math helpers (unit-testable, no database)
# ---------------------------------------------------------------------------

def round_half_up(value: Decimal) -> int:
    """Round a Decimal to an integer using ``ROUND_HALF_UP``."""
    if not isinstance(value, Decimal):
        value = Decimal(str(value))
    return int(value.quantize(_ONE, rounding=ROUND_HALF_UP))


def normalise_quantity(value: Any) -> Decimal:
    """Validate a quantity (> 0, at most 4 decimal places) and fix its scale.

    Returns a ``Decimal`` quantised to four decimal places.  Refuses a
    non-finite, non-positive or over-precise quantity with the typed
    ``inventory_invalid_quantity`` refusal.
    """
    if isinstance(value, Decimal):
        quantity = value
    else:
        try:
            quantity = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise InventoryError(
                "inventory_invalid_quantity",
                f"quantity {value!r} is not a decimal number",
            ) from None
    if not quantity.is_finite():
        raise InventoryError(
            "inventory_invalid_quantity",
            f"quantity {value!r} is not finite",
        )
    if quantity <= 0:
        raise InventoryError(
            "inventory_invalid_quantity",
            "quantity must be greater than zero",
            details={"quantity": str(value)},
        )
    try:
        quantized = quantity.quantize(_Q4)
    except InvalidOperation:
        raise InventoryError(
            "inventory_invalid_quantity",
            f"quantity {value!r} must have at most 4 decimal places",
        ) from None
    if quantized != quantity:
        raise InventoryError(
            "inventory_invalid_quantity",
            f"quantity {value!r} has more than 4 decimal places",
            details={"quantity": str(value)},
        )
    return quantized


def _format_quantity(quantity: Decimal) -> str:
    """Render a quantity without trailing zeroes (10.0000 -> '10')."""
    return format(Decimal(quantity).normalize(), "f")


def _format_price(unit_cost_minor: int) -> str:
    """Render a minor-unit price in major units with two decimals."""
    return format(Decimal(int(unit_cost_minor)) / _HUNDRED, ".2f")


def receipt_value(quantity: Decimal, unit_cost_minor: int) -> int:
    """Value of a receipt in integer minor units; must be greater than zero."""
    qty = normalise_quantity(quantity)
    if (
        isinstance(unit_cost_minor, bool)
        or not isinstance(unit_cost_minor, int)
        or unit_cost_minor < 0
    ):
        raise InventoryError(
            "inventory_invalid_amount",
            "unit_cost_minor must be a non-negative integer number of "
            "minor units",
            details={"unit_cost_minor": str(unit_cost_minor)},
        )
    value = round_half_up(qty * Decimal(unit_cost_minor))
    if value <= 0:
        raise InventoryError(
            "inventory_invalid_amount",
            f"receipt value for {_format_quantity(qty)} x {unit_cost_minor} "
            "minor units rounds to zero; the amount is too small",
            details={
                "quantity": _format_quantity(qty),
                "unit_cost_minor": unit_cost_minor,
            },
        )
    return value


def issue_value(
    quantity: Decimal,
    quantity_on_hand: Decimal,
    value_on_hand_minor: int,
) -> int:
    """Value removed from stock by an issue, in integer minor units.

    A full issue returns the item's entire remaining value exactly so the
    item zeroes without a penny residue.  A partial issue removes its
    proportional share using ``ROUND_HALF_UP``.  Refuses an oversell, and
    guarantees ``0 < value <= value_on_hand_minor``.
    """
    qty = normalise_quantity(quantity)
    on_hand = Decimal(quantity_on_hand)
    if on_hand < 0:
        raise InventoryError(
            "inventory_invalid_quantity",
            "quantity_on_hand cannot be negative",
        )
    if value_on_hand_minor < 0:
        raise InventoryError(
            "inventory_invalid_amount",
            "value_on_hand_minor cannot be negative",
        )
    if qty > on_hand:
        raise InventoryError(
            "inventory_insufficient_stock",
            f"cannot issue {_format_quantity(qty)}: only "
            f"{_format_quantity(on_hand)} on hand",
            status_code=409,
            details={
                "available": _format_quantity(on_hand),
                "requested": _format_quantity(qty),
            },
        )
    if qty == on_hand:
        if value_on_hand_minor <= 0:
            raise InventoryError(
                "inventory_invalid_amount",
                "the item holds no value to issue",
            )
        return int(value_on_hand_minor)

    value = round_half_up(
        qty * Decimal(int(value_on_hand_minor)) / on_hand
    )
    if value <= 0:
        raise InventoryError(
            "inventory_invalid_amount",
            f"issue value for {_format_quantity(qty)} of "
            f"{_format_quantity(on_hand)} rounds to zero; the amount is too "
            "small",
        )
    if value > value_on_hand_minor:
        raise InventoryError(
            "inventory_invalid_amount",
            "issue value exceeds the value on hand",
        )
    return value


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class InventoryService:
    """Stateless service for inventory items, movements and COGS postings."""

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _require_active_entity(db: AsyncSession, entity_id: uuid.UUID):
        entity = await db.get(Entity, entity_id)
        if entity is None or not getattr(entity, "is_active", False):
            raise InventoryError(
                "entity_not_found",
                f"Entity '{entity_id}' not found",
                status_code=404,
            )
        return entity

    @staticmethod
    async def _resolve_account(
        db: AsyncSession,
        code: str,
        entity_id: uuid.UUID,
        *,
        role: str,
        expected_category: Optional[str] = None,
    ):
        """Resolve an entity-scoped active COA account by code, or refuse."""
        account = await CoaService.get_account_by_code(
            db, code, entity_id=entity_id
        )
        if account is None:
            raise InventoryError(
                "inventory_account_invalid",
                f"{role} account {code!r} does not exist for this entity",
                details={"code": code, "role": role, "reason": "missing"},
            )
        if not account.is_active:
            raise InventoryError(
                "inventory_account_invalid",
                f"{role} account {code!r} is inactive",
                details={"code": code, "role": role, "reason": "inactive"},
            )
        if expected_category is not None and account.category != expected_category:
            raise InventoryError(
                "inventory_account_invalid",
                f"{role} account {code!r} is a {account.category} account; "
                f"it must be {expected_category}",
                details={
                    "code": code,
                    "role": role,
                    "reason": "wrong_category",
                    "actual_category": account.category,
                    "expected_category": expected_category,
                },
            )
        return account

    @staticmethod
    async def _find_item_by_sku(
        db: AsyncSession, entity_id: uuid.UUID, sku: str
    ) -> Optional[InventoryItem]:
        result = await db.execute(
            select(InventoryItem).where(
                InventoryItem.entity_id == entity_id,
                func.lower(InventoryItem.sku) == sku.lower(),
            )
        )
        return result.scalars().first()

    @staticmethod
    async def _find_movement_by_idempotency(
        db: AsyncSession, entity_id: uuid.UUID, idempotency_key: uuid.UUID
    ) -> Optional[InventoryMovement]:
        result = await db.execute(
            select(InventoryMovement).where(
                InventoryMovement.entity_id == entity_id,
                InventoryMovement.idempotency_key == idempotency_key,
            )
        )
        return result.scalars().first()

    @staticmethod
    def _requested_receipt_offset(data: InventoryMovementCreate) -> str:
        if data.offset_account_code is None:
            return DEFAULT_RECEIPT_OFFSET_CODE
        cleaned = data.offset_account_code.strip()
        return cleaned or DEFAULT_RECEIPT_OFFSET_CODE

    @staticmethod
    def _same_idempotent_payload(
        existing: InventoryMovement,
        *,
        item_id: uuid.UUID,
        data: InventoryMovementCreate,
        quantity: Decimal,
    ) -> bool:
        same = (
            existing.item_id == item_id
            and existing.kind == data.kind
            and Decimal(existing.quantity) == quantity
            and existing.movement_date == data.movement_date
        )
        if data.kind == "receipt":
            same = (
                same
                and existing.unit_cost_minor == data.unit_cost_minor
                and existing.offset_account_code
                == InventoryService._requested_receipt_offset(data)
            )
        return same

    @staticmethod
    def _currency_of(entity) -> str:
        raw = getattr(entity, "currency", None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().upper()
        return "GBP"

    @staticmethod
    def _journal_key(entity_id: uuid.UUID, movement_key: uuid.UUID) -> uuid.UUID:
        """Deterministic journal idempotency key derived from the movement key.

        Scoped to the entity so two companies that happen to send the same
        client UUID do not collide on the transaction table's global unique
        key.
        """
        return uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"inventory:{entity_id}:{movement_key}",
        )

    @staticmethod
    async def _post_journal(
        db: AsyncSession,
        *,
        entity_id: uuid.UUID,
        currency: str,
        description: str,
        effective_date,
        postings: list[PostingCreate],
        idempotency_key: uuid.UUID,
    ):
        """Create and post one balanced two-leg journal without committing."""
        tx_data = TransactionCreate(
            description=description,
            effective_date=effective_date,
            currency=currency,
            postings=postings,
            idempotency_key=idempotency_key,
        )
        try:
            transaction = await TransactionService.create_transaction(
                db, tx_data, entity_id=entity_id, commit=False
            )
            return await TransactionService.post_transaction(
                db,
                transaction.id,
                entity_id=entity_id,
                commit=False,
                mirror=False,
            )
        except PeriodClosedError as exc:
            raise InventoryError(
                "period_closed",
                exc.message,
                status_code=409,
                details={"locked_through": exc.locked_through.isoformat()},
            ) from exc
        except IdempotencyConflictError as exc:
            raise InventoryError(
                "inventory_idempotency_conflict",
                f"journal idempotency key {idempotency_key} is already used",
                status_code=409,
                details={
                    "idempotency_key": str(idempotency_key),
                    "existing_transaction_id": str(
                        exc.existing_transaction_id
                    ),
                },
            ) from exc
        except TransactionServiceError as exc:
            raise InventoryError(
                getattr(exc, "error_type", None) or "inventory_posting_failed",
                getattr(exc, "message", None) or str(exc),
                status_code=getattr(exc, "status_code", None) or 422,
            ) from exc

    @staticmethod
    async def _mirror_after_commit(db: AsyncSession, transaction) -> None:
        """Best-effort Formance mirror after the unit is committed."""
        if not os.getenv("FORNANCE_LEDGER_URL"):
            return
        try:
            await db.refresh(transaction, attribute_names=["postings"])
            from src.services.entity_service import get_ledger_for_entity

            ledger = await get_ledger_for_entity(db, transaction.entity_id)
            await TransactionService._post_to_formance(
                db, transaction, ledger=ledger
            )
        except Exception:  # noqa: BLE001 — mirror never un-posts committed stock
            logger.warning(
                "inventory journal mirror failed for %s",
                getattr(transaction, "id", None),
            )

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------

    @staticmethod
    async def create_item(
        db: AsyncSession,
        data: InventoryItemCreate,
        *,
        entity_id: uuid.UUID,
        actor_id: Optional[uuid.UUID] = None,
        commit: bool = True,
    ) -> InventoryItem:
        """Create one inventory item after validating SKU and accounts."""
        await InventoryService._require_active_entity(db, entity_id)

        sku = (data.sku or "").strip()
        if not sku:
            raise InventoryError(
                "inventory_sku_invalid", "sku must not be blank"
            )
        if len(sku) > 64:
            raise InventoryError(
                "inventory_sku_invalid", "sku must be at most 64 characters"
            )
        name = (data.name or "").strip()
        if not name:
            raise InventoryError(
                "inventory_name_invalid", "name must not be blank"
            )

        existing = await InventoryService._find_item_by_sku(
            db, entity_id, sku
        )
        if existing is not None:
            raise InventoryError(
                "inventory_sku_exists",
                f"inventory item with sku {sku!r} already exists for this "
                "entity",
                status_code=409,
                details={"sku": sku},
            )

        inventory_code = (
            (data.inventory_account_code or "").strip()
            or DEFAULT_INVENTORY_ACCOUNT_CODE
        )
        cogs_code = (
            (data.cogs_account_code or "").strip()
            or DEFAULT_COGS_ACCOUNT_CODE
        )
        await InventoryService._resolve_account(
            db,
            inventory_code,
            entity_id,
            role="inventory",
            expected_category="Asset",
        )
        await InventoryService._resolve_account(
            db,
            cogs_code,
            entity_id,
            role="cogs",
            expected_category="Expense",
        )

        item = InventoryItem(
            entity_id=entity_id,
            sku=sku,
            name=name,
            quantity_on_hand=Decimal("0"),
            value_on_hand_minor=0,
            inventory_account_code=inventory_code,
            cogs_account_code=cogs_code,
            is_active=True,
            created_by=actor_id,
        )
        db.add(item)
        if not commit:
            await db.flush()
            return item

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raced = await InventoryService._find_item_by_sku(
                db, entity_id, sku
            )
            if raced is not None:
                raise InventoryError(
                    "inventory_sku_exists",
                    f"inventory item with sku {sku!r} already exists for "
                    "this entity",
                    status_code=409,
                    details={"sku": sku},
                ) from None
            raise
        await db.refresh(item)
        return item

    @staticmethod
    async def list_items(
        db: AsyncSession,
        *,
        entity_id: uuid.UUID,
        include_inactive: bool = False,
    ) -> list[InventoryItem]:
        """List the entity's inventory items ordered by SKU."""
        stmt = select(InventoryItem).where(
            InventoryItem.entity_id == entity_id
        )
        if not include_inactive:
            stmt = stmt.where(InventoryItem.is_active.is_(True))
        stmt = stmt.order_by(InventoryItem.sku, InventoryItem.id)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_item(
        db: AsyncSession,
        item_id: uuid.UUID,
        *,
        entity_id: uuid.UUID,
    ) -> InventoryItem:
        """Load one entity-scoped inventory item or raise 404."""
        item = await db.get(InventoryItem, item_id)
        if item is None or item.entity_id != entity_id:
            raise InventoryError(
                "inventory_item_not_found",
                f"inventory item {item_id} does not exist",
                status_code=404,
            )
        return item

    # ------------------------------------------------------------------
    # Movements
    # ------------------------------------------------------------------

    @staticmethod
    async def record_movement(
        db: AsyncSession,
        item_id: uuid.UUID,
        data: InventoryMovementCreate,
        *,
        entity_id: uuid.UUID,
        actor_id: Optional[uuid.UUID] = None,
        commit: bool = True,
    ) -> tuple[InventoryMovement, bool]:
        """Record one receipt or issue and post its balanced journal.

        Returns ``(movement, reused)``.  ``reused`` is True when the
        ``(entity_id, idempotency_key)`` already named an identical movement:
        nothing is posted and stock is untouched.
        """
        entity = await InventoryService._require_active_entity(db, entity_id)

        item = await db.get(InventoryItem, item_id)
        if item is None or item.entity_id != entity_id:
            raise InventoryError(
                "inventory_item_not_found",
                f"inventory item {item_id} does not exist",
                status_code=404,
            )
        if not item.is_active:
            raise InventoryError(
                "inventory_item_inactive",
                f"inventory item {item.sku!r} is inactive and cannot move",
                status_code=409,
            )

        quantity = normalise_quantity(data.quantity)
        if data.kind not in VALID_MOVEMENT_KINDS:
            raise InventoryError(
                "inventory_invalid_kind",
                f"unknown movement kind {data.kind!r}",
            )

        # ---- Idempotency comes before any state guard or posting ----
        existing = await InventoryService._find_movement_by_idempotency(
            db, entity_id, data.idempotency_key
        )
        if existing is not None:
            if InventoryService._same_idempotent_payload(
                existing,
                item_id=item.id,
                data=data,
                quantity=quantity,
            ):
                return existing, True
            raise InventoryError(
                "inventory_idempotency_conflict",
                f"idempotency key {data.idempotency_key} was already used "
                "for a different inventory movement",
                status_code=409,
                details={
                    "idempotency_key": str(data.idempotency_key),
                    "existing_movement_id": str(existing.id),
                },
            )

        # ---- Receipt or issue arithmetic and legs ----
        if data.kind == "receipt":
            if data.unit_cost_minor is None:
                raise InventoryError(
                    "inventory_invalid_amount",
                    "a receipt requires unit_cost_minor",
                )
            value = receipt_value(quantity, data.unit_cost_minor)
            offset_code = InventoryService._requested_receipt_offset(data)
            inventory_account = await InventoryService._resolve_account(
                db,
                item.inventory_account_code,
                entity_id,
                role="inventory",
                expected_category="Asset",
            )
            if offset_code == item.inventory_account_code:
                raise InventoryError(
                    "inventory_account_invalid",
                    f"offset account {offset_code!r} cannot be the item's "
                    "inventory account",
                    details={
                        "code": offset_code,
                        "role": "offset",
                        "reason": "is_inventory_account",
                    },
                )
            offset_account = await InventoryService._resolve_account(
                db,
                offset_code,
                entity_id,
                role="offset",
            )
            if offset_account.id == inventory_account.id:
                raise InventoryError(
                    "inventory_account_invalid",
                    f"offset account {offset_code!r} cannot be the item's "
                    "inventory account",
                    details={
                        "code": offset_code,
                        "role": "offset",
                        "reason": "is_inventory_account",
                    },
                )
            new_quantity = Decimal(item.quantity_on_hand) + quantity
            new_value = int(item.value_on_hand_minor) + value
            recorded_unit_cost = int(data.unit_cost_minor)
            recorded_offset = getattr(
                offset_account, "code", offset_code
            ) or offset_code
            description = (
                f"Inventory receipt {item.sku} x "
                f"{_format_quantity(quantity)} @ "
                f"{_format_price(recorded_unit_cost)}"
            )
            postings = [
                PostingCreate(
                    account_id=inventory_account.id,
                    debit_amount=value,
                ),
                PostingCreate(
                    account_id=offset_account.id,
                    credit_amount=value,
                ),
            ]
        else:
            if data.unit_cost_minor is not None:
                raise InventoryError(
                    "inventory_invalid_amount",
                    "issue unit_cost_minor is computed by the engine and "
                    "must be omitted",
                    details={"unit_cost_minor": data.unit_cost_minor},
                )
            if (
                data.offset_account_code is not None
                and data.offset_account_code.strip()
            ):
                raise InventoryError(
                    "inventory_account_invalid",
                    "issue offset_account_code must be omitted; the item's "
                    "COGS account is used",
                    details={
                        "code": data.offset_account_code,
                        "role": "offset",
                        "reason": "offset_not_allowed_for_issue",
                    },
                )
            value = issue_value(
                quantity,
                item.quantity_on_hand,
                int(item.value_on_hand_minor),
            )
            inventory_account = await InventoryService._resolve_account(
                db,
                item.inventory_account_code,
                entity_id,
                role="inventory",
                expected_category="Asset",
            )
            cogs_account = await InventoryService._resolve_account(
                db,
                item.cogs_account_code,
                entity_id,
                role="cogs",
                expected_category="Expense",
            )
            if cogs_account.id == inventory_account.id:
                raise InventoryError(
                    "inventory_account_invalid",
                    f"COGS account {item.cogs_account_code!r} cannot be the "
                    "item's inventory account",
                    details={
                        "code": item.cogs_account_code,
                        "role": "cogs",
                        "reason": "is_inventory_account",
                    },
                )
            new_quantity = Decimal(item.quantity_on_hand) - quantity
            new_value = int(item.value_on_hand_minor) - value
            recorded_unit_cost = round_half_up(Decimal(value) / quantity)
            recorded_offset = item.cogs_account_code
            description = (
                f"Inventory issue (COGS) {item.sku} x "
                f"{_format_quantity(quantity)}"
            )
            postings = [
                PostingCreate(
                    account_id=cogs_account.id,
                    debit_amount=value,
                ),
                PostingCreate(
                    account_id=inventory_account.id,
                    credit_amount=value,
                ),
            ]

        if new_value < 0:
            raise InventoryError(
                "inventory_invalid_amount",
                "movement would make the item's value negative",
            )

        # ---- Journal, stock update and movement are one unit ----
        journal_key = InventoryService._journal_key(
            entity_id, data.idempotency_key
        )
        rolled_back = False
        try:
            transaction = await InventoryService._post_journal(
                db,
                entity_id=entity_id,
                currency=InventoryService._currency_of(entity),
                description=description,
                effective_date=data.movement_date,
                postings=postings,
                idempotency_key=journal_key,
            )

            # Stock changes only after the journal has posted in this session.
            item.quantity_on_hand = new_quantity
            item.value_on_hand_minor = new_value

            movement = InventoryMovement(
                entity_id=entity_id,
                item_id=item.id,
                kind=data.kind,
                quantity=quantity,
                unit_cost_minor=recorded_unit_cost,
                value_minor=value,
                quantity_after=new_quantity,
                value_after_minor=new_value,
                movement_date=data.movement_date,
                offset_account_code=recorded_offset,
                transaction_id=transaction.id,
                idempotency_key=data.idempotency_key,
                memo=data.memo,
                created_by=actor_id,
            )
            db.add(movement)

            if commit:
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    rolled_back = True
                    raced = (
                        await InventoryService._find_movement_by_idempotency(
                            db, entity_id, data.idempotency_key
                        )
                    )
                    if (
                        raced is not None
                        and InventoryService._same_idempotent_payload(
                            raced,
                            item_id=item_id,
                            data=data,
                            quantity=quantity,
                        )
                    ):
                        return raced, True
                    raise InventoryError(
                        "inventory_idempotency_conflict",
                        f"idempotency key {data.idempotency_key} was "
                        "already used for a different inventory movement",
                        status_code=409,
                        details={
                            "idempotency_key": str(data.idempotency_key)
                        },
                    ) from None
            else:
                await db.flush()
        except InventoryError:
            if commit and not rolled_back:
                await db.rollback()
            raise
        except Exception:
            if commit and not rolled_back:
                await db.rollback()
            raise

        if commit:
            await db.refresh(movement)
            await db.refresh(item)
            await InventoryService._mirror_after_commit(db, transaction)
        return movement, False

    @staticmethod
    async def list_movements(
        db: AsyncSession,
        item_id: uuid.UUID,
        *,
        entity_id: uuid.UUID,
    ) -> list[InventoryMovement]:
        """List an item's movements newest first, entity scoped."""
        await InventoryService.get_item(db, item_id, entity_id=entity_id)
        stmt = (
            select(InventoryMovement)
            .where(
                InventoryMovement.entity_id == entity_id,
                InventoryMovement.item_id == item_id,
            )
            .order_by(
                InventoryMovement.created_at.desc(),
                InventoryMovement.id.desc(),
            )
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())


__all__ = [
    "InventoryError",
    "InventoryService",
    "round_half_up",
    "normalise_quantity",
    "receipt_value",
    "issue_value",
]
