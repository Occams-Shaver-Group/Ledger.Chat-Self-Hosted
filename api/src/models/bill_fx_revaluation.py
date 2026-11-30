"""F64-3c-2 — period-end revaluation of an open foreign supplier bill (AP)."""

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


class BillFxRevaluation(Base):
    """One bill revalued at one period end, with its paired reversal.

    ``carrying_base`` is the AP the bill journal carried at its bill-date
    rate; ``revalued_base`` is the document gross at the closing rate; the
    signed difference is the unrealised gain/loss. Both journals are stored
    so the pair is auditable and a re-run can never post twice.
    """

    __tablename__ = "bill_fx_revaluations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    bill_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The open supplier bill being revalued",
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
        comment="The bill's document currency",
    )
    closing_rate_e8: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="Base minor per document minor × 1e8 (caller's closing rate)",
    )
    carrying_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="AP the journal carried at the bill-date rate",
    )
    revalued_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="The document gross at the closing rate",
    )
    fx_difference: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="revalued_base − carrying_base; >0 loss, <0 gain",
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
            "bill_transaction_id",
            "period_end",
            name="uq_bill_fx_revaluations_bill_period",
        ),
        UniqueConstraint(
            "revaluation_transaction_id",
            name="uq_bill_fx_revaluations_revaluation_transaction",
        ),
        UniqueConstraint(
            "reversal_transaction_id",
            name="uq_bill_fx_revaluations_reversal_transaction",
        ),
        Index(
            "ix_bill_fx_revaluations_entity_period",
            "entity_id",
            "period_end",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<BillFxRevaluation(bill_transaction_id={self.bill_transaction_id}, "
            f"period_end={self.period_end}, fx_difference={self.fx_difference})>"
        )
