"""SQLAlchemy model for the durable Formance mirror outbox (Finding 17).

A transaction is committed to Postgres BEFORE its Formance mirror is
attempted. If the mirror fails, the ledger would silently diverge from
the books and the transaction can never be re-posted (it is no longer a
draft). The outbox records the exact create request so a replay can
finish the job: one row per transaction, drained by
:class:`~src.services.ledger_outbox.LedgerOutboxService`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base
from src.tenancy.scope_enforcement import EntityScoped

VALID_OUTBOX_STATUSES = ("pending", "sent", "failed")


class LedgerOutbox(EntityScoped, Base):
    """A Formance ``create_transaction`` request awaiting (re)delivery."""

    __tablename__ = "ledger_outbox"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="The Postgres transaction this mirror belongs to",
    )
    ledger: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Formance ledger name the mirror targets",
    )
    reference: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="Formance reference (the journal reference)",
    )
    payload: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        comment="The exact create_transaction payload to replay",
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        comment="pending | sent | failed",
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="How many delivery attempts have been made",
    )
    last_error: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="The last delivery error (truncated)",
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Backoff gate: do not retry before this instant",
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the mirror was finally accepted by Formance",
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
        UniqueConstraint(
            "transaction_id", name="uq_ledger_outbox_transaction_id"
        ),
        Index("ix_ledger_outbox_status", "status"),
        Index("ix_ledger_outbox_next_attempt_at", "next_attempt_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<LedgerOutbox(id={self.id}, transaction_id={self.transaction_id}, "
            f"status={self.status!r}, attempts={self.attempts})>"
        )
