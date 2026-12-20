"""SQLAlchemy model for a staged CMIF import bundle (Contract F1).

A ``CMIFImportBatch`` records one validated, parsed CMIF CSV bundle (ZIP)
accepted into product staging. It is a staging artefact only: the importer
never writes to the live ledger tables (accounts, transactions, postings,
contacts, migration batches, opening items), so a staged row is the sole
row an import creates until the cutover commit path consumes it.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

VALID_CMIF_IMPORT_STATUSES = ("staged", "failed")


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Render the repo's ``column = ANY(ARRAY[...])`` check-constraint form."""
    return f"{column} = ANY(ARRAY[{', '.join(repr(value) for value in values)}])"


class CMIFImportBatch(Base):
    """One parsed CMIF bundle held in staging for an accounting entity."""

    __tablename__ = "cmif_import_batches"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The single entity this staged import belongs to",
    )
    status: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="staged",
        server_default=text("'staged'"),
        comment="Import lifecycle: staged | failed",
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
        comment="Entity base currency for the import",
    )
    manifest_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 of the source manifest.json, when present",
    )
    freeze_proof_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="SHA-256 proving the source was frozen before extraction",
    )
    bundle_sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Deterministic SHA-256 over the recognised CSV files",
    )
    counts: Mapped[Optional[dict]] = mapped_column(
        JSON,
        nullable=True,
        comment="Per-file row counts and tier summaries",
    )
    staged_bundle: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        comment="Canonical parsed rows: {'files': {filename: [{header: value}]}}",
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="User who staged the import; NULL if the user is deleted",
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
            "entity_id",
            "bundle_sha256",
            name="uq_cmif_import_batches_entity_bundle",
        ),
        CheckConstraint(
            _in_clause("status", VALID_CMIF_IMPORT_STATUSES),
            name="ck_cmif_import_batches_status",
        ),
        Index("ix_cmif_import_batches_entity_id", "entity_id"),
        Index("ix_cmif_import_batches_created_at", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<CMIFImportBatch(id={self.id}, entity_id={self.entity_id}, "
            f"status={self.status!r}, source={self.source_platform!r})>"
        )


__all__ = ["CMIFImportBatch", "VALID_CMIF_IMPORT_STATUSES"]
