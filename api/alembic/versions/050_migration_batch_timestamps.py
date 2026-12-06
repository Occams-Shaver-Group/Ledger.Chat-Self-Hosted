"""050_migration_batch_timestamps — batch commit and rollback timestamps.

Revision ID: 050
Revises: 049 (Mode A cutover batches and opening items)
Create Date: 2026-12-06

Contract F-MA-03 (``docs/loop/mode-a-cutover/CONTRACT-F-MA-03.md``).

Additive: a ``MigrationBatch`` records when its single atomic commit
succeeded, when it was rolled back, and why.  No existing row changes
meaning.  Downgrade drops the three columns.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "050"
down_revision: Union[str, None] = "049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the commit and rollback evidence to ``migration_batches``."""
    op.add_column(
        "migration_batches",
        sa.Column(
            "posted_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the batch's single atomic commit succeeded (F-MA-03)",
        ),
    )
    op.add_column(
        "migration_batches",
        sa.Column(
            "reversed_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the batch was rolled back (F-MA-03)",
        ),
    )
    op.add_column(
        "migration_batches",
        sa.Column(
            "rollback_reason",
            sa.Text(),
            nullable=True,
            comment="Why the batch was rolled back (F-MA-03)",
        ),
    )


def downgrade() -> None:
    """Drop the commit and rollback evidence."""
    op.drop_column("migration_batches", "rollback_reason")
    op.drop_column("migration_batches", "reversed_at")
    op.drop_column("migration_batches", "posted_at")
