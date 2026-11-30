"""F64-3c — period-end revaluation of an open foreign invoice (AR)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class FxRevaluation(Base):
    """One invoice revalued at one period end, with its paired reversal.

    The closing rate is the caller's fact. ``carrying_base`` is the AR the
    invoice journal carried at its invoice-date rate; ``revalued_base`` is the
    document gross at the closing rate; the signed difference is the
    unrealised gain/loss. Both journals are stored so the pair is auditable
    and a re-run can never post twice.
    """

    __tablename__ = "fx_revaluations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="CASCADE"),
        nullable=False,
        comment="The open invoice being revalued",
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="SET NULL"),
        nullable=True,
        comment="Owning entity; NULL = legacy/global scope",
    )
    period_end: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="The reporting date the revaluation belongs to",
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        comment="The invoice's document currency",
    )
    closing_rate_e8: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="Base minor per document minor × 1e8 (caller's closing rate)",
    )
    carrying_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="AR the journal carried at the invoice-date rate",
    )
    revalued_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="The document gross at the closing rate",
    )
    fx_difference: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="revalued_base − carrying_base; >0 gain, <0 loss",
    )
    revaluation_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The period-end revaluation journal",
    )
    reversal_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The day-one reversal journal",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint(
            "invoice_id",
            "period_end",
            name="uq_fx_revaluations_invoice_period",
        ),
        UniqueConstraint(
            "revaluation_transaction_id",
            name="uq_fx_revaluations_revaluation_transaction",
        ),
        UniqueConstraint(
            "reversal_transaction_id",
            name="uq_fx_revaluations_reversal_transaction",
        ),
        Index("ix_fx_revaluations_entity_period", "entity_id", "period_end"),
    )

    def __repr__(self) -> str:
        return (
            f"<FxRevaluation(invoice_id={self.invoice_id}, "
            f"period_end={self.period_end}, fx_difference={self.fx_difference})>"
        )
