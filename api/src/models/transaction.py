"""SQLAlchemy models for Transaction, Posting, and VATLine — Core General Ledger Module 2."""

from __future__ import annotations

import uuid
from datetime import datetime, date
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
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.config.database import Base
from src.tenancy.attribution import AttributedMixin
from src.tenancy.scope_enforcement import EntityScoped

VALID_STATUSES = ("draft", "posted", "reversed")
VALID_VAT_RATES = ("20%", "5%", "0%", "exempt")
VALID_VAT_TYPES = ("input", "output")


class Transaction(AttributedMixin, Base):
    """A double-entry journal entry with 2+ postings.

    Created in Draft status.  Must be validated and posted before it
    appears in the General Ledger.  A multi-asset entry is balanced per
    asset, and its ``total_amount`` is the debit side of the transaction's
    nominal asset (``base_currency or currency``), never a cross-asset sum.
    """

    __tablename__ = "transactions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Owning accounting entity; NULL = legacy/global scope",
    )
    reference: Mapped[Optional[str]] = mapped_column(
        String(14),
        unique=True,
        nullable=True,
        comment="JE-YYYY-NNNN format, assigned on posting",
    )
    description: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Human-readable transaction description",
    )
    contact_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        comment="Optional FK to contacts (Module 6)",
    )
    document_reference: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment=(
            "The supplier's own invoice number, as extracted (F48); NULL "
            "when no number was read. Never the JE reference — that stays "
            "on 'reference', assigned at posting."
        ),
    )
    counterparty_required: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment=(
            "True when the entry was captured as a purchase or a sale that "
            "named no counterparty: it may not post until one is recorded "
            "(F46). Journals leave it false and need none."
        ),
    )
    total_amount: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment=(
            "Total transaction amount in minor units (signed: positive=net "
            "debit). Multi-asset entries: the debit side of base_currency or "
            "currency only — never a sum across assets."
        ),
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
            "F64-3: base minor per document minor × 1e8; NULL = the journal "
            "is in the entity's own currency (postings are base either way)"
        ),
    )
    base_currency: Mapped[Optional[str]] = mapped_column(
        String(3),
        nullable=True,
        comment=(
            "F64-3: the entity's currency when the journal was created "
            "(snapshot; NULL = legacy pre-FX row)"
        ),
    )
    mirror_hub_account_code: Mapped[Optional[str]] = mapped_column(
        String(10),
        nullable=True,
        comment=(
            "F3: the account code the entry's money actually moved through. "
            "The Formance mirror posts every other leg against it, one "
            "posting per leg, instead of pairing debits and credits "
            "greedily. NULL = greedy pairing (every pre-F3 row)."
        ),
    )
    status: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="draft",
        server_default=text("'draft'"),
        comment="Transaction lifecycle: draft | posted | reversed",
    )
    effective_date: Mapped[Optional[date]] = mapped_column(
        Date,
        nullable=True,
        comment="Business date this transaction relates to",
    )
    idempotency_key: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        unique=True,
        nullable=True,
        comment="Client-supplied UUID for safe retry",
    )
    recorded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        server_default=text("now()"),
        comment="When the transaction was posted (set at posting time)",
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
    postings: Mapped[list["Posting"]] = relationship(
        "Posting",
        back_populates="transaction",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    __table_args__ = (
        CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_STATUSES)}])",
            name="ck_transactions_status",
        ),
        Index("ix_transactions_reference", "reference", unique=True),
        Index("ix_transactions_idempotency_key", "idempotency_key", unique=True),
        Index("ix_transactions_status", "status"),
        Index("ix_transactions_effective_date", "effective_date"),
        Index("ix_transactions_contact_id", "contact_id"),
        Index(
            "ix_transactions_contact_document_reference",
            "contact_id",
            "document_reference",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<Transaction(id={self.id}, reference={self.reference!r}, "
            f"status={self.status!r})>"
        )


class Posting(EntityScoped, AttributedMixin, Base):
    """A single leg of a double-entry transaction.

    Each posting must have exactly one of debit_amount or credit_amount > 0.
    Enforced at both the application and database level.
    """

    __tablename__ = "postings"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    asset: Mapped[Optional[str]] = mapped_column(
        String(20),
        nullable=True,
        comment=(
            "Per-leg Formance asset as '<CODE>/<precision>' (GBP/2, JPY/0, "
            "BTC/8); NULL = derive '<currency>/2' from the transaction "
            "(every pre-multi-asset row). One account holds one asset per "
            "transaction."
        ),
    )
    debit_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Debit amount in pence (always >= 0)",
    )
    credit_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Credit amount in pence (always >= 0)",
    )
    description: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Line-level narrative",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    # Relationships
    transaction: Mapped["Transaction"] = relationship(
        "Transaction",
        back_populates="postings",
    )
    account: Mapped["Account"] = relationship(
        "Account",
        lazy="selectin",
    )
    vat_lines: Mapped[list["VATLine"]] = relationship(
        "VATLine",
        back_populates="posting",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    __table_args__ = (
        CheckConstraint("debit_amount >= 0", name="ck_postings_debit_non_negative"),
        CheckConstraint("credit_amount >= 0", name="ck_postings_credit_non_negative"),
        CheckConstraint(
            "(debit_amount > 0 AND credit_amount = 0) OR (debit_amount = 0 AND credit_amount > 0)",
            name="ck_postings_exactly_one_non_zero",
        ),
        Index("ix_postings_transaction_id", "transaction_id"),
        Index("ix_postings_account_id", "account_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<Posting(id={self.id}, account_id={self.account_id}, "
            f"dr={self.debit_amount}, cr={self.credit_amount})>"
        )


class VATLine(EntityScoped, Base):
    """VAT breakdown for a single posting line.

    Captures the VAT rate, gross/net/VAT amounts, and direction (input/output).
    """

    __tablename__ = "vat_lines"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    posting_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("postings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    vat_rate: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        comment="VAT rate: 20%, 5%, 0%, or exempt",
    )
    vat_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="VAT amount in pence",
    )
    net_amount: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Net (pre-VAT) amount in pence",
    )
    vat_type: Mapped[str] = mapped_column(
        String(6),
        nullable=False,
        comment="VAT direction: input (purchase) or output (sale)",
    )

    # Relationships
    posting: Mapped["Posting"] = relationship(
        "Posting",
        back_populates="vat_lines",
    )

    __table_args__ = (
        CheckConstraint(
            r"vat_rate ~ '^[0-9]+(\.[0-9]{1,2})?%$' OR vat_rate = 'exempt'",
            name="ck_vat_lines_rate",
        ),
        CheckConstraint(
            f"vat_type = ANY(ARRAY[{', '.join(repr(v) for v in VALID_VAT_TYPES)}])",
            name="ck_vat_lines_type",
        ),
        Index("ix_vat_lines_posting_id", "posting_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<VATLine(id={self.id}, rate={self.vat_rate!r}, "
            f"vat={self.vat_amount}, net={self.net_amount}, type={self.vat_type!r})>"
        )
