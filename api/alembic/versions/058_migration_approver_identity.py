"""058_migration_approver_identity — store who approved a cutover.

Revision ID: 058
Revises: 057 (scheduled report entity scope)
Create Date: 2026-12-07

Kolega MIG-2: the cutover approval carried a self-asserted ``name`` and a
64-hex ``hash``; nothing proved a second person approved, so one operator
could restate a company's opening position alone. ``approval_approver_id``
records the authenticated approver the commit verified, and the approval
digest binds it, so the same payload cannot be replayed with another name.

Null for batches posted before this migration (their approver is unknown and
must not be invented) and for actor-less internal commits.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "058"
down_revision: Union[str, None] = "057"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "migration_batches",
        sa.Column(
            "approval_approver_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Authenticated user who approved the cutover; must differ "
                "from the committer (Kolega MIG-2 four-eyes gate)"
            ),
        ),
    )
    op.create_index(
        "ix_migration_batches_approval_approver_id",
        "migration_batches",
        ["approval_approver_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_migration_batches_approval_approver_id",
        table_name="migration_batches",
    )
    op.drop_column("migration_batches", "approval_approver_id")
