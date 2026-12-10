"""061_migration_approval_payload — bind approval to the signed payload.

Revision ID: 061
Revises: 060 (opening-item settlements)

The approve endpoint used to record only an identity, scope and timestamp.
The committer then supplied both the payload and a digest of it, so the
recorded approval proved *who* approved but not *which numbers* they saw.

This column stores the payload digest the approver signed. Commit recomputes
the digest from the exact batch, opening TB, items, schedules and freeze proof
and refuses a mismatch. Additive: legacy rows have NULL and a commit that
needs the binding refuses until the batch is approved again.

Downgrade drops the column.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "061"
down_revision: Union[str, None] = "060"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the approver-signed payload digest."""
    op.add_column(
        "migration_batches",
        sa.Column(
            "approval_payload_hash",
            sa.String(length=64),
            nullable=True,
            comment=(
                "SHA-256 of the exact cutover payload the approver signed; "
                "commit must present the same numbers"
            ),
        ),
    )


def downgrade() -> None:
    """Drop the approver-signed payload digest."""
    op.drop_column("migration_batches", "approval_payload_hash")
