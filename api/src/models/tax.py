"""SQLAlchemy models for tax jurisdictions and entity registrations — F63.

A UK company has one VAT registration and one rate table. A US company has a
country, a state and sometimes a city, each with its own rate, and it is
registered in whichever of them it has a permit for. That is two tables:

* :class:`TaxJurisdiction` — a rate identified by ``(country, state,
  locality)``. ``state`` and ``locality`` are NULL for a country-level rate;
  ``rate_bp`` is basis points so 8.25% is the integer 825, not a float.
* :class:`EntityTaxRegistration` — the join. It CASCADEs with its entity
  (the registration is the entity's own fact) and RESTRICTs deletion of the
  jurisdiction (a rate row cannot vanish from under a live registration).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    CHAR,
    Boolean,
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


class TaxJurisdiction(Base):
    """A tax rate for a country, optionally narrowed to a state and locality."""

    __tablename__ = "tax_jurisdictions"
    # A plain UNIQUE(country, state, locality) is NULL-permissive in Postgres:
    # the UK rows (state NULL) could be inserted twice. COALESCE makes "no
    # state" a value, so a country-level rate is unique too.
    __table_args__ = (
        Index(
            "ux_tax_jurisdictions_scope",
            "country",
            text("COALESCE(state, '')"),
            text("COALESCE(locality, '')"),
            "label",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    country: Mapped[str] = mapped_column(
        CHAR(2),
        nullable=False,
        comment="ISO 3166-1 alpha-2 country code",
    )
    state: Mapped[Optional[str]] = mapped_column(
        String(8),
        nullable=True,
        comment="e.g. 'OH'; NULL for a country-level rate",
    )
    locality: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="e.g. 'Columbus'",
    )
    label: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        comment="'Ohio state + local (blended)'",
    )
    rate_bp: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Basis points: 2000 = 20%, 825 = 8.25%",
    )
    recoverable: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="Whether tax paid under this jurisdiction is reclaimable",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    def __repr__(self) -> str:
        parts = [self.country, self.state, self.locality]
        return (
            f"<TaxJurisdiction(id={self.id}, "
            f"where={'/'.join(p for p in parts if p)}, rate_bp={self.rate_bp})>"
        )


class EntityTaxRegistration(Base):
    """That an entity is registered for one tax jurisdiction."""

    __tablename__ = "entity_tax_registrations"
    __table_args__ = (
        UniqueConstraint(
            "entity_id",
            "tax_jurisdiction_id",
            name="uq_entity_tax_registrations_entity_jurisdiction",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="CASCADE"),
        nullable=False,
        comment="The entity; deleting it deletes its registrations",
    )
    tax_jurisdiction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tax_jurisdictions.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The rate; a live registration refuses its deletion",
    )
    registration_number: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="State sales-tax permit / VAT number in that jurisdiction",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    def __repr__(self) -> str:
        return (
            f"<EntityTaxRegistration(id={self.id}, entity_id={self.entity_id}, "
            f"tax_jurisdiction_id={self.tax_jurisdiction_id})>"
        )
