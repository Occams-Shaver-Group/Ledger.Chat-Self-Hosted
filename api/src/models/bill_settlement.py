"""F64-3b-2 — the explicit settlement of a foreign supplier bill (AP).

A bill is a posted transaction that credits the AP control account with
expense legs; this row records which base-currency payment cleared it, how
much base cash was paid, the base AP the bill journal carried, and the
realised exchange difference. One full settlement per bill (partial
allocations are a later iteration).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class BillSettlement(Base):
    """F64-3b-2 — the payment that cleared a foreign supplier bill."""

    __tablename__ = "bill_settlements"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    bill_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The bill journal being cleared (one full settlement each)",
    )
    payment_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The base-currency payment journal that moved the cash",
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="SET NULL"),
        nullable=True,
        comment="Owning entity; NULL = legacy/global scope",
    )
    amount_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Base minor units actually paid (the bank's fact)",
    )
    ap_base: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Base AP the bill journal carried at its rate",
    )
    fx_difference: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="ap_base − amount_base; >0 gain, <0 loss",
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
            "bill_transaction_id",
            name="uq_bill_settlements_bill_transaction_id",
        ),
        UniqueConstraint(
            "payment_transaction_id",
            name="uq_bill_settlements_payment_transaction_id",
        ),
        Index("ix_bill_settlements_entity_id", "entity_id"),
    )
