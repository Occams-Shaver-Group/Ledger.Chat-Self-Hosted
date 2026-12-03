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

A RECEIPT IS THE PURCHASE DOCUMENT
----------------------------------
``receive_stock`` is not a quantity edit: it moves the units AND posts the
purchase journal — Dr the item's inventory account (net) + Dr the entity's
input-tax account (when a rate is given), Cr Accounts Payable (a credit
purchase that names a supplier) or Cr the named Bank account (a cash
purchase) — in ONE database transaction with the movement. Without this the
first sale of received stock relieved an Inventory account nothing had ever
debited (GL 1200 went negative while the shelf said it was worth something).

The movement and the journal are therefore one fact, linked by
``stock_movements.transaction_id`` (UNIQUE): the journal commits with the
movement, and a refused journal rolls the quantity, the weighted average, the
movement and the draft journal back with it — a POST-stage refusal is
compensated explicitly because the draft has already committed by then. A
supplier bill is NOT the stock document: supplier invoices are
constructor-produced journals with no persisted lines and no posting hook,
and a receipt already achieves the same accounting — Dr Inventory / Cr AP
with the contact set — while the existing supplier-payment path settles the
AP control account.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.inventory import (
    DEFAULT_INVENTORY_ACCOUNT_CODE,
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

#: The trade-creditors control account a credit purchase credits. It is a
#: convention of every shipped chart (an AP control account), not an item
#: field: a supplier receipt must settle through the same 2000 the supplier
#: payment path debits.
ACCOUNTS_PAYABLE_CODE = "2000"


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


class StockReceiptSupplierNotFoundError(InventoryServiceError):
    """The named supplier is not a contact in the receipt's entity (404).

    A contact id from another entity is invisible here for the same reason a
    foreign item id is: crediting one company's Accounts Payable for another
    company's purchase is a cross-tenant payable, not a validation nit.
    """

    def __init__(self, supplier_id: object) -> None:
        super().__init__(
            f"supplier {supplier_id!r} is not a contact in this stock "
            "receipt's entity — a receipt can only credit its own supplier.",
            status_code=404,
            error_type="stock_receipt_supplier_not_found",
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
    async def _receipt_account(
        db: AsyncSession,
        code: str,
        entity_id: Optional[uuid.UUID],
        *,
        allowed: tuple[tuple[str, str], ...],
        context: str,
        error_type: str,
        expected: str,
    ):
        """Resolve one receipt leg's account and refuse a wrong class by name.

        The class is what the leg MEANS — a code alone is not: some charts
        use 1200 for Deposits Held, and 2000 is only creditors because it is
        Liability/CurrentLiability in the book. Resolve per entity, and name
        the code, the class found and the class required; never post to
        "whatever shares the code".
        """
        from src.services.coa_service import CoaService

        account = await CoaService.get_account_by_code(
            db, code, entity_id=entity_id
        )
        if account is None:
            raise InventoryServiceError(
                f"stock receipt: {context} account {code!r} is not in the "
                "chart of accounts for this entity — add the account or "
                "correct the receipt.",
                status_code=422,
                error_type="stock_receipt_account_missing",
            )
        if (account.category, account.type) not in allowed:
            raise InventoryServiceError(
                f"stock receipt: account {code!r} is {account.category} "
                f"({account.type}), not {expected}, and cannot be used as "
                f"{context}.",
                status_code=422,
                error_type=error_type,
            )
        return account

    @staticmethod
    async def _receipt_postings(
        db: AsyncSession,
        item: InventoryItem,
        entity_id: Optional[uuid.UUID],
        quantity: int,
        unit_cost_pence: int,
        vat_rate: Optional[str],
        supplier_id: Optional[uuid.UUID],
        bank_account_code: Optional[str],
    ) -> tuple[list, int, int]:
        """The purchase journal's legs, and the (net, vat) they were built from.

        Dr the item's inventory account (NET) · Dr the entity's recoverable
        input-tax account for the tax (when a rate is given) · Cr Accounts
        Payable 2000 for the gross (a supplier-named credit purchase) or Cr
        the named Bank account (a cash purchase). VAT is ``vat_from_net`` —
        the ONE floor rule every constructor uses — so a receipt's gross is
        the same pence a supplier invoice for the same net would produce.

        Tax-system gate: only a VAT chart has a recoverable input account
        (``input_tax_code`` gives 2220 for ``vat`` and nothing else). A
        ``none``/``sales_tax`` entity that sends a rate is refused by name
        rather than booking tax to an account that does not represent it;
        a VAT entity that sends no rate buys with no recoverable tax, which
        is a stated choice, not a guess.
        """
        from src.services.invoice_service import InvoiceService
        from src.services.tax_rate_service import (
            UnknownTaxRateError,
            input_tax_code,
        )
        from src.services.vat_math import vat_from_net
        from src.validators.transaction import PostingCreate

        tax_system = await InvoiceService._entity_tax_system(db, entity_id)
        if vat_rate and (tax_system or "").strip().lower() != "vat":
            raise InventoryServiceError(
                f"stock receipt: this entity's tax system is {tax_system!r} "
                "and only a VAT entity has a recoverable input-tax account — "
                "book the receipt without vat_rate.",
                status_code=422,
                error_type="stock_receipt_vat_unsupported",
            )
        input_code = input_tax_code(tax_system) if vat_rate else None
        if vat_rate and input_code is None:
            # vat always maps to 2220 today; a chart-less tax system that
            # later loses its input account must refuse, never debit 0.
            raise InventoryServiceError(
                f"stock receipt: this entity's tax system {tax_system!r} has "
                "no recoverable input-tax account; book the receipt without "
                "vat_rate.",
                status_code=422,
                error_type="stock_receipt_vat_unsupported",
            )

        net = quantity * unit_cost_pence
        try:
            vat = vat_from_net(net, vat_rate) if vat_rate else 0
        except UnknownTaxRateError as exc:
            # A label the VAT engine cannot read is a refusal, not a 500 —
            # and never a silent zero (F63-4 defect 1).
            raise InventoryServiceError(
                f"stock receipt: {exc}",
                status_code=422,
                error_type="stock_receipt_vat_rate_invalid",
            ) from None
        gross = net + vat
        if gross <= 0:
            # PostingCreate requires one positive side, so a zero-value
            # journal is not expressible; a free receipt is refused by name
            # instead of inventing a penny.
            raise InventoryServiceError(
                "stock receipt: a receipt whose net and tax are both zero "
                "cannot post a purchase journal — give the units a cost.",
                status_code=422,
                error_type="stock_receipt_zero_value",
            )

        inventory_code = (
            item.inventory_account_code or DEFAULT_INVENTORY_ACCOUNT_CODE
        )
        inventory_account = await InventoryService._receipt_account(
            db,
            inventory_code,
            entity_id,
            allowed=(("Asset", "CurrentAsset"),),
            context="the stock inventory",
            error_type="stock_receipt_inventory_account_invalid",
            expected="Asset (CurrentAsset)",
        )

        postings = [
            PostingCreate(
                account_id=inventory_account.id,
                debit_amount=net,
                description=(
                    f"Stock receipt {item.sku} — {quantity} × "
                    f"{unit_cost_pence}p (net)"
                ),
            )
        ]
        if vat > 0:
            input_account = await InventoryService._receipt_account(
                db,
                input_code,
                entity_id,
                allowed=(("Liability", "CurrentLiability"),),
                context="the recoverable input tax",
                error_type="stock_receipt_input_tax_account_invalid",
                expected="Liability (CurrentLiability)",
            )
            postings.append(
                PostingCreate(
                    account_id=input_account.id,
                    debit_amount=vat,
                    description=f"Input VAT {vat_rate}",
                )
            )

        if supplier_id is not None:
            payable_account = await InventoryService._receipt_account(
                db,
                ACCOUNTS_PAYABLE_CODE,
                entity_id,
                allowed=(("Liability", "CurrentLiability"),),
                context="the supplier payable",
                error_type="stock_receipt_ap_account_invalid",
                expected="Liability (CurrentLiability)",
            )
            postings.append(
                PostingCreate(
                    account_id=payable_account.id,
                    credit_amount=gross,
                    description=f"Stock received from supplier {supplier_id}",
                )
            )
        else:
            bank_account = await InventoryService._receipt_account(
                db,
                bank_account_code,
                entity_id,
                allowed=(("Asset", "Bank"),),
                context="the paying bank",
                error_type="stock_receipt_bank_account_invalid",
                expected="Asset (Bank)",
            )
            postings.append(
                PostingCreate(
                    account_id=bank_account.id,
                    credit_amount=gross,
                    description=f"Stock paid from {bank_account_code}",
                )
            )
        return postings, net, vat

    @staticmethod
    async def _replay_receipt(
        db: AsyncSession,
        transaction_id: uuid.UUID,
        entity_id: Optional[uuid.UUID],
        idempotency_key: uuid.UUID,
    ) -> StockMovementResponse:
        """The movement an existing receipt journal already backs.

        A retry with the same key must return the ORIGINAL receipt — not
        receive again. The journal is found by key, its movement by the
        UNIQUE ``transaction_id``. A journal with no movement cannot be
        replayed (it should be impossible: the two commit together), so it is
        refused by name rather than guessed at.
        """
        from src.models.transaction import Transaction

        transaction = await db.get(Transaction, transaction_id)
        if transaction is None or transaction.entity_id != entity_id:
            raise InventoryServiceError(
                f"stock receipt idempotency key {idempotency_key!r} belongs "
                "to a journal that is not in this entity.",
                status_code=409,
                error_type="stock_receipt_idempotency_conflict",
            )
        movement = (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.transaction_id == transaction.id
                )
            )
        ).scalar_one_or_none()
        if movement is None:
            raise InventoryServiceError(
                f"stock receipt idempotency key {idempotency_key!r} already "
                f"belongs to journal {transaction.id}, which carries no "
                "receipt movement — it cannot be replayed.",
                status_code=409,
                error_type="stock_receipt_idempotency_conflict",
            )
        return StockMovementResponse.model_validate(movement)

    @staticmethod
    async def receive_stock(
        db: AsyncSession,
        item_id: uuid.UUID,
        quantity: int,
        unit_cost_pence: int,
        *,
        note: Optional[str] = None,
        supplier_id: Optional[uuid.UUID] = None,
        bank_account_code: Optional[str] = None,
        vat_rate: Optional[str] = None,
        received_on: Optional[date] = None,
        idempotency_key: Optional[uuid.UUID] = None,
    ) -> StockMovementResponse:
        """Receive ``quantity`` units at ``unit_cost_pence`` — the purchase.

        The item's unit cost becomes the weighted average of what was already
        there and what arrived, AND the receipt posts its purchase journal in
        the SAME transaction: Dr inventory (net) + Dr input tax (when a rate
        is given) = Cr Accounts Payable (``supplier_id``) or Cr Bank
        (``bank_account_code``). A receipt is the purchase document for
        stocked items, so ``stock_movements.transaction_id`` records the
        journal and the two facts are written together.

        Exactly one payment target is required. A supplier-named receipt is a
        credit purchase: its journal carries the contact and its gross sits
        on the AP control account the supplier-payment path settles. A
        bank-named receipt is a cash purchase. An ambiguous or missing target
        is refused by name, never defaulted.

        ``unit_cost_pence`` is NET; ``vat_rate`` is the recoverable
        input-tax label. A VAT entity that names no rate buys with no
        recoverable tax (documented); a ``none``/``sales_tax`` entity that
        names one is refused, because only VAT has an input-tax account.

        Retry safety: with ``idempotency_key`` a repeat returns the ORIGINAL
        movement and journal (looked up by key, then by the movement's UNIQUE
        ``transaction_id``) instead of receiving twice. Without a key a fresh
        transaction is created, so a keyless retry can double-receive — the
        caller's key is the guarantee.

        A refused journal rolls back the quantity, the weighted average, the
        movement AND the draft journal: a refusal while creating the journal
        is rolled back by that call, and a refusal while POSTING it is
        compensated explicitly (the draft was already committed), so a stock
        receipt cannot exist without its ledger entry — nor a draft without
        its movement.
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
        if supplier_id is None and not bank_account_code:
            raise InventoryServiceError(
                "a stock receipt is a purchase: name either supplier_id (a "
                "credit purchase, Cr Accounts Payable 2000) or "
                "bank_account_code (a cash purchase, Cr that Bank account) — "
                "exactly one of the two is required.",
                status_code=422,
                error_type="stock_receipt_payment_required",
            )
        if supplier_id is not None and bank_account_code:
            raise InventoryServiceError(
                "a stock receipt cannot be both a credit purchase "
                "(supplier_id) and a cash purchase (bank_account_code); name "
                "exactly one.",
                status_code=422,
                error_type="stock_receipt_payment_ambiguous",
            )

        item = await InventoryService.get_item(db, item_id)
        entity_id = item.entity_id

        if supplier_id is not None:
            from src.models.contact import Contact

            supplier = await db.get(Contact, supplier_id)
            if supplier is None or supplier.entity_id != entity_id:
                raise StockReceiptSupplierNotFoundError(supplier_id)

        # A repeat must return the ORIGINAL receipt before anything moves.
        if idempotency_key is not None:
            from src.models.transaction import Transaction

            replay = (
                await db.execute(
                    select(Transaction.id).where(
                        Transaction.idempotency_key == idempotency_key
                    )
                )
            ).scalar_one_or_none()
            if replay is not None:
                return await InventoryService._replay_receipt(
                    db, replay, entity_id, idempotency_key
                )

        postings, net, vat = await InventoryService._receipt_postings(
            db,
            item,
            entity_id,
            quantity,
            unit_cost_pence,
            vat_rate,
            supplier_id,
            bank_account_code,
        )

        # ── Stage the shelf and the movement; the journal commits them ──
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
            cost_pence=net,
            movement_type="receipt",
            note=note,
        )
        db.add(movement)

        from src.models.transaction import Transaction
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionService,
            TransactionServiceError,
        )
        from src.validators.transaction import TransactionCreate

        data = TransactionCreate(
            idempotency_key=idempotency_key or uuid.uuid4(),
            description=f"Stock receipt {item.sku} × {quantity}",
            effective_date=received_on or date.today(),
            contact_id=supplier_id,
            postings=postings,
        )
        try:
            # create_transaction commits the movement and the journal as one
            # unit of work — the same discipline approval uses for a sale.
            transaction = await TransactionService.create_transaction(
                db,
                data,
                entity_id=entity_id,
                document_total=net + vat,
            )
        except IdempotencyConflictError as exc:
            # Lost the race to another writer with the same key: undo this
            # receipt's staged quantity/cost and replay the winner's movement.
            await db.rollback()
            return await InventoryService._replay_receipt(
                db, exc.existing_transaction_id, entity_id, data.idempotency_key
            )
        except TransactionServiceError as exc:
            await db.rollback()
            raise InventoryServiceError(
                f"stock receipt refused: {exc.message}",
                status_code=exc.status_code or 422,
                error_type="stock_receipt_journal_refused",
            ) from None

        # Link the movement to its journal before posting: the draft's own
        # commit must carry the link. A refusal at POST time is compensated
        # below — the draft there has already committed, so it is deleted
        # with the movement and the shelf change, not left behind.
        movement_id = movement.id
        draft_id = transaction.id
        movement.transaction_id = draft_id
        await db.commit()
        try:
            await TransactionService.post_transaction(db, draft_id)
        except TransactionServiceError as exc:
            # ``create_transaction`` already committed the draft journal and
            # the movement, so its rollback cannot undo a POST-stage refusal:
            # without compensation the shelf stays moved, the movement stays,
            # and a same-key retry is answered with the unposted draft. Undo
            # the whole receipt explicitly — restore the exact prior quantity
            # and unit cost, then delete the movement and the draft journal
            # with its postings.
            await db.rollback()
            draft = await db.get(Transaction, draft_id)
            if draft is None or draft.status == "draft":
                # Only a DRAFT is deletable; a journal that did post keeps
                # its movement (posted rows are append-only).
                compensated_item = await db.get(InventoryItem, item_id)
                if compensated_item is not None:
                    compensated_item.quantity_on_hand = old_quantity
                    compensated_item.unit_cost_pence = old_cost
                stored_movement = await db.get(StockMovement, movement_id)
                if stored_movement is not None:
                    await db.delete(stored_movement)
                if draft is not None:
                    await db.delete(draft)
                await db.commit()
                raise InventoryServiceError(
                    f"stock receipt refused: journal {draft_id} could not be "
                    f"posted ({exc.message}); the receipt was rolled back — "
                    "quantity, unit cost, movement and draft journal are all "
                    "restored, so a retry with the same idempotency key is "
                    "safe.",
                    status_code=422,
                    error_type="stock_receipt_journal_refused",
                ) from None
            raise InventoryServiceError(
                f"stock receipt refused: journal {draft_id} could not be "
                f"posted ({exc.message}).",
                status_code=422,
                error_type="stock_receipt_journal_refused",
            ) from None

        # ``post_transaction`` already committed; the flush makes the movement
        # persistent even for a caller whose journal service mock did not,
        # so the response is read from the stored row either way.
        await db.flush()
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
