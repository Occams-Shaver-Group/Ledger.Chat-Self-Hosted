"""SQLAlchemy models for Invoicing Module 6 — invoices, invoice_lines, credit_notes."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, column_property, mapped_column, relationship

from src.config.database import Base
from src.models.document import Document
# Point 6 — imported (not just referenced by string FK) so ``inventory_items``
# is registered in ``Base.metadata`` whenever an invoice model is loaded: a
# ``create_all`` over the invoice tables must be able to resolve the FK.
from src.models.inventory import InventoryItem  # noqa: F401
from src.models.transaction import Transaction
from src.tenancy.attribution import AttributedMixin
from src.tenancy.scope_enforcement import EntityScoped

VALID_INVOICE_STATUSES = (
    "draft",
    "sent",
    "viewed",
    "partially_paid",
    "paid",
    "overdue",
    "cancelled",
)


class Invoice(AttributedMixin, Base):
    """Sales invoice with status lifecycle and PDF generation support.

    Amounts stored in INTEGER pence. Immutable after Sent status.
    Reference format: INV-YYYY-NNNN (sequential per year).
    """

    __tablename__ = "invoices"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    reference: Mapped[Optional[str]] = mapped_column(
        String(14),
        nullable=True,
        unique=True,
        comment="Invoice reference: INV-YYYY-NNNN (set on send)",
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contacts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="FK to contacts table",
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment=(
            "The journal entry this invoice posts (F55); NULL until the "
            "invoice is approved"
        ),
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment=(
            "The entity this invoice books to (F57); NULL on legacy rows, "
            "resolved from the single active entity"
        ),
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="draft",
        server_default=text("'draft'"),
        comment="Invoice status: draft|sent|viewed|paid|overdue|cancelled",
    )
    issue_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Date the invoice was issued",
    )
    due_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Date payment is due",
    )
    subtotal: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Sum of line totals before VAT (pence)",
    )
    vat_total: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Total VAT amount (pence)",
    )
    total: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Grand total = subtotal + vat_total (pence)",
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="GBP",
        server_default=text("'GBP'"),
        comment="ISO 4217 currency code",
    )
    exchange_rate_e8: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        nullable=True,
        comment=(
            "F64-3: the rate the invoice was approved at, base minor per "
            "document minor × 1e8; NULL = same-currency invoice"
        ),
    )
    notes: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Optional invoice notes / payment instructions",
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the invoice was sent to the customer",
    )
    viewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the customer first viewed the invoice",
    )
    paid_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the invoice was marked as paid",
    )
    # F64-2a — the three fields an EN 16931 e-invoice needs.
    buyer_reference: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        comment="BT-10 buyer reference; required for a Factur-X document",
    )
    payment_means_code: Mapped[Optional[str]] = mapped_column(
        String(3),
        nullable=True,
        comment="BT-81 payment means, UNTIDD 4461 (e.g. '30')",
    )
    vat_exemption_reason: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
        comment="BT-120 exemption reason, required for a VAT category E line",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=datetime.utcnow,
    )

    # Relationships
    lines: Mapped[list["InvoiceLine"]] = relationship(
        "InvoiceLine",
        back_populates="invoice",
        cascade="all, delete-orphan",
        order_by="InvoiceLine.sort_order",
        lazy="selectin",
    )

    credit_notes: Mapped[list["CreditNote"]] = relationship(
        "CreditNote",
        back_populates="invoice",
        lazy="selectin",
    )

    contact: Mapped["Contact"] = relationship(  # noqa: F821
        "Contact",
        foreign_keys=[contact_id],
        lazy="selectin",
    )

    # F55 — the invoice's journal entry. Not eager: the status is exposed as
    # a column property below, and a caller that wants the rows can load it.
    transaction: Mapped[Optional["Transaction"]] = relationship(
        "Transaction",
        foreign_keys=[transaction_id],
        lazy="select",
    )

    __table_args__ = (
        CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_INVOICE_STATUSES)}])",
            name="ck_invoices_status",
        ),
        CheckConstraint("subtotal >= 0", name="ck_invoices_subtotal_non_negative"),
        CheckConstraint("vat_total >= 0", name="ck_invoices_vat_total_non_negative"),
        CheckConstraint("total >= 0", name="ck_invoices_total_non_negative"),
        CheckConstraint("due_date >= issue_date", name="ck_invoices_due_date"),
        Index("ix_invoices_contact_id", "contact_id"),
        Index("ix_invoices_status", "status"),
        Index("ix_invoices_issue_date", "issue_date"),
        Index("ix_invoices_due_date", "due_date"),
        Index("ix_invoices_reference", "reference", unique=True),
    )

    def __repr__(self) -> str:
        return (
            f"<Invoice(id={self.id}, reference={self.reference!r}, "
            f"status={self.status!r}, total={self.total})>"
        )


# F53 — the archived copy of the invoice as it was sent. There is no
# ``invoices.pdf_document_id`` column: the link lives on the document
# (``documents.invoice_id``) and this read-only property exposes it, so every
# InvoiceResponse says which archived copy belongs to the invoice (None until
# it has been sent). One indexed correlated lookup, no N+1.
Invoice.pdf_document_id = column_property(
    select(Document.id)
    .where(Document.invoice_id == Invoice.id)
    .order_by(Document.created_at)
    .limit(1)
    .correlate_except(Document)
    .scalar_subquery()
)


# F55 — "posted" ⇔ approved. The linked transaction's own status is the truth,
# so there is no invoice status to keep in sync and an approval granted later
# by a second user needs no hook. One correlated lookup, no N+1.
Invoice.transaction_status = column_property(
    select(Transaction.status)
    .where(Transaction.id == Invoice.transaction_id)
    .correlate_except(Transaction)
    .scalar_subquery()
)


class InvoiceLine(EntityScoped, Base):
    """Line item on an invoice."""

    __tablename__ = "invoice_lines"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    description: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        comment="Description of the line item",
    )
    quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="Quantity (whole units)",
    )
    unit_price: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Unit price in pence",
    )
    vat_rate: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        comment=(
            "Rate label: a percentage ('20%', '8.25%') or 'exempt'; for a "
            "US line, the tax_jurisdiction row's own label"
        ),
    )
    vat_rate_bp: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment="The parsed rate in basis points (F63-4); NULL on pre-038 rows",
    )
    tax_jurisdiction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tax_jurisdictions.id", ondelete="RESTRICT"),
        nullable=True,
        comment=(
            "The sales-tax nexus row this line was taxed under (F63-4); "
            "NULL for a VAT or untaxed line"
        ),
    )
    reverse_charge: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="VAT reverse charge: the recipient accounts for the tax (F63-4)",
    )
    vat_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="VAT amount for this line (pence)",
    )
    line_total: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Line total = quantity * unit_price + vat_amount (pence)",
    )
    revenue_account_code: Mapped[Optional[str]] = mapped_column(
        String(10),
        nullable=True,
        comment=(
            "Revenue account this line credits (F57); NULL falls back to "
            "4000 in the posting builder"
        ),
    )
    inventory_item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inventory_items.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment=(
            "The stocked item this line sells (point 6); NULL = a service "
            "line with no stock behind it"
        ),
    )
    cost_pence: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment=(
            "Cost of goods for this line (point 6), computed at draft "
            "creation from the item's weighted average; NULL = not a "
            "stocked line"
        ),
    )
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )

    # Relationships
    invoice: Mapped["Invoice"] = relationship(
        "Invoice",
        back_populates="lines",
    )
    # F63-4c — the registration row behind ``tax_jurisdiction_id``, so the
    # response can name its STATE without a query per line and without the
    # sync response mapper triggering a lazy load (selectin, like
    # ``Invoice.contact``).
    tax_jurisdiction: Mapped[Optional["TaxJurisdiction"]] = relationship(  # noqa: F821
        "TaxJurisdiction",
        lazy="selectin",
    )

    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_invoice_lines_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="ck_invoice_lines_unit_price_non_negative"),
        CheckConstraint("vat_amount >= 0", name="ck_invoice_lines_vat_amount_non_negative"),
        CheckConstraint("line_total >= 0", name="ck_invoice_lines_line_total_non_negative"),
        CheckConstraint(
            "cost_pence IS NULL OR cost_pence >= 0",
            name="ck_invoice_lines_cost_non_negative",
        ),
        Index("ix_invoice_lines_invoice_id", "invoice_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<InvoiceLine(id={self.id}, invoice_id={self.invoice_id}, "
            f"description={self.description!r}, line_total={self.line_total})>"
        )


class CreditNote(EntityScoped, AttributedMixin, Base):
    """Credit note offsetting an invoice (negative total)."""

    __tablename__ = "credit_notes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="FK to original invoice",
    )
    reference: Mapped[Optional[str]] = mapped_column(
        String(14),
        nullable=True,
        unique=True,
        comment="Credit note reference: CN-YYYY-NNNN",
    )
    contact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contacts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="FK to contacts table",
    )
    total: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Credit note total in pence (negative value)",
    )
    reason: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Reason for issuing credit note",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    # Relationships
    invoice: Mapped["Invoice"] = relationship(
        "Invoice",
        back_populates="credit_notes",
    )
    # Point 7 — the invoice lines this note returns and how many of each. Not
    # eager: a report that walks ``Invoice.credit_notes`` needs the totals,
    # not every returned unit, and the create path holds its rows in hand.
    lines: Mapped[list["CreditNoteLine"]] = relationship(
        "CreditNoteLine",
        back_populates="credit_note",
        cascade="all, delete-orphan",
        order_by="CreditNoteLine.created_at",
    )

    __table_args__ = (
        CheckConstraint("total < 0", name="ck_credit_notes_total_negative"),
        Index("ix_credit_notes_invoice_id", "invoice_id"),
        Index("ix_credit_notes_contact_id", "contact_id"),
        Index("ix_credit_notes_reference", "reference", unique=True),
    )

    def __repr__(self) -> str:
        return (
            f"<CreditNote(id={self.id}, reference={self.reference!r}, "
            f"invoice_id={self.invoice_id}, total={self.total})>"
        )


class CreditNoteLine(Base):
    """Point 7 — one returned invoice line on a credit note.

    WHY THIS EXISTS
    ---------------
    A credit note total alone cannot say WHICH units came back: it can only
    reverse value in proportion. A line here names the invoice line and the
    quantity returned, so the revenue, the VAT, the exact stored cost and the
    stock movement are all facts instead of a pro-rata guess.

    The row stores the RESOLVED document figures (``net_pence``,
    ``vat_pence``, ``vat_rate``), not a reference to be re-derived: a credit
    note is its own document, and the rate it printed must not drift when the
    invoice is later edited. ``cost_pence`` is the exact cost of the returned
    units — the stored line cost, never the item's current average.

    An ``invoice_line_id`` is optional: a goodwill line (a discount, a
    gesture) credits revenue and VAT but returns no stock and names no
    invoice line. ``item_id`` is likewise NULL for a service line.

    WHY THE TABLE IS NOT ENTITY-SCOPED
    ----------------------------------
    It belongs to a credit note, which is already scoped; the line has no
    life of its own to scope, exactly as ``invoice_lines`` was before T3b.
    """

    __tablename__ = "credit_note_lines"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    credit_note_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("credit_notes.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="The credit note this line belongs to",
    )
    invoice_line_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoice_lines.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
        comment=(
            "The invoice line being returned (point 7); NULL = a goodwill "
            "line that credits value but names no invoice line"
        ),
    )
    item_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inventory_items.id", ondelete="RESTRICT"),
        nullable=True,
        comment="The stocked item returned; NULL = a service or goodwill line",
    )
    description: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        comment="Description printed on the credit note",
    )
    quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Whole units credited by this line",
    )
    unit_price: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Unit price in document minor units",
    )
    vat_rate: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        comment="Rate label as printed ('20%', 'exempt', a US row's label)",
    )
    net_pence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="quantity × unit_price (document minor units)",
    )
    vat_pence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Tax for this line (document minor units, floored like a sale)",
    )
    cost_pence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Exact stored cost of the returned units; 0 = no stock returned",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    # Relationships
    credit_note: Mapped["CreditNote"] = relationship(
        "CreditNote",
        back_populates="lines",
    )

    __table_args__ = (
        CheckConstraint(
            "quantity > 0", name="ck_credit_note_lines_quantity_positive"
        ),
        CheckConstraint(
            "unit_price >= 0",
            name="ck_credit_note_lines_unit_price_non_negative",
        ),
        CheckConstraint(
            "net_pence >= 0", name="ck_credit_note_lines_net_non_negative"
        ),
        CheckConstraint(
            "vat_pence >= 0", name="ck_credit_note_lines_vat_non_negative"
        ),
        CheckConstraint(
            "cost_pence >= 0", name="ck_credit_note_lines_cost_non_negative"
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<CreditNoteLine(id={self.id}, credit_note_id={self.credit_note_id}, "
            f"invoice_line_id={self.invoice_line_id}, quantity={self.quantity})>"
        )


class InvoiceSettlement(Base):
    """F64-3b — one receipt's allocation against an invoice.

    The ledger did not have the allocation: which receipt cleared which
    invoice, how much of the DOCUMENT it settled, for how much base cash, and
    the realised exchange difference between that cash and the base AR the
    receipt clears. An invoice may be settled by more than one receipt (a
    deposit, then the balance), so ``invoice_id`` is indexed rather than
    unique; the receipt journal itself is still unique — one cash movement
    can only be allocated once.
    """

    __tablename__ = "invoice_settlements"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        comment="The invoice this receipt clears",
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The base-currency receipt journal that moved the cash",
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="SET NULL"),
        nullable=True,
        comment="Owning entity; NULL = legacy/global scope",
    )
    amount_document: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Document minor units this receipt settles",
    )
    amount_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Base minor units actually received (the bank's fact)",
    )
    ar_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Base AR this receipt clears (the journal's share)",
    )
    fx_difference: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="amount_base − ar_base; >0 gain, <0 loss",
    )
    settled_on: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Date the cash moved",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint(
            "transaction_id", name="uq_invoice_settlements_transaction_id"
        ),
        Index("ix_invoice_settlements_invoice_id", "invoice_id"),
        Index("ix_invoice_settlements_entity_id", "entity_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<InvoiceSettlement(id={self.id}, invoice_id={self.invoice_id}, "
            f"amount_base={self.amount_base}, fx_difference={self.fx_difference})>"
        )
