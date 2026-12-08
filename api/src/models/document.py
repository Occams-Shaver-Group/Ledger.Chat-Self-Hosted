"""SQLAlchemy model for Document — Document OCR Module."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

VALID_DOCUMENT_STATUSES = ("uploaded", "extracting", "extracted", "reviewed", "failed")


class Document(Base):
    """A receipt or invoice document uploaded for OCR extraction.

    The uploaded bytes live in ``content`` (Postgres-backed storage) and
    ``minio_key`` is the content-addressed object key a blob store would
    use. Rows created before storage was wired have ``content IS NULL``.
    In MVP mode, extraction is simulated via filename patterns.
    """

    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="SET NULL"),
        nullable=True,
        comment=(
            "The company whose book owns this document (Kolega H8); NULL = "
            "legacy/unattached"
        ),
    )
    filename: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Original filename as uploaded",
    )
    content_type: Mapped[str] = mapped_column(
        String(127),
        nullable=False,
        comment=(
            "MIME type after allowlist + magic-byte verification "
            "(image/jpeg, image/png, application/pdf, application/xml)"
        ),
    )
    file_size: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="File size in bytes",
    )
    minio_key: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        comment="Content-addressed object key (documents/<sha256>)",
    )
    content: Mapped[Optional[bytes]] = mapped_column(
        LargeBinary,
        nullable=True,
        comment="Original file bytes; NULL for rows uploaded before storage",
    )
    content_sha256: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 of content (content address / integrity check)",
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        comment="Draft/posting this document justifies (F47); NULL = unattached",
    )
    invoice_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="SET NULL"),
        nullable=True,
        comment="Invoice whose sent copy this document is (F53); NULL = not an invoice copy",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="uploaded",
        server_default=text("'uploaded'"),
        comment="Lifecycle: uploaded | extracting | extracted | reviewed | failed",
    )
    extraction_data: Mapped[Optional[dict]] = mapped_column(
        JSONB,
        nullable=True,
        comment="Extracted invoice/receipt fields (supplier_name, invoice_date, due_date, total_amount, vat_amount, line_items, etc.)",
    )
    confidence_score: Mapped[Optional[float]] = mapped_column(
        Float,
        nullable=True,
        comment="OCR/extraction confidence score (0.0-1.0)",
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
        Index("ix_documents_entity_id", "entity_id"),
        Index("ix_documents_status", "status"),
        Index("ix_documents_created_at", "created_at"),
        Index("ix_documents_transaction_id", "transaction_id"),
        Index("ix_documents_invoice_id", "invoice_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<Document(id={self.id}, filename={self.filename!r}, "
            f"status={self.status!r})>"
        )
