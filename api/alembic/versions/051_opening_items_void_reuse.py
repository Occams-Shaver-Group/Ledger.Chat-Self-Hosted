"""051_opening_items_void_reuse — let a voided source key be carried again.

Revision ID: 051
Revises: 050 (Mode A batch commit and rollback evidence)
Create Date: 2026-12-06

Contract F-MA-05 (``docs/loop/mode-a-cutover/CONTRACT-F-MA-05.md``).

The unconditional unique constraint on ``(entity_id, source_system,
external_id)`` blocks re-committing the same source document after a
rollback voided its first item.  The active uniqueness rule is what the
cutover actually needs: one *live* item per source key.  This migration
drops the constraint and replaces it with a partial unique index over the
same columns, restricted to rows whose ``status`` is not ``void``.

Downgrade drops the partial index and re-creates the original constraint.
It fails if a source key has more than one row (which the upgrade can leave
as a void/active pair), exactly as a downgrade to stricter semantics must.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "051"
down_revision: Union[str, None] = "050"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Replace the unconditional unique constraint with an active-only one."""
    op.drop_constraint(
        "uq_opening_items_entity_source_external",
        "opening_items",
        type_="unique",
    )
    op.create_index(
        "uq_opening_items_entity_source_external_active",
        "opening_items",
        ["entity_id", "source_system", "external_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'void'"),
    )


def downgrade() -> None:
    """Restore the unconditional uniqueness of a source key."""
    op.drop_index(
        "uq_opening_items_entity_source_external_active",
        table_name="opening_items",
    )
    op.create_unique_constraint(
        "uq_opening_items_entity_source_external",
        "opening_items",
        ["entity_id", "source_system", "external_id"],
    )
