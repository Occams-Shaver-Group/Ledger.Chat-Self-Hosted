"""SQLAlchemy model for Entity — accounting entity / company setup (Contract F11)."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    CHAR,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


# Legal types are per jurisdiction now (F63-3): the profile table in
# ``services/jurisdiction_profiles.py`` owns the lists, and the database CHECK
# that used to pin the six UK values is gone (migration 037) so a US or EU
# legal form can be stored at all.
VALID_FRAMEWORKS = ("uk-gaap", "ifrs", "us-gaap")
VALID_VAT_SCHEMES = ("standard", "cash", "flat_rate")
VALID_SETUP_STATES = ("none", "in_progress", "complete")
# F63 — where and how the entity is taxed. ``country`` stays the free-text
# postal country printed on documents; these three are the scoping facts.
VALID_TAX_SYSTEMS = ("vat", "sales_tax", "none")
VALID_ACCOUNTING_BASES = ("accrual", "cash")


class Entity(Base):
    """An accounting entity (company) owning a ledger, COA and bank accounts.

    ``ledger_name`` defaults to ``entity-<uuid4hex[:8]>`` — derived from the
    entity's own id, assigned by :class:`src.services.entity_service.EntityService`
    at creation time.
    """

    __tablename__ = "entities"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Entity (company) name",
    )
    legal_type: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="limited_company",
        server_default=text("'limited_company'"),
        comment="Legal form as validated by the entity's jurisdiction profile",
    )
    framework: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="uk-gaap",
        server_default=text("'uk-gaap'"),
        comment="Reporting framework: uk-gaap|ifrs|us-gaap",
    )
    fiscal_year_start: Mapped[str] = mapped_column(
        String(5),
        nullable=False,
        default="04-06",
        server_default=text("'04-06'"),
        comment="Fiscal year start as MM-DD",
    )
    accounting_reference_date: Mapped[Optional[date]] = mapped_column(
        Date,
        nullable=True,
        comment=(
            "Reference date anchoring year-end accounting periods "
            "(e.g. incorporation or first period date)"
        ),
    )
    vat_registered: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="Whether the entity is VAT registered",
    )
    vat_number: Mapped[Optional[str]] = mapped_column(
        String(20),
        nullable=True,
        comment="VAT registration number",
    )
    vat_scheme: Mapped[Optional[str]] = mapped_column(
        String(10),
        nullable=True,
        comment="VAT scheme: standard|cash|flat_rate",
    )
    # ---- Seller identity printed on documents (F52) -------------------
    # One home for the seller: the entity. Name and VAT number already live
    # here; the postal identity a legal document must print did not.
    address_line1: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        comment="Seller address line 1 (printed on invoices)",
    )
    address_line2: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        comment="Seller address line 2",
    )
    city: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        comment="Seller city / post town",
    )
    postcode: Mapped[Optional[str]] = mapped_column(
        String(20),
        nullable=True,
        comment="Seller postcode",
    )
    country: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="United Kingdom",
        server_default=text("'United Kingdom'"),
        comment="Seller country",
    )
    company_number: Mapped[Optional[str]] = mapped_column(
        String(20),
        nullable=True,
        comment="Companies House registration number",
    )
    email: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        comment="Seller contact email printed on invoices",
    )
    phone: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        comment="Seller contact phone printed on invoices",
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="GBP",
        server_default=text("'GBP'"),
        comment="ISO 4217 currency code",
    )
    # ---- Jurisdiction and tax system (F63) ----------------------------
    # A UK company that never sets these behaves exactly as before: GB / vat
    # / accrual are the defaults on both the model and the database.
    jurisdiction: Mapped[str] = mapped_column(
        CHAR(2),
        nullable=False,
        default="GB",
        server_default=text("'GB'"),
        comment="ISO 3166-1 alpha-2 country code",
    )
    tax_system: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="vat",
        server_default=text("'vat'"),
        comment="Tax system: vat|sales_tax|none",
    )
    accounting_basis: Mapped[str] = mapped_column(
        String(8),
        nullable=False,
        default="accrual",
        server_default=text("'accrual'"),
        comment="Accounting basis: accrual|cash",
    )
    ledger_name: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Formance ledger name (default entity-<uuid4hex[:8]>)",
    )
    setup_state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="none",
        server_default=text("'none'"),
        comment="Setup lifecycle state: none|in_progress|complete",
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        comment="FK to users.id — the admin owner",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        comment="Soft-delete flag",
    )
    migration_mode: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="Cutover mode: bypass posting gates during a Mode A migration",
    )
    inventory_unmanaged: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment=(
            "D8: migrated stock entity whose COGS is not calculated; "
            "P&L carries a visible caveat"
        ),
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

    __table_args__ = (
        CheckConstraint(
            f"framework = ANY(ARRAY[{', '.join(repr(v) for v in VALID_FRAMEWORKS)}])",
            name="ck_entities_framework",
        ),
        CheckConstraint(
            f"vat_scheme IS NULL OR vat_scheme = ANY(ARRAY[{', '.join(repr(v) for v in VALID_VAT_SCHEMES)}])",
            name="ck_entities_vat_scheme",
        ),
        CheckConstraint(
            f"setup_state = ANY(ARRAY[{', '.join(repr(v) for v in VALID_SETUP_STATES)}])",
            name="ck_entities_setup_state",
        ),
        CheckConstraint(
            "jurisdiction ~ '^[A-Z]{2}$'",
            name="ck_entities_jurisdiction",
        ),
        CheckConstraint(
            f"tax_system = ANY(ARRAY[{', '.join(repr(v) for v in VALID_TAX_SYSTEMS)}])",
            name="ck_entities_tax_system",
        ),
        CheckConstraint(
            f"accounting_basis = ANY(ARRAY[{', '.join(repr(v) for v in VALID_ACCOUNTING_BASES)}])",
            name="ck_entities_accounting_basis",
        ),
        # Issue #9: a soft-deleted company releases its name, so the user who
        # created it by mistake can create the corrected company under the
        # same name. Active rows stay globally unique; inactive duplicates
        # are allowed and invisible (GET / is active-only by default).
        Index(
            "ix_entities_name",
            "name",
            unique=True,
            postgresql_where=text("is_active"),
            sqlite_where=text("is_active"),
        ),
        Index("ix_entities_ledger_name", "ledger_name", unique=True),
        Index("ix_entities_created_by", "created_by"),
        Index("ix_entities_is_active", "is_active"),
    )

    def __repr__(self) -> str:
        return f"<Entity(id={self.id}, name={self.name!r}, ledger={self.ledger_name!r})>"

