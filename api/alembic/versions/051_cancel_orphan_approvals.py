"""Cancel approval requests whose draft no longer exists.

Rejecting a draft used to delete it and leave its pending approval request
behind, so the approvals queue carried an undecidable orphan. New rejections
cancel the request; this cleans up the rows already stranded.

Revision ID: 051
Revises: 050
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "051"
down_revision: Union[str, None] = "050"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE approval_requests
           SET status = 'cancelled',
               updated_at = now()
         WHERE status = 'pending'
           AND transaction_id IS NULL
           AND invoice_id IS NULL
           AND vat_return_id IS NULL
        """
    )


def downgrade() -> None:
    # A cancelled orphan is evidence of the cleanup; re-opening it would
    # recreate a request that can never be decided.
    pass
