"""Stock ledger service (point 6) — receipts, weighted average, sales, returns.

THE ONE ARITHMETIC
------------------
Quantity is whole units; money is integer pence. The weighted average after a
receipt is ``round_half_up((qty × old_cost + q_in × cost_in) / (qty + q_in))``
in integer arithmetic — no floats, and the same half-up rule the FX translator
uses, so a penny never appears or disappears between the ledger and the item.

WHY A DRAFT DOES NOT MOVE STOCK
-------------------------------
``plan_sale_cost`` is called when an invoice DRAFT is written: it answers
"what will this sale cost?" from the item's current average and refuses a
quantity the shelf cannot cover. It writes nothing, so an abandoned draft
leaves the shelf and the ledger untouched. Only approval calls
``issue_for_sale``, and only approval writes the sale movement.

EXACTLY ONCE, BY CONSTRUCTION
-----------------------------
``stock_movements.invoice_line_id`` is UNIQUE. ``issue_for_sale`` checks it and
refuses a second issuance (``stock_already_issued``); the database refuses even
if two processes race. Because approval issues the movement in the same
database transaction as the journal posting, a refused journal rolls both
back, and a retry issues again exactly once.

FULL REVERSALS RETURN STOCK; VALUE-ONLY PARTIAL CREDITS DO NOT
-------------------------------------------------------------
``restore_for_invoice`` is called only when the reversal is whole-invoice: a
credit note that closes the invoice, or a cancellation/rejection. It returns
each line's remaining units and their stored cost, so quantity and value move
together. A PARTIAL credit note that names its invoice lines calls
``restore_lines`` and returns exactly those units. A partial credit with NO
line detail reverses the cost value pro-rata through the journal builder (see
``InvoiceService._post_credit_note_to_gl``) but does NOT return quantity: the
money alone cannot say which units came back, so the caller names them. That
limitation is deliberate, and documented in ``FORMANCE-COVERAGE.md`` §4b.

WHAT MAY COME BACK IS ARITHMETIC, NOT A MARKER
----------------------------------------------
For each invoice line the returnable quantity is ``issued - returned``: the
sum of its sale movements' units minus the sum of its ``sale_return``
movements' units. A return carries ``invoice_line_id`` too (the partial UNIQUE
index on the model permits it), so two partial credits and then a closing one
add up exactly, and a retried credit cannot return the same unit twice. The
old per-invoice ``note`` marker fired once and never again, which is why a
partial credit followed by a closing credit could not restore the second
batch.

Each return is valued at the SALE's stored cost, never the item's current
average: the value that left is the value that comes back. The closing units
take the remainder of the line's cost, so cumulative returns add back to the
penny instead of leaving a rounding residue.
"""

from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.inventory import (
    InventoryItem,
    StockMovement,
)
from src.tenancy.scope_enforcement import current_entity_scope
from src.validators.inventory import (
    InventoryItemCreate,
    InventoryItemListResponse,
    InventoryItemResponse,
    StockMovementResponse,
)


def round_half_up(numerator: int, denominator: int) -> int:
    """Round ``numerator / denominator`` half-up in integer arithmetic."""
    return (2 * numerator + denominator) // (2 * denominator)


def returned_cost(
    total_cost_pence: int,
    issued_quantity: int,
    already_returned_quantity: int,
    quantity: int,
    already_returned_pence: int,
) -> int:
    """The exact cost of ``quantity`` units coming back out of a sale.

    ``round_half_up(total × quantity / issued)`` for a partial return; the
    units that CLOSE the line take ``total - already_returned_pence`` instead,
    so the cumulative return is the sale's cost to the penny and no rounding
    residue is left on the shelf. ONE rule, used by the credit-note line (its
    stored ``cost_pence``) and by the movement it writes, so the journal and
    the ledger cannot disagree about what came back.
    """
    if quantity <= 0 or issued_quantity <= 0:
        return 0
    if already_returned_quantity + quantity >= issued_quantity:
        return max(0, total_cost_pence - already_returned_pence)
    return round_half_up(total_cost_pence * quantity, issued_quantity)


class InventoryServiceError(Exception):
    """Base exception for stock-ledger errors."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: Optional[str] = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


class InventoryItemNotFoundError(InventoryServiceError):
    """The item does not exist in the caller's entity scope."""

    def __init__(self, identifier: object) -> None:
        super().__init__(
            f"inventory item {identifier!r} not found",
            status_code=404,
            error_type="inventory_item_not_found",
        )


