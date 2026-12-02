"""Tenant registry (T6b): which customer owns which database.

WHAT THIS IS
------------
One row per hosted customer, in the **control database** -- the one
``DATABASE_URL`` points at.  It cannot live in a tenant database, because the
whole job is to be readable *before* the tenant is known.

WHY ``database_name`` IS STORED, NOT DERIVED
--------------------------------------------
``tenant_acme`` could be computed from the slug, and deriving it would remove a
column and a chance to get it wrong.  It is stored anyway, because it is an
*identity*, not a derivation: if the slug is ever renamed, a derived name would
silently point the customer's traffic at a different (or absent) database,
while a stored name keeps the row and the data together.  Renaming a slug is a
routing change; it must not be a data-location change.

STATUS IS A LIFECYCLE, NOT A BOOLEAN
------------------------------------
``provisioning``  the database is being created and migrated; **not resolvable**
``active``        normal service
``suspended``     exists and keeps its data, but is refused (billing, abuse)
``dropped``       tombstone: the database is gone, the row stays for audit

Resolution treats anything but ``active`` as "no such tenant" and fails closed
(see ``src/tenancy/tenant_resolution.py``).  The row is never deleted: a
deleted row loses the record that the customer existed, which is exactly the
history a disputed deletion needs.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

#: The lifecycle values ``Tenant.status`` may take.  Anything else is refused by
#: the database, not only by the application.
TENANT_STATUSES: tuple[str, ...] = ("provisioning", "active", "suspended", "dropped")

#: The one status that resolves to a working database.
ACTIVE_STATUS = "active"


class Tenant(Base):
    """One hosted customer: a slug, a database and a lifecycle status."""

    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    slug: Mapped[str] = mapped_column(
        String(length=63),
        nullable=False,
        unique=True,
        index=True,
        comment="Subdomain label: the part before the tenant base domain",
    )
    name: Mapped[str] = mapped_column(String(length=255), nullable=False)
    database_name: Mapped[str] = mapped_column(
        String(length=63),
        nullable=False,
        unique=True,
        comment="Postgres database holding this tenant's data; stored, not derived",
    )
    status: Mapped[str] = mapped_column(
        String(length=20),
        nullable=False,
        default="provisioning",
        server_default="provisioning",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ("
            + ", ".join(f"'{status}'" for status in TENANT_STATUSES)
            + ")",
            name="ck_tenants_status",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Tenant {self.slug} {self.status}>"


__all__ = ["ACTIVE_STATUS", "TENANT_STATUSES", "Tenant"]
