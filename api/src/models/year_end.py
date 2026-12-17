"""SQLAlchemy models for year-end close — filing periods, closes, locks, pack files."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

VALID_CLOSE_STATUSES = ("open", "review", "closing", "closed", "reopened")

VALID_AUDIT_ACTIONS = ("close", "reopen", "pack_generated")


class FilingPeriod(Base):
    """A statutory filing period for an entity (e.g. a UK accounting period)."""

    __tablename__ = "filing_periods"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity",
    )
    regime: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="Filing regime key (e.g. uk-companies-house, uk-hmrc)",
    )
    start_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="First day of the filing period",
    )
    end_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Last day of the filing period",
    )
    label: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Human-readable period label",
    )
    statutory_reference: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
        comment="External statutory reference / submission identifier",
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
        CheckConstraint("end_date >= start_date", name="ck_filing_periods_dates"),
        CheckConstraint(
            "length(trim(regime)) > 0",
            name="ck_filing_periods_regime_nonempty",
        ),
        Index("ix_filing_periods_entity_id", "entity_id"),
        Index(
            "ix_filing_periods_entity_dates",
            "entity_id",
            "start_date",
            "end_date",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<FilingPeriod(id={self.id}, entity_id={self.entity_id}, "
            f"label={self.label!r})>"
        )


class FiscalYearClose(Base):
    """The close lifecycle for one fiscal year of an entity."""

    __tablename__ = "fiscal_year_closes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity",
    )
    fiscal_year_start: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="First day of the fiscal year being closed",
    )
    fiscal_year_end: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Last day of the fiscal year being closed",
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="open",
        server_default=text("'open'"),
        comment="Close lifecycle: open|review|closing|closed|reopened",
    )
    retained_earnings_account_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("accounts.id", ondelete="SET NULL"),
        nullable=True,
        comment="Equity account receiving the year's result",
    )
    net_profit_minor: Mapped[Optional[int]] = mapped_column(
        BigInteger,
        nullable=True,
        comment="Net profit for the year in base minor units",
    )
    closing_journal_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        comment="Journal that closed the year's P&L into retained earnings",
    )
    reversal_journal_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        comment="Journal that reopened the year's P&L balances",
    )
    pack_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="Version of the generated year-end pack",
    )
    pack_superseded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the current pack version was superseded",
    )
    closed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the close completed",
    )
    closed_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="User who completed the close",
    )
    reopened_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the close was reopened",
    )
    reopened_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="User who reopened the close",
    )
    reopen_reason: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Why the close was reopened",
    )
    pack_manifest: Mapped[Optional[dict]] = mapped_column(
        JSONB,
        nullable=True,
        comment="Manifest of the generated year-end pack",
    )
    approval_request_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approval_requests.id", ondelete="SET NULL"),
        nullable=True,
        comment="Approval request gating the close, if any",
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
            "fiscal_year_end >= fiscal_year_start",
            name="ck_fiscal_year_closes_dates",
        ),
        CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_CLOSE_STATUSES)}])",
            name="ck_fiscal_year_closes_status",
        ),
        CheckConstraint(
            "pack_version > 0",
            name="ck_fiscal_year_closes_pack_version_positive",
        ),
        Index(
            "uq_fiscal_year_closes_entity_year_active",
            "entity_id",
            "fiscal_year_end",
            unique=True,
            postgresql_where=text("status <> 'reopened'"),
            sqlite_where=text("status <> 'reopened'"),
        ),
        Index("ix_fiscal_year_closes_entity_id", "entity_id"),
        Index("ix_fiscal_year_closes_status", "status"),
        Index(
            "ix_fiscal_year_closes_approval_request_id",
            "approval_request_id",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<FiscalYearClose(id={self.id}, entity_id={self.entity_id}, "
            f"status={self.status!r})>"
        )


class PeriodLock(Base):
    """One per entity: the latest date through which posting is locked."""

    __tablename__ = "period_locks"

    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        primary_key=True,
        comment="Owning accounting entity (one lock row per entity)",
    )
    locked_through: Mapped[Optional[date]] = mapped_column(
        Date,
        nullable=True,
        comment="Posting is locked through this date (inclusive)",
    )
    close_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("fiscal_year_closes.id", ondelete="SET NULL"),
        nullable=True,
        comment="Close that set this lock, if any",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=datetime.now(timezone.utc),
    )

    __table_args__ = (
        Index("ix_period_locks_close_id", "close_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<PeriodLock(entity_id={self.entity_id}, "
            f"locked_through={self.locked_through})>"
        )


class YearEndPackFile(Base):
    """A generated file in a fiscal year close's accounts pack."""

    __tablename__ = "year_end_pack_files"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    close_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("fiscal_year_closes.id", ondelete="CASCADE"),
        nullable=False,
        comment="Close that owns this pack file",
    )
    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Filename within the pack",
    )
    content_type: Mapped[str] = mapped_column(
        String(127),
        nullable=False,
        comment="MIME type of the file",
    )
    bytes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="File size in bytes",
    )
    sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="SHA-256 hex digest of the file content",
    )
    content: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
        comment="Inline file content; NULL when stored as an object",
    )
    object_key: Mapped[Optional[str]] = mapped_column(
        String(512),
        nullable=True,
        comment="Object-store key; NULL when stored inline",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        CheckConstraint(
            "bytes >= 0",
            name="ck_year_end_pack_files_bytes_nonnegative",
        ),
        CheckConstraint(
            "content IS NOT NULL OR object_key IS NOT NULL",
            name="ck_year_end_pack_files_has_storage",
        ),
        CheckConstraint(
            "length(sha256) = 64",
            name="ck_year_end_pack_files_sha256_len",
        ),
        UniqueConstraint(
            "close_id",
            "filename",
            name="uq_year_end_pack_files_close_filename",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<YearEndPackFile(id={self.id}, close_id={self.close_id}, "
            f"filename={self.filename!r})>"
        )


class YearEndAuditEvent(Base):
    """Durable audit row for a year-end close, reopen or pack build."""

    __tablename__ = "year_end_audit_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    close_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("fiscal_year_closes.id", ondelete="SET NULL"),
        nullable=True,
        comment="Close this event belongs to (kept if the close is deleted)",
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity",
    )
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="User who performed the action",
    )
    action: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="Audit action: close|reopen|pack_generated",
    )
    period_start: Mapped[Optional[date]] = mapped_column(
        Date,
        nullable=True,
        comment="First day of the fiscal year",
    )
    period_end: Mapped[Optional[date]] = mapped_column(
        Date,
        nullable=True,
        comment="Last day of the fiscal year",
    )
    pack_version: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment="Year-end pack version involved",
    )
    pack_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 hex digest of the pack zip or manifest",
    )
    reason: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="Reason supplied for a reopen",
    )
    details: Mapped[Optional[dict]] = mapped_column(
        JSONB,
        nullable=True,
        comment="Structured action details (journal ids, net profit, ...)",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        CheckConstraint(
            f"action = ANY(ARRAY[{', '.join(repr(a) for a in VALID_AUDIT_ACTIONS)}])",
            name="ck_year_end_audit_events_action",
        ),
        Index("ix_year_end_audit_events_entity_id", "entity_id"),
        Index("ix_year_end_audit_events_close_id", "close_id"),
        Index("ix_year_end_audit_events_created_at", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<YearEndAuditEvent(id={self.id}, entity_id={self.entity_id}, "
            f"action={self.action!r})>"
        )
