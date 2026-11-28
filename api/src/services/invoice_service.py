"""Business logic for Invoicing — InvoiceService — Module 6."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.contact import Contact
from src.models.invoice import CreditNote, Invoice, InvoiceLine
from src.validators.invoice import (
    CreditNoteResponse,
    InvoiceCreate,
    InvoiceLineCreate,
    InvoiceListResponse,
    InvoiceResponse,
)

if TYPE_CHECKING:  # imported lazily at runtime to keep model loading light
    from src.models.entity import Entity


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class InvoiceServiceError(Exception):
    """Base exception for invoice service errors."""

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


class InvoiceNotFoundError(InvoiceServiceError):
    """Invoice not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Invoice '{identifier}' not found", status_code=404)


class InvoiceImmutableError(InvoiceServiceError):
    """Attempted to modify a sent invoice."""

    def __init__(self, invoice_id: uuid.UUID, status: str) -> None:
        super().__init__(
            f"Invoice {invoice_id} is already {status} and cannot be modified",
            status_code=422,
        )


class InvoiceLifecycleError(InvoiceServiceError):
    """Invalid status transition."""

    def __init__(self, invoice_id: uuid.UUID, current: str, target: str) -> None:
        super().__init__(
            f"Cannot transition invoice {invoice_id} from '{current}' to '{target}'",
            status_code=422,
        )


class ContactNotFoundError(InvoiceServiceError):
    """Contact not found."""

    def __init__(self, contact_id: uuid.UUID) -> None:
        super().__init__(f"Contact '{contact_id}' not found", status_code=404)


class SellerIdentityError(InvoiceServiceError):
    """The seller cannot be named on the invoice (F52).

    Never a fallback literal: an invoice that names a company other than the
    one keeping the books is worse than no invoice. The missing field names
    travel with the error so the caller can say exactly what to fill in.
    """

    def __init__(
        self,
        message: str,
        missing_fields: Optional[list[str]] = None,
    ) -> None:
        super().__init__(
            message,
            status_code=422,
            error_type="seller_identity_incomplete",
        )
        self.missing_fields = list(missing_fields or [])


#: Fields a seller block must carry before any invoice can be printed (F52).
SELLER_REQUIRED_FIELDS = ("name", "address_line1", "city", "postcode")


def render_pdf_bytes(html: str) -> bytes:
    """Render HTML to PDF bytes (WeasyPrint).

    Kept as a module-level seam so ``render_invoice_html`` can be tested
    without a browser engine — WeasyPrint needs system libraries that are
    not present on every machine.
    """
    from weasyprint import HTML

    return HTML(string=html).write_pdf()


# ---------------------------------------------------------------------------
# VAT calculation
# ---------------------------------------------------------------------------

def _calculate_vat(unit_price: int, quantity: int, vat_rate: str) -> tuple[int, int]:
    """Calculate vat_amount and line_total for a line item.

    Uses the same integer helper as the constructors and the VAT engine
    (review finding 22): no float rounding, no per-path disagreement.
    """
    from src.services.vat_math import vat_from_net

    net = unit_price * quantity
    vat_amount = vat_from_net(net, vat_rate)
    line_total = net + vat_amount
    return vat_amount, line_total


# ---------------------------------------------------------------------------
# Response mapping
# ---------------------------------------------------------------------------

def _invoice_to_response(invoice: Invoice) -> InvoiceResponse:
    """Map an ORM Invoice to an InvoiceResponse."""
    return InvoiceResponse.model_validate(invoice)


def _credit_note_to_response(cn: CreditNote) -> CreditNoteResponse:
    """Map an ORM CreditNote to a CreditNoteResponse."""
    return CreditNoteResponse.model_validate(cn)


# ---------------------------------------------------------------------------
# InvoiceService
# ---------------------------------------------------------------------------


