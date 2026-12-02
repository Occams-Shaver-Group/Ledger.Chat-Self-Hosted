"""057_tenants — the tenant registry (T6b).

Revision ID: 057
Revises: 056 (invitations)
Create Date: 2026-12-02

Contract: ``docs/contracts/T6b-tenant-databases.md``.

One row per hosted customer, in the **control database**.  Under T-D1
(database-per-customer) this table is the only place that maps a request's
subdomain to the database holding that customer's books, so it must be
readable before any tenant is known.

WHY THE ROW SURVIVES DELETION
-----------------------------
``status`` reaches ``dropped`` and the database is removed, but the row is kept.
A deleted row would erase the record that the customer ever existed -- which is
precisely the history a disputed deletion, a data-export request or an audit
needs.  Resolution refuses every status except ``active``, so a tombstone is
inert without being forgotten.

WHY ``database_name`` IS NOT DERIVED FROM ``slug``
--------------------------------------------------
It could be, and then this migration would need one fewer column.  It is stored
because the database location must not change when routing does: renaming a
slug silently repointing a derived name at a different database is the failure
this column exists to prevent.

EVERY DATABASE GETS THIS TABLE
------------------------------
The migration chain is the same for the control database and for every tenant
database, so each tenant database also creates an empty ``tenants`` table.
That is a wart, accepted deliberately: one chain means one head, and a second
branch would have to be kept in lockstep with this one for no runtime benefit.
A tenant database's ``tenants`` table is simply never read.

Additive: the table is new and empty; no existing row changes meaning.

Downgrade drops the table.  It does **not** touch any tenant database -- a
schema downgrade must never delete a customer's data as a side effect.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "057"
down_revision: Union[str, None] = "056"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VALID_STATUSES: tuple[str, ...] = ("provisioning", "active", "suspended", "dropped")

_STATUS_CHECK = "status IN (" + ", ".join(f"'{status}'" for status in VALID_STATUSES) + ")"


def upgrade() -> None:
    """Create the registry and its two unique indexes."""
    op.create_table(
        "tenants",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "slug",
            sa.String(length=63),
            nullable=False,
            comment="Subdomain label: the part before the tenant base domain",
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column(
            "database_name",
            sa.String(length=63),
            nullable=False,
            comment="Postgres database holding this tenant's data; stored, not derived",
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="provisioning",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(_STATUS_CHECK, name="ck_tenants_status"),
    )
    # Unique, and unique again on the database name: two slugs must never be
    # able to point at one database, which would let one customer's request be
    # served from another's books.
    op.create_index("ix_tenants_slug", "tenants", ["slug"], unique=True)
    op.create_index(
        "ix_tenants_database_name", "tenants", ["database_name"], unique=True
    )


def downgrade() -> None:
    op.drop_index("ix_tenants_database_name", table_name="tenants")
    op.drop_index("ix_tenants_slug", table_name="tenants")
    op.drop_table("tenants")
