"""SQLAlchemy models for the Mode A cutover — batches and opening items.

Contract F-MA-01 (``docs/loop/mode-a-cutover/CONTRACT-F-MA-01.md``).

A ``MigrationBatch`` is one cutover: a single entity, a single source
platform and the equity clearing account every opening journal posts
against.  An ``OpeningItem`` is one open sub-ledger fact carried across the
cutover — an unpaid AR invoice, an AP bill, an uncleared bank line — with the
base-currency journal that introduced it.

Opening items never post Revenue or VAT: the only legs are AR/AP control,
the clearing account and the bank account.  ``migration_batches`` and
``opening_items`` are additive tables; no existing row changes meaning.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.config.database import Base

VALID_BATCH_STATUSES = ("staged", "posted", "reversed", "failed")
VALID_OPENING_ITEM_KINDS = (
    "ar_invoice",
    "ar_credit",
    "ap_bill",
    "ap_credit",
    "bank_withdrawal",
    "bank_deposit",
)
VALID_OPENING_ITEM_STATUSES = ("open", "settled", "void")
VALID_TAX_BASES = ("accrual", "cash")

AR_AP_KINDS = frozenset(
    {"ar_invoice", "ar_credit", "ap_bill", "ap_credit"}
)
BANK_KINDS = frozenset({"bank_withdrawal", "bank_deposit"})

#: The control accounts every opening journal is built from.
AR_CONTROL_CODE = "1100"
AP_CONTROL_CODE = "2000"
DEFAULT_CLEARING_CODE = "3200"


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Render the repo's ``column = ANY(ARRAY[...])`` check-constraint form."""
    return f"{column} = ANY(ARRAY[{', '.join(repr(value) for value in values)}])"


