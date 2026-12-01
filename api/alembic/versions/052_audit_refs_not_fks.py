"""Keep the chat audit immutable: references, not cascading FKs.

A foreign key with ON DELETE SET NULL rewrites the audit row when a draft (or
a user/entity) is deleted, and that rewrite changes a column covered by the
turn's hash — so deleting a draft made its own audit trail fail verification.
The audit stores plain UUID references instead, exactly so the evidence of a
deleted draft remains intact.

Revision ID: 052
Revises: 051
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "052"
down_revision: Union[str, None] = "051"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FKS = (
    "orchestrator_turns_user_id_fkey",
    "orchestrator_turns_entity_id_fkey",
    "orchestrator_turns_transaction_id_fkey",
)


def upgrade() -> None:
    for name in _FKS:
        op.execute(
            f"ALTER TABLE orchestrator_turns DROP CONSTRAINT IF EXISTS {name}"
        )


def downgrade() -> None:
    # Re-adding SET NULL would reintroduce the mutation this migration exists
    # to prevent; the references are intentionally unenforced.
    pass