class InsufficientStockError(InventoryServiceError):
    """The requested quantity exceeds what is on the shelf (422, by name)."""

    def __init__(self, sku: str, requested: int, on_hand: int) -> None:
        super().__init__(
            f"stock item {sku!r} has {on_hand} unit(s) on hand; "
            f"{requested} requested — receipt more stock before selling it.",
            status_code=422,
            error_type="insufficient_stock",
        )


class StockAlreadyIssuedError(InventoryServiceError):
    """This invoice line already has its sale movement (exactly-once)."""

    def __init__(self, invoice_line_id: object) -> None:
        super().__init__(
            f"invoice line {invoice_line_id!r} has already issued its stock; "
            "a line issues exactly once.",
            status_code=409,
            error_type="stock_already_issued",
        )


class InventoryService:
    """Entity-scoped stock ledger operations."""

    # ------------------------------------------------------------------
    # Scope
    # ------------------------------------------------------------------

    @staticmethod
    def _scope(entity_id: Optional[uuid.UUID] = None) -> Optional[uuid.UUID]:
        """The entity an inventory call acts for.

        An explicit id wins (the invoice path knows the invoice's entity even
        when the request carries no header); otherwise the request-bound scope
        applies. ``None`` is the legacy/global book, exactly as it is on every
        other entity-scoped table.
        """
        if entity_id is not None:
            return entity_id
        return current_entity_scope.get()

    @staticmethod
    def _scoped(stmt, column, entity_id: Optional[uuid.UUID] = None):
        """AND the entity predicate into ``stmt`` (NULL = the legacy scope)."""
        scope = InventoryService._scope(entity_id)
        if scope is None:
            return stmt.where(column.is_(None))
        return stmt.where(column == scope)

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------

    @staticmethod
    async def create_item(
        db: AsyncSession,
        data: InventoryItemCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> InventoryItemResponse:
        """Create a stocked item in the caller's entity scope.

        The SKU is unique per entity — checked here so the ordinary duplicate
        is a named 409 rather than an IntegrityError; the UNIQUE constraint
        remains the backstop for a race.
        """
        scope = InventoryService._scope(entity_id)
        duplicate = await db.execute(
            InventoryService._scoped(
                select(InventoryItem.id).where(InventoryItem.sku == data.sku),
                InventoryItem.entity_id,
                scope,
            )
        )
        if duplicate.scalar_one_or_none() is not None:
            raise InventoryServiceError(
                f"stock item {data.sku!r} already exists in this entity",
                status_code=409,
                error_type="inventory_sku_duplicate",
            )

        item = InventoryItem(
            entity_id=scope,
            sku=data.sku,
            name=data.name,
            quantity_on_hand=0,
            unit_cost_pence=0,
            inventory_account_code=data.inventory_account_code,
            cogs_account_code=data.cogs_account_code,
        )
        db.add(item)
        await db.commit()
        await db.refresh(item)
        return InventoryItemResponse.model_validate(item)

    @staticmethod
    async def list_items(
        db: AsyncSession,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> InventoryItemListResponse:
        """List the caller's items, ordered by SKU."""
        stmt = InventoryService._scoped(
            select(InventoryItem).order_by(InventoryItem.sku),
            InventoryItem.entity_id,
            entity_id,
        )
        rows = (await db.execute(stmt)).scalars().all()
        items = [InventoryItemResponse.model_validate(row) for row in rows]
        return InventoryItemListResponse(items=items, total=len(items))

    @staticmethod
    async def get_item(
        db: AsyncSession,
        item_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> InventoryItem:
        """Return one item in scope, or 404 — another entity's id is invisible.

        Returns the ORM row (not the response) because the callers that need
        it — planning a sale, issuing one — need the stored quantity and
        average, and the route serialises it through ``InventoryItemResponse``.
        """
        stmt = InventoryService._scoped(
            select(InventoryItem).where(InventoryItem.id == item_id),
            InventoryItem.entity_id,
            entity_id,
        )
        item = (await db.execute(stmt)).scalar_one_or_none()
        if item is None:
            raise InventoryItemNotFoundError(item_id)
        return item

    @staticmethod
    async def list_movements(
        db: AsyncSession,
        item_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[StockMovementResponse]:
        """Every movement of one item, oldest first; 404 for a foreign id."""
        await InventoryService.get_item(db, item_id, entity_id=entity_id)
        stmt = (
            select(StockMovement)
            .where(StockMovement.item_id == item_id)
            .order_by(StockMovement.created_at, StockMovement.id)
        )
        rows = (await db.execute(stmt)).scalars().all()
        return [StockMovementResponse.model_validate(row) for row in rows]

    # ------------------------------------------------------------------
    # Receipts and the weighted average
    # ------------------------------------------------------------------

    @staticmethod
    async def receive_stock(
        db: AsyncSession,
        item_id: uuid.UUID,
        quantity: int,
        unit_cost_pence: int,
        note: Optional[str] = None,
    ) -> StockMovementResponse:
        """Receive ``quantity`` units at ``unit_cost_pence`` and average them.

        The item's unit cost becomes the weighted average of what was already
        there and what arrived. The movement records the TOTAL cost of the
        receipt (``quantity × unit_cost_pence``), because a movement is a
        value fact too; the purchase side of stock is out of scope, so no
        supplier bill is created here.
        """
        if quantity <= 0:
            raise InventoryServiceError(
                "a stock receipt must move at least one unit",
                status_code=422,
                error_type="stock_quantity_invalid",
            )
        if unit_cost_pence < 0:
            raise InventoryServiceError(
                "a stock receipt cannot have a negative unit cost",
                status_code=422,
                error_type="stock_unit_cost_invalid",
            )

        item = await InventoryService.get_item(db, item_id)
        old_quantity = item.quantity_on_hand
        old_cost = item.unit_cost_pence
        new_quantity = old_quantity + quantity
        item.unit_cost_pence = round_half_up(
            old_quantity * old_cost + quantity * unit_cost_pence,
            new_quantity,
        )
        item.quantity_on_hand = new_quantity

        movement = StockMovement(
            entity_id=item.entity_id,
            item_id=item.id,
            quantity_delta=quantity,
            cost_pence=quantity * unit_cost_pence,
            movement_type="receipt",
            note=note,
        )
        db.add(movement)
        await db.commit()
        await db.refresh(movement)
        return StockMovementResponse.model_validate(movement)

    # ------------------------------------------------------------------
    # Sales
    # ------------------------------------------------------------------

    @staticmethod
    async def plan_sale_cost(
        db: AsyncSession,
        item: InventoryItem,
        quantity: int,
    ) -> int:
        """The total cost of selling ``quantity`` units, at today's average.

        Called when the invoice DRAFT is written, so the preview and the
        posting agree on one number. Refuses a quantity the shelf cannot cover
        with a named 422 — a draft that promises stock nobody has is a false
        document, not a plan.

        ``unit_cost_pence`` is already an integer average, so the product is
        exact; there is no second rounding to disagree with the receipt's.
        """
        if quantity <= 0:
            raise InventoryServiceError(
                "a sale must move at least one unit",
                status_code=422,
                error_type="stock_quantity_invalid",
            )
        # A direct caller can pass any row it loaded; a request bound to one
        # entity must not plan against another entity's stock.
        scope = InventoryService._scope()
        if scope is not None and item.entity_id != scope:
            raise InventoryItemNotFoundError(item.id)
        if quantity > item.quantity_on_hand:
            raise InsufficientStockError(
                item.sku, quantity, item.quantity_on_hand
            )
        return quantity * item.unit_cost_pence

    @staticmethod
    async def issued_line_ids(
        db: AsyncSession,
        line_ids: list[uuid.UUID],
    ) -> set[uuid.UUID]:
        """The invoice lines that already have a sale movement.

        Empty input answers without a query — the ordinary service-line
        invoice must not touch the stock tables at all.
        """
        ids = [line_id for line_id in line_ids if line_id is not None]
        if not ids:
            return set()
        rows = await db.execute(
            select(StockMovement.invoice_line_id).where(
                StockMovement.invoice_line_id.in_(ids),
                StockMovement.movement_type == "sale",
            )
        )
        return {row for row in rows.scalars().all() if row is not None}

    @staticmethod
    async def issue_for_sale(
        db: AsyncSession,
        line,
    ) -> Optional[StockMovement]:
        """Issue one invoice line's units, once, and record the cost.

        A line with no item is a service line and returns ``None`` without
        touching stock. A line whose movement already exists is refused by
        name (``stock_already_issued``) — approval skips those lines, so a
        retry is a no-op while a genuine second issue stays impossible.

        The item and the movement are only staged here; the caller's unit of
        work (approval) commits them in the same transaction as the journal.
        """
        item_id = getattr(line, "inventory_item_id", None)
        if item_id is None:
            return None

        issued = await db.execute(
            select(StockMovement.id).where(
                StockMovement.invoice_line_id == line.id,
                # Point 7 — a return also carries the line, so "already
                # issued" means a SALE exists, not just any movement.
                StockMovement.movement_type == "sale",
            )
        )
        if issued.scalar_one_or_none() is not None:
            raise StockAlreadyIssuedError(line.id)

        item = await db.get(InventoryItem, item_id)
        if item is None:
            raise InventoryServiceError(
                f"invoice line {line.id} names inventory item {item_id}, "
                "which no longer exists",
                status_code=422,
                error_type="inventory_item_missing",
            )
        scope = InventoryService._scope()
        if scope is not None and item.entity_id != scope:
            raise InventoryItemNotFoundError(item.id)

        quantity = line.quantity
        if quantity <= 0:
            raise InventoryServiceError(
                "an invoice line must sell at least one unit",
                status_code=422,
                error_type="stock_quantity_invalid",
            )
        if quantity > item.quantity_on_hand:
            raise InsufficientStockError(
                item.sku, quantity, item.quantity_on_hand
            )

        item.quantity_on_hand -= quantity
        movement = StockMovement(
            entity_id=item.entity_id,
            item_id=item.id,
            quantity_delta=-quantity,
            cost_pence=getattr(line, "cost_pence", None) or 0,
            movement_type="sale",
            invoice_line_id=line.id,
            note=f"Sale on invoice line {line.id}",
        )
        db.add(movement)
        # Flush so the UNIQUE violation (if another writer won the race)
        # surfaces inside the caller's transaction, not at commit time.
        await db.flush()
        return movement

    # ------------------------------------------------------------------
    # Reversals — whole-invoice and per-line
    # ------------------------------------------------------------------

    @staticmethod
    async def _movement_state(
        db: AsyncSession,
        line_ids: list[uuid.UUID],
    ) -> dict[uuid.UUID, dict[str, object]]:
        """What each line issued, what has already come back, and its sale.

        ONE query for the whole invoice: the returnable quantity is
        ``issued - returned`` per line, and the sale movement holds both the
        item and the stored cost every return must be valued at. A line that
        never issued (a service line, or one whose item is gone) has no
        entry — it is not an error to return nothing for it.
        """
        ids = [line_id for line_id in line_ids if line_id is not None]
        if not ids:
            return {}
        rows = await db.execute(
            select(StockMovement).where(
                StockMovement.invoice_line_id.in_(ids),
                StockMovement.movement_type.in_(("sale", "sale_return")),
            )
        )
        state: dict[uuid.UUID, dict[str, object]] = {}
        for movement in rows.scalars().all():
            entry = state.setdefault(
                movement.invoice_line_id,
                {
                    "issued": 0,
                    "returned": 0,
                    "returned_pence": 0,
                    "sale": None,
                },
            )
            if movement.movement_type == "sale":
                entry["sale"] = movement
                # A sale's delta is negative; the units it issued are its
                # magnitude. If two sales somehow exist the partial UNIQUE
                # index would have refused the second, so this is a sum only
                # for the reader's sake.
                entry["issued"] = int(entry["issued"]) - movement.quantity_delta
            else:
                entry["returned"] = int(entry["returned"]) + movement.quantity_delta
                entry["returned_pence"] = (
                    int(entry["returned_pence"]) + movement.cost_pence
                )
        return state

    @staticmethod
    async def restore_lines(
        db: AsyncSession,
        invoice,
        quantities: dict[uuid.UUID, int],
    ) -> int:
        """Return a NAMED quantity of stock per invoice line (point 7).

        This is what a line-named credit note calls: it returns exactly the
        units the note says came back, not a pro-rata guess. The ceiling is
        arithmetic — ``issued - returned`` per line — and asking for more than
        remains is refused by name (``stock_return_exceeds_issued``) rather
        than inventing stock. A line with no sale movement is refused when a
        return is actually requested for it; zero quantities are skipped.

        Each movement is LINKED to its invoice line (a return may share the
        column with the sale since the uniqueness is a partial index on
        sales), which is what lets a later call, or a closing credit, compute
        what is still out. The cost is the sale's stored cost, not the item's
        current average: the value that left is the value that comes back.

        Returns the number of lines whose units were returned; 0 for an empty
        request (a service-only or already fully returned credit).
        """
        wanted = {
            line_id: quantity
            for line_id, quantity in quantities.items()
            if quantity and quantity > 0
        }
        if not wanted:
            return 0

        lines = {
            line.id: line
            for line in (getattr(invoice, "lines", None) or [])
        }
        state = await InventoryService._movement_state(db, list(wanted))

        for line_id, quantity in wanted.items():
            line = lines.get(line_id)
            if line is None:
                raise InventoryServiceError(
                    f"invoice {getattr(invoice, 'id', '?')} has no line "
                    f"{line_id} to return stock for",
                    status_code=422,
                    error_type="stock_return_line_unknown",
                )
            entry = state.get(line_id) or {}
            sale = entry.get("sale")
            if sale is None:
                raise InventoryServiceError(
                    f"invoice line {line_id} has issued no stock, so none "
                    "can be returned for it",
                    status_code=422,
                    error_type="stock_return_not_issued",
                )
            issued = int(entry.get("issued") or 0)
            returned = int(entry.get("returned") or 0)
            remaining = issued - returned
            if quantity > remaining:
                raise InventoryServiceError(
                    f"invoice line {getattr(line, 'description', line_id)!r} "
                    f"has {remaining} unit(s) left to return; {quantity} "
                    "requested.",
                    status_code=422,
                    error_type="stock_return_exceeds_issued",
                )
            cost = returned_cost(
                sale.cost_pence,
                issued,
                returned,
                quantity,
                int(entry.get("returned_pence") or 0),
            )
            item = await db.get(InventoryItem, sale.item_id)
            if item is None:
                raise InventoryServiceError(
                    f"stock return for invoice "
                    f"{getattr(invoice, 'id', '?')}: item {sale.item_id} no "
                    "longer exists",
                    status_code=422,
                    error_type="inventory_item_missing",
                )
            # Blend the average like a receipt, and stage the movement in the
            # caller's transaction so a refused journal removes it.
            new_quantity = item.quantity_on_hand + quantity
            if new_quantity > 0:
                item.unit_cost_pence = round_half_up(
                    item.quantity_on_hand * item.unit_cost_pence + cost,
                    new_quantity,
                )
            item.quantity_on_hand = new_quantity
            db.add(
                StockMovement(
                    entity_id=item.entity_id,
                    item_id=item.id,
                    quantity_delta=quantity,
                    cost_pence=cost,
                    movement_type="sale_return",
                    invoice_line_id=line_id,
                    note=(
                        f"Stock return for invoice "
                        f"{getattr(invoice, 'id', '?')} line {line_id}"
                    ),
                )
            )

        await db.flush()
        return len(wanted)

    @staticmethod
    async def restore_for_invoice(db: AsyncSession, invoice) -> int:
        """Return EVERY remaining unit of an invoice's issued lines.

        Only whole-invoice reversals call this (a credit that closes the
        invoice, a cancellation, a rejection). It is the same arithmetic as
        :meth:`restore_lines` with "everything that is left" as the request,
        so a partial credit that already returned one batch does not stop the
        closing one: the marker this used to rely on fired once per invoice
        and could never restore the second batch.

        Each sale movement is returned at its own stored cost, not the item's
        current average — the value that left is the value that comes back.
        The weighted average is then blended with whatever arrived in the
        meantime, which is what keeps quantity and value consistent when two
        batches at different costs are on the shelf.

        Returns the number of lines restored; 0 for an invoice with no stock
        or one whose units are already all back (``issued - returned`` is the
        idempotency key, not a note marker).
        """
        lines = getattr(invoice, "lines", None) or []
        line_ids = [
            line.id
            for line in lines
            if getattr(line, "inventory_item_id", None) is not None
        ]
        if not line_ids:
            return 0

        state = await InventoryService._movement_state(db, line_ids)
        quantities: dict[uuid.UUID, int] = {}
        for line in lines:
            if getattr(line, "inventory_item_id", None) is None:
                continue
            entry = state.get(line.id) or {}
            remaining = int(entry.get("issued") or 0) - int(
                entry.get("returned") or 0
            )
            if remaining > 0:
                quantities[line.id] = remaining
        return await InventoryService.restore_lines(db, invoice, quantities)