class MigrationBatch(Base):
    """One Mode A cutover run for a single accounting entity.

    Created ``staged``; F-MA-03 owns the atomic commit that turns it
    ``posted`` or ``failed``.  The batch carries the entity's clearing
    account, so every opening item's journal balances through the same
    equity account and the post-cutover clearing total can be proved.
    """

    __tablename__ = "migration_batches"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The single entity this cutover belongs to",
    )
    status: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="staged",
        server_default=text("'staged'"),
        comment="Batch lifecycle: staged | posted | reversed | failed",
    )
    source_platform: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        comment="Source accounting platform (e.g. sage, xero)",
    )
    cutover_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Date the opening balances are struck",
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        comment="Entity base currency for every opening journal",
    )
    tax_basis: Mapped[Optional[str]] = mapped_column(
        String(10),
        nullable=True,
        comment="accrual | cash; inherited by AR/AP items when not given",
    )
    manifest_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 of the source manifest this batch was built from",
    )
    freeze_proof_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 proving the source was frozen before extraction",
    )
    approval_name: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        comment="Who approved the cutover (F-MA-03)",
    )
    approval_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the cutover was approved (F-MA-03)",
    )
    approval_scope: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="What the approval covered (F-MA-03)",
    )
    approval_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 of the approval evidence (F-MA-03)",
    )
    approval_payload_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment=(
            "SHA-256 of the exact cutover payload the approver signed; "
            "commit must present the same numbers"
        ),
    )
    approval_approver_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        comment=(
            "Authenticated user who approved the cutover; must differ from "
            "the committer (Kolega MIG-2 four-eyes gate)"
        ),
    )
    clearing_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Equity clearing account every opening journal balances through",
    )
    counts: Mapped[Optional[dict]] = mapped_column(
        JSON,
        nullable=True,
        comment="Optional per-kind item counts recorded with the batch",
    )
    posted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the batch's single atomic commit succeeded (F-MA-03)",
    )
    reversed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the batch was rolled back (F-MA-03)",
    )
    rollback_reason: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Why the batch was rolled back (F-MA-03)",
    )
    reversed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment=(
            "Authenticated user who reversed the batch; NULL only for rows "
            "reversed before the audit column existed"
        ),
    )
    idempotency_key: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        unique=True,
        comment="Client-supplied UUID making a batch creation safe to retry",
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
        onupdate=datetime.now(timezone.utc),
    )

    # Relationships
    items: Mapped[list["OpeningItem"]] = relationship(
        "OpeningItem",
        back_populates="batch",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    __table_args__ = (
        CheckConstraint(
            _in_clause("status", VALID_BATCH_STATUSES),
            name="ck_migration_batches_status",
        ),
        CheckConstraint(
            "tax_basis IS NULL OR " + _in_clause("tax_basis", VALID_TAX_BASES),
            name="ck_migration_batches_tax_basis",
        ),
        Index(
            "ix_migration_batches_entity_id",
            "entity_id",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<MigrationBatch(id={self.id}, entity_id={self.entity_id}, "
            f"status={self.status!r}, source={self.source_platform!r})>"
        )


class OpeningItem(Base):
    """One open AR/AP/bank fact carried across a cutover.

    ``amount_minor`` is the source document's gross in ``currency``;
    ``base_amount_minor`` is the base-currency gross actually posted, and
    ``outstanding_minor`` starts equal to it.  ``transaction_id`` links the
    posted two-leg journal that introduced the item.
    """

    __tablename__ = "opening_items"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity (one entity per batch)",
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("migration_batches.id", ondelete="CASCADE"),
        nullable=False,
        comment="The cutover batch this item belongs to",
    )
    kind: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="ar_invoice | ar_credit | ap_bill | ap_credit | "
        "bank_withdrawal | bank_deposit",
    )
    source_system: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        comment="Source ledger that supplied this item",
    )
    external_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        comment="The item's identifier in the source system",
    )
    contact_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contacts.id", ondelete="RESTRICT"),
        nullable=True,
        comment="Customer or supplier for AR/AP items",
    )
    document_reference: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="The source invoice or bill number",
    )
    issue_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Document / value date; also the journal effective date",
    )
    due_date: Mapped[Optional[date]] = mapped_column(
        Date,
        nullable=True,
        comment="AR/AP due date (ageing key)",
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        comment="ISO 4217 code of the source document",
    )
    exchange_rate_e8: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        nullable=True,
        comment="Base minor per document minor × 1e8; NULL when not foreign",
    )
    amount_minor: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Gross document amount in document currency (pence)",
    )
    base_amount_minor: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Gross amount posted in the entity's base currency (pence)",
    )
    outstanding_minor: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Still-open base amount (pence)",
    )
    tax_code: Mapped[Optional[str]] = mapped_column(
        String(32),
        nullable=True,
        comment="Source tax code; recorded, never posted",
    )
    tax_amount_minor: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment="VAT included in the gross (pence); recorded, never posted",
    )
    tax_basis: Mapped[Optional[str]] = mapped_column(
        String(10),
        nullable=True,
        comment="accrual | cash for this item",
    )
    bank_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        nullable=True,
        comment="Bank account for bank_withdrawal / bank_deposit items",
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        comment="The posted opening journal (clearing ↔ AR/AP/bank)",
    )
    status: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="open",
        server_default=text("'open'"),
        comment="Item lifecycle: open | settled | void",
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
        onupdate=datetime.now(timezone.utc),
    )

    # Relationships
    batch: Mapped["MigrationBatch"] = relationship(
        "MigrationBatch",
        back_populates="items",
    )

    __table_args__ = (
        # One *live* item per source key: a rollback voids the batch's items,
        # and the same source document may then be carried again. An open or
        # settled duplicate is still refused by the index, and the service
        # checks it first so callers get the typed ``duplicate`` refusal.
        Index(
            "uq_opening_items_entity_source_external_active",
            "entity_id",
            "source_system",
            "external_id",
            unique=True,
            postgresql_where=text("status <> 'void'"),
        ),
        CheckConstraint(
            _in_clause("kind", VALID_OPENING_ITEM_KINDS),
            name="ck_opening_items_kind",
        ),
        CheckConstraint(
            _in_clause("status", VALID_OPENING_ITEM_STATUSES),
            name="ck_opening_items_status",
        ),
        CheckConstraint(
            "tax_basis IS NULL OR " + _in_clause("tax_basis", VALID_TAX_BASES),
            name="ck_opening_items_tax_basis",
        ),
        CheckConstraint(
            "amount_minor > 0",
            name="ck_opening_items_amount_positive",
        ),
        CheckConstraint(
            "base_amount_minor > 0",
            name="ck_opening_items_base_amount_positive",
        ),
        CheckConstraint(
            "outstanding_minor >= 0",
            name="ck_opening_items_outstanding_non_negative",
        ),
        CheckConstraint(
            "tax_amount_minor IS NULL OR tax_amount_minor >= 0",
            name="ck_opening_items_tax_amount_non_negative",
        ),
        Index(
            "ix_opening_items_entity_kind_due_date",
            "entity_id",
            "kind",
            "due_date",
        ),
        Index(
            "ix_opening_items_entity_contact_id",
            "entity_id",
            "contact_id",
        ),
        Index("ix_opening_items_batch_id", "batch_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<OpeningItem(id={self.id}, kind={self.kind!r}, "
            f"external_id={self.external_id!r}, "
            f"outstanding={self.outstanding_minor})>"
        )


class OpeningItemSettlement(Base):
    """One receipt/payment that clears part or all of an opening item.

    An opening item's ``outstanding_minor`` is a base-currency fact.  A
    settlement is the cash movement against it: a balanced journal posted
    through ``TransactionService`` — bank against the item's own control
    account — plus this row recording how much of the item it cleared.

    ``transaction_id`` is unique: one journal settles one item exactly once,
    so a retried request can find and return the settlement it already
    posted instead of posting and decrementing a second time.  The
    ``(opening_item_id, settled_on)`` index supports the item's settlement
    history without scanning the table.

    There is no FX here: the request's amount is already base pence because
    ``outstanding_minor`` is base.  A foreign-currency cash movement is the
    ordinary FX posting path's problem, not a translation invented here.
    """

    __tablename__ = "opening_item_settlements"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity (the opening item's entity)",
    )
    opening_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("opening_items.id", ondelete="CASCADE"),
        nullable=False,
        comment="The opening item this cash movement clears",
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The balanced journal that moved the cash",
    )
    amount_minor: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Base-currency cash settled by this journal (pence)",
    )
    settled_on: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Date the cash moved (the settlement date)",
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment=(
            "Authenticated user who recorded the settlement; NULL only if "
            "the user row is later deleted"
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint(
            "transaction_id",
            name="uq_opening_item_settlements_transaction_id",
        ),
        CheckConstraint(
            "amount_minor > 0",
            name="ck_opening_item_settlements_amount_positive",
        ),
        Index(
            "ix_opening_item_settlements_item_settled_on",
            "opening_item_id",
            "settled_on",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<OpeningItemSettlement(id={self.id}, "
            f"opening_item_id={self.opening_item_id}, "
            f"amount={self.amount_minor})>"
        )