class InvoiceService:
    """Stateless service for invoice lifecycle, credit notes, and PDF generation."""

    # ------------------------------------------------------------------
    # Reference generation
    # ------------------------------------------------------------------

    @staticmethod
    async def _generate_inv_reference(db: AsyncSession, issue_date: date) -> str:
        """Generate the next INV-YYYY-NNNN reference for the given year."""
        year = issue_date.year
        prefix = f"INV-{year}-"

        # Count existing invoices with references for this year
        stmt = select(func.count()).where(
            Invoice.reference.like(f"INV-{year}-%")
        )
        result = await db.execute(stmt)
        count = result.scalar_one() + 1

        return f"{prefix}{count:04d}"

    @staticmethod
    async def _generate_cn_reference(db: AsyncSession) -> str:
        """Generate the next CN-YYYY-NNNN reference for the current year."""
        year = datetime.now(timezone.utc).year
        prefix = f"CN-{year}-"

        stmt = select(func.count()).where(
            CreditNote.reference.like(f"CN-{year}-%")
        )
        result = await db.execute(stmt)
        count = result.scalar_one() + 1

        return f"{prefix}{count:04d}"

    # ------------------------------------------------------------------
    # Create invoice (Draft)
    # ------------------------------------------------------------------

    @staticmethod
    async def create_invoice(
        db: AsyncSession,
        data: InvoiceCreate,
    ) -> InvoiceResponse:
        """Create a new invoice in Draft status with calculated totals.

        Raises ContactNotFoundError if contact_id does not exist.
        """
        # Validate contact exists
        contact = await db.get(Contact, data.contact_id)
        if contact is None:
            raise ContactNotFoundError(data.contact_id)

        # Calculate line totals
        lines_orm: list[InvoiceLine] = []
        subtotal = 0
        vat_total = 0

        for i, line_data in enumerate(data.lines):
            vat_amount, line_total = _calculate_vat(
                line_data.unit_price,
                line_data.quantity,
                line_data.vat_rate,
            )
            line = InvoiceLine(
                description=line_data.description,
                quantity=line_data.quantity,
                unit_price=line_data.unit_price,
                vat_rate=line_data.vat_rate,
                vat_amount=vat_amount,
                line_total=line_total,
                sort_order=i,
            )
            lines_orm.append(line)
            subtotal += line_data.unit_price * line_data.quantity
            vat_total += vat_amount

        total = subtotal + vat_total

        invoice = Invoice(
            contact_id=data.contact_id,
            status="draft",
            issue_date=data.issue_date,
            due_date=data.due_date,
            subtotal=subtotal,
            vat_total=vat_total,
            total=total,
            currency=data.currency,
            notes=data.notes,
            lines=lines_orm,
        )
        db.add(invoice)
        await db.commit()
        await db.refresh(invoice)

        # Update contact AR balance
        await InvoiceService._update_contact_balance(db, data.contact_id)

        return _invoice_to_response(invoice)

    @staticmethod
    async def _resolve_invoice_entity(db: AsyncSession) -> Optional[uuid.UUID]:
        """Entity scope for an invoice posting.

        Invoices are not entity-scoped yet, so the posting uses the only
        active entity when there is exactly one. With several entities the
        call fails loudly instead of writing to the shared ``main`` ledger
        (review finding 2).
        """
        from src.models.entity import Entity

        result = await db.execute(select(Entity.id).where(Entity.is_active.is_(True)))
        ids = list(result.scalars().all())
        if len(ids) == 1:
            return ids[0]
        if not ids:
            return None  # legacy single-ledger deployment
        raise InvoiceServiceError(
            "invoice posting needs an entity scope; "
            f"{len(ids)} active entities exist and invoices are not entity-scoped yet",
            status_code=409,
            error_type="ambiguous_invoice_entity",
        )

    @staticmethod
    async def _resolve_invoice_seller(db: AsyncSession) -> "Entity":
        """The entity whose identity is printed on an invoice (F52).

        Deliberately the SAME resolution as the GL posting
        (:meth:`_resolve_invoice_entity`): the invoice and its journal can
        never name different companies. No fallback literal — with no active
        entity, several active entities, or an incomplete identity the call
        refuses with 422 ``seller_identity_incomplete`` naming the reason.
        """
        from src.models.entity import Entity

        try:
            entity_id = await InvoiceService._resolve_invoice_entity(db)
        except InvoiceServiceError as exc:
            raise SellerIdentityError(
                f"seller identity cannot be determined: {exc.message}"
            ) from None

        if entity_id is None:
            raise SellerIdentityError(
                "seller identity cannot be determined: there is no active "
                "entity, so the invoice has no company to name. Create the "
                "entity (or reactivate it) first."
            )

        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise SellerIdentityError(
                f"seller identity cannot be determined: entity {entity_id} "
                "is no longer available"
            )

        missing = [
            field
            for field in SELLER_REQUIRED_FIELDS
            if not (getattr(entity, field) or "").strip()
        ]
        if entity.vat_registered and not (entity.vat_number or "").strip():
            # A UK VAT invoice must show the seller's VAT number.
            missing.append("vat_number")

        if missing:
            raise SellerIdentityError(
                "seller identity is incomplete: the business is missing "
                + ", ".join(missing)
                + ". Add them in Company details before sending or "
                "printing an invoice — an invoice names the seller, and "
                "printing the wrong company would make it a false document.",
                missing_fields=missing,
            )

        return entity

    @staticmethod
    async def _post_invoice_to_gl(
        db: AsyncSession,
        invoice: Invoice,
    ) -> None:
        """Post the double-entry journal for a sent invoice.

        Debits Accounts Receivable (1100) for the gross amount, credits
        Revenue (4000) for the net subtotal, and credits Output VAT (2210)
        for the VAT portion. 2210, not 2100: 2100 is a long-term liability in
        every shipped COA (review finding 2).
        """
        from src.validators.transaction import PostingCreate, TransactionCreate
        from src.services.transaction_service import TransactionService
        from src.services.coa_service import CoaService

        gross = invoice.subtotal + invoice.vat_total
        entity_id = await InvoiceService._resolve_invoice_entity(db)

        ar_acct = await CoaService.get_account_by_code(db, "1100", entity_id=entity_id)
        sales_acct = await CoaService.get_account_by_code(db, "4000", entity_id=entity_id)
        vat_acct = await CoaService.get_account_by_code(db, "2210", entity_id=entity_id)
        missing = [
            code
            for code, acct in (("1100", ar_acct), ("4000", sales_acct))
            if acct is None
        ]
        if missing:
            raise InvoiceServiceError(
                f"invoice posting: COA is missing {', '.join(missing)}", status_code=422
            )
        if invoice.vat_total > 0 and vat_acct is None:
            raise InvoiceServiceError(
                "invoice posting: COA has no output VAT account (2210)", status_code=422
            )

        ref = invoice.reference or "INV"
        postings = [
            PostingCreate(
                account_id=ar_acct.id, debit_amount=gross, credit_amount=0,
                description=f"{ref} — Accounts Receivable",
            ),
            PostingCreate(
                account_id=sales_acct.id, debit_amount=0,
                credit_amount=invoice.subtotal,
                description=f"{ref} — Revenue",
            ),
        ]
        if invoice.vat_total > 0:
            postings.append(PostingCreate(
                account_id=vat_acct.id, debit_amount=0,
                credit_amount=invoice.vat_total,
                description=f"{ref} — Output VAT",
            ))

        tx = TransactionCreate(
            idempotency_key=uuid.uuid4(),
            description=f"Invoice {ref}",
            effective_date=invoice.issue_date,
            postings=postings,
        )
        created = await TransactionService.create_transaction(
            db, tx, entity_id=entity_id
        )
        await TransactionService.post_transaction(db, created.id)

    @staticmethod
    async def _post_credit_note_to_gl(
        db: AsyncSession,
        invoice: Invoice,
        credit_total: int,
    ) -> None:
        """Reverse the invoice's ledger entry when it is credited in full.

        Without this the AR, revenue and output VAT stay on the books after a
        credit note (review finding 28).
        """
        from src.validators.transaction import PostingCreate, TransactionCreate
        from src.services.transaction_service import TransactionService
        from src.services.coa_service import CoaService

        gross = invoice.subtotal + invoice.vat_total
        if abs(credit_total) < gross:
            raise InvoiceServiceError(
                "partial credit notes are not supported; the credit must cover "
                "the whole invoice",
                status_code=422,
            )

        entity_id = await InvoiceService._resolve_invoice_entity(db)
        ar_acct = await CoaService.get_account_by_code(db, "1100", entity_id=entity_id)
        sales_acct = await CoaService.get_account_by_code(db, "4000", entity_id=entity_id)
        vat_acct = await CoaService.get_account_by_code(db, "2210", entity_id=entity_id)

        ref = invoice.reference or "INV"
        postings = [
            PostingCreate(
                account_id=ar_acct.id, debit_amount=0, credit_amount=gross,
                description=f"{ref} — Credit note AR reversal",
            ),
            PostingCreate(
                account_id=sales_acct.id, debit_amount=invoice.subtotal,
                credit_amount=0,
                description=f"{ref} — Credit note revenue reversal",
            ),
        ]
        if invoice.vat_total > 0:
            postings.append(PostingCreate(
                account_id=vat_acct.id, debit_amount=invoice.vat_total,
                credit_amount=0,
                description=f"{ref} — Credit note output VAT reversal",
            ))

        tx = TransactionCreate(
            idempotency_key=uuid.uuid4(),
            description=f"Credit note for {ref}",
            effective_date=datetime.now(timezone.utc).date(),
            postings=postings,
        )
        created = await TransactionService.create_transaction(
            db, tx, entity_id=entity_id
        )
        await TransactionService.post_transaction(db, created.id)

    # ------------------------------------------------------------------
    # Send invoice (Draft → Sent)
    # ------------------------------------------------------------------

    @staticmethod
    async def send_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Send an invoice: Draft → Sent, set reference, archive the PDF.

        F53: the PDF that is sent is stored once and linked to the invoice in
        the SAME transaction as the reference and the ``sent`` status, so
        "sent" implies "the copy exists" and a render failure sends nothing.
        The document store's own commit is disabled for this call — this
        method owns the single commit.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if not in Draft status.
            SellerIdentityError if the seller cannot be named (F52).
        """
        from src.services.document_service import DocumentService

        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[
                selectinload(Invoice.lines),
                selectinload(Invoice.contact),
            ],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "sent")

        now = datetime.now(timezone.utc)
        invoice.status = "sent"
        invoice.sent_at = now
        invoice.updated_at = now

        # Generate reference if not already set
        if invoice.reference is None:
            invoice.reference = await InvoiceService._generate_inv_reference(
                db, invoice.issue_date
            )

        # ── Render and keep the copy that was sent (F53) ─────────────
        # Everything below commits once: status + reference + document.
        try:
            pdf_bytes = await InvoiceService.generate_pdf(db, invoice)
            await DocumentService.store_document(
                db,
                pdf_bytes,
                f"invoice-{invoice.reference}.pdf",
                "application/pdf",
                invoice_id=invoice.id,
                commit=False,
            )
        except Exception:
            # An invoice is not "sent" unless its document exists.
            await db.rollback()
            raise

        await db.commit()
        await db.refresh(invoice)

        # ── Post journal entries to the General Ledger ──────────────
        await InvoiceService._post_invoice_to_gl(db, invoice)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Get invoice by ID
    # ------------------------------------------------------------------

    @staticmethod
    async def get_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> Optional[InvoiceResponse]:
        """Return a single invoice with its lines, or None if not found."""
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            return None
        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # List invoices
    # ------------------------------------------------------------------

    @staticmethod
    async def list_invoices(
        db: AsyncSession,
        *,
        status: Optional[str] = None,
        contact_id: Optional[uuid.UUID] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[InvoiceResponse], int]:
        """List invoices with optional filters. Returns (items, total_count)."""
        stmt = select(Invoice).options(selectinload(Invoice.lines))

        if status:
            stmt = stmt.where(Invoice.status == status)
        if contact_id:
            stmt = stmt.where(Invoice.contact_id == contact_id)
        if date_from:
            stmt = stmt.where(Invoice.issue_date >= date_from)
        if date_to:
            stmt = stmt.where(Invoice.issue_date <= date_to)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(Invoice.created_at.desc()).offset(offset).limit(limit)
        result = await db.execute(stmt)
        invoices = list(result.scalars().all())

        return [_invoice_to_response(i) for i in invoices], total

    # ------------------------------------------------------------------
    # Mark as viewed (Sent → Viewed)
    # ------------------------------------------------------------------

    @staticmethod
    async def mark_as_viewed(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Mark invoice as viewed by customer: Sent → Viewed.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if not in Sent status.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "sent":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "viewed")

        invoice.status = "viewed"
        invoice.viewed_at = datetime.now(timezone.utc)
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Mark as paid (Sent/Viewed/Overdue → Paid)
    # ------------------------------------------------------------------

    @staticmethod
    async def mark_as_paid(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Mark invoice as paid: Sent/Viewed/Overdue → Paid.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if status cannot transition to paid.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        allowed = {"sent", "viewed", "overdue"}
        if invoice.status not in allowed:
            raise InvoiceLifecycleError(invoice_id, invoice.status, "paid")

        invoice.status = "paid"
        invoice.paid_at = datetime.now(timezone.utc)
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        # Update contact AR balance
        await InvoiceService._update_contact_balance(db, invoice.contact_id)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Cancel invoice (Draft → Cancelled)
    # ------------------------------------------------------------------

    @staticmethod
    async def cancel_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Cancel a draft invoice: Draft → Cancelled.

        Only draft invoices can be cancelled directly.
        Sent invoices require a credit note instead.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if not in Draft status.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "cancelled")

        invoice.status = "cancelled"
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Check overdue
    # ------------------------------------------------------------------

    @staticmethod
    async def check_overdue(
        db: AsyncSession,
    ) -> list[InvoiceResponse]:
        """Auto-detect and mark overdue invoices.

        Finds invoices where due_date < today and status is sent/viewed
        (not yet paid or cancelled), and transitions them to 'overdue'.
        Returns the list of newly overdue invoices.
        """
        today = date.today()

        stmt = (
            select(Invoice)
            .options(selectinload(Invoice.lines))
            .where(
                Invoice.due_date < today,
                Invoice.status.in_(["sent", "viewed"]),
            )
        )
        result = await db.execute(stmt)
        overdue = list(result.scalars().all())

        now = datetime.now(timezone.utc)
        for invoice in overdue:
            invoice.status = "overdue"
            invoice.updated_at = now

        if overdue:
            await db.commit()

        return [_invoice_to_response(i) for i in overdue]

    # ------------------------------------------------------------------
    # Create credit note
    # ------------------------------------------------------------------

    @staticmethod
    async def create_credit_note(
        db: AsyncSession,
        invoice_id: uuid.UUID,
        reason: Optional[str] = None,
        lines: Optional[list[InvoiceLineCreate]] = None,
    ) -> CreditNoteResponse:
        """Create a credit note for an invoice and mark the original as cancelled.

        The credit note total is the negative of the original invoice total
        (or calculated from provided lines). Only sent/viewed/paid/overdue
        invoices can be credited (not draft or already cancelled).

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if invoice cannot be credited.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status in ("draft", "cancelled"):
            raise InvoiceLifecycleError(
                invoice_id, invoice.status, "credit-credited"
            )

        # Calculate credit note total (negative)
        if lines:
            # Compute from provided lines (all negative)
            cn_total = 0
            for line_data in lines:
                _, line_total = _calculate_vat(
                    line_data.unit_price,
                    line_data.quantity,
                    line_data.vat_rate,
                )
                cn_total -= line_total
        else:
            # Default: full reversal of original invoice total
            cn_total = -invoice.total

        reference = await InvoiceService._generate_cn_reference(db)

        credit_note = CreditNote(
            invoice_id=invoice_id,
            reference=reference,
            contact_id=invoice.contact_id,
            total=cn_total,
            reason=reason,
        )
        db.add(credit_note)

        # Mark original invoice as cancelled
        invoice.status = "cancelled"
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(credit_note)

        # Reverse the invoice's ledger entry (review finding 28)
        await InvoiceService._post_credit_note_to_gl(db, invoice, cn_total)

        # Update contact AR balance
        await InvoiceService._update_contact_balance(db, invoice.contact_id)

        return _credit_note_to_response(credit_note)

    # ------------------------------------------------------------------
    # Render the invoice document
    # ------------------------------------------------------------------

    @staticmethod
    async def render_invoice_html(db: AsyncSession, invoice: Invoice) -> str:
        """Render the invoice template to HTML, naming the real seller (F52).

        Split from :meth:`generate_pdf` so the printed document is testable
        without WeasyPrint. The seller block is resolved from the entity —
        the same entity the GL posting uses. There is no fallback: a missing
        seller identity raises :class:`SellerIdentityError` (422).
        """
        from pathlib import Path

        from jinja2 import Environment, FileSystemLoader

        seller = await InvoiceService._resolve_invoice_seller(db)

        templates_dir = Path(__file__).resolve().parent.parent / "templates"
        env = Environment(loader=FileSystemLoader(str(templates_dir)))
        template = env.get_template("invoice_template.html")

        # Convert monetary amounts for display. The thousands separator is
        # not decoration: an invoice that reads "£12500.00" is the kind of
        # thing a customer misreads, and every accounting system prints the
        # comma.
        def pence_to_pounds(pence: int) -> str:
            return f"{pence / 100:,.2f}"

        # A plain view of the seller: the template prints these attributes
        # directly, with no ``| default(...)`` literals anywhere.
        seller_view = SimpleNamespace(
            name=seller.name,
            address_line1=seller.address_line1,
            address_line2=seller.address_line2,
            city=seller.city,
            postcode=seller.postcode,
            country=seller.country or "United Kingdom",
            company_number=seller.company_number,
            vat_registered=seller.vat_registered,
            vat_number=seller.vat_number,
            email=seller.email,
            phone=seller.phone,
        )

        return template.render(
            invoice=invoice,
            seller=seller_view,
            pence_to_pounds=pence_to_pounds,
            now=datetime.now(timezone.utc),
        )

    @staticmethod
    async def generate_pdf(db: AsyncSession, invoice: Invoice) -> bytes:
        """Render the invoice as PDF bytes (template → WeasyPrint).

        Raises :class:`SellerIdentityError` (422) when the seller identity
        cannot be printed — never a hardcoded company block.
        """
        html = await InvoiceService.render_invoice_html(db, invoice)
        return render_pdf_bytes(html)

    @staticmethod
    async def get_invoice_pdf(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> tuple[bytes, str]:
        """Return ``(bytes, source)`` for the invoice's PDF (F53).

        ``source`` is ``"archived"`` when the stored copy of the document that
        was actually sent exists — that copy always wins, so an edited address
        cannot change a sent invoice. Only a draft that has never been sent is
        rendered on demand (``"rendered"``). A sent invoice with no archived
        copy is refused rather than silently re-rendered into a document that
        is not the one that went out.
        """
        from src.models.document import Document

        invoice = await db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        result = await db.execute(
            select(Document)
            .where(
                Document.invoice_id == invoice_id,
                Document.content.isnot(None),
            )
            .order_by(Document.created_at)
            .limit(1)
        )
        archived = result.scalar_one_or_none()
        if archived is not None and archived.content:
            return archived.content, "archived"

        if invoice.status == "draft":
            return await InvoiceService.generate_pdf(db, invoice), "rendered"

        raise InvoiceServiceError(
            f"invoice {invoice_id} has no archived PDF: it was sent before "
            "the sent copy was kept, so the document that went out cannot be "
            "reproduced. Its archived copy cannot be created retroactively.",
            status_code=409,
            error_type="invoice_pdf_not_archived",
        )

    # ------------------------------------------------------------------
    # Contact balance helper
    # ------------------------------------------------------------------

    @staticmethod
    async def _update_contact_balance(
        db: AsyncSession, contact_id: uuid.UUID
    ) -> None:
        """Recalculate contact AR/AP balances from invoices and credit notes.

        A credited invoice is counted in ``total_invoiced`` (because its
        credit note is subtracted) while a cancelled draft is not — counting
        one and not the other double-subtracted the credit (review finding 28).
        """
        contact = await db.get(Contact, contact_id)
        if contact is None:
            return

        invoices = [
            inv
            for inv in (
                await db.execute(
                    select(Invoice).where(
                        Invoice.contact_id == contact_id,
                        Invoice.status != "draft",
                    )
                )
            ).scalars().all()
            if inv is not None
        ]
        credited_ids = {
            row
            for row in (
                await db.execute(
                    select(CreditNote.invoice_id).where(
                        CreditNote.contact_id == contact_id
                    )
                )
            ).scalars().all()
            if row is not None
        }
        cn_rows = [
            cn
            for cn in (
                await db.execute(
                    select(CreditNote).where(CreditNote.contact_id == contact_id)
                )
            ).scalars().all()
            if cn is not None
        ]

        total_invoiced = sum(
            inv.total
            for inv in invoices
            if inv.status != "cancelled" or inv.id in credited_ids
        )
        total_paid = sum(inv.total for inv in invoices if inv.status == "paid")
        cn_total = sum(cn.total for cn in cn_rows)  # negative or 0

        contact.total_invoiced = total_invoiced + cn_total
        contact.total_paid = total_paid
        contact.total_owing = total_invoiced - total_paid + cn_total

        contact.updated_at = datetime.now(timezone.utc)
        await db.commit()
