"""059_migration_reversed_by — record who reversed a cutover.

Revision ID: 059
Revises: 058 (migration approver identity)
Create Date: 2026-12-09

A rollback reverses every journal a cutover posted and voids its opening
items. Until now the batch recorded *when* it was reversed and *why*, but not
*who* did it: the caller's user id was accepted and then dropped. The new
``reversed_by`` column is the audit trail — a nullable FK to ``users`` so an
authenticated operator is required for new reversals while batches reversed
before this migration stay honest about having no recorded actor.

``ON DELETE SET NULL`` keeps the user row deletable without erasing the
batch's history or blocking the delete.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "059"
down_revision: Union[str, None] = "058"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "migration_batches",
        sa.Column(
            "reversed_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Authenticated user who reversed the batch; NULL only for "
                "rows reversed before the audit column existed"
            ),
        ),
    )
    op.create_foreign_key(
        "fk_migration_batches_reversed_by_users",
        "migration_batches",
        "users",
        ["reversed_by"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_migration_batches_reversed_by_users",
        "migration_batches",
        type_="foreignkey",
    )
    op.drop_column("migration_batches", "reversed_by")
