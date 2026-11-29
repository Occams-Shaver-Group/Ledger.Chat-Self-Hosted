"""034_invoice_entity_scope — an invoice belongs to the entity it books to.

Revision ID: 034
Revises: 033
Create Date: 2026-11-29

F57, decision 6 (owner, 2026-11-29): invoices are entity-scoped. The module
resolved the posting's entity at approval time from "the only active entity"
and refused with 409 when several existed — a chat sale would then fail on a
book that can demonstrably make sales. The scope is now stored on the invoice
at creation and used by approve/send/PDF/preview.

``invoices.entity_id UUID NULL REFERENCES entities(id) ON DELETE RESTRICT``
plus a lookup index. NULL is the legacy row (and the no-entity deployment);
approve/send/PDF then fall back to the single-active-entity resolution.

Backfill: where ``entity_id IS NULL`` and exactly ONE active entity exists,
set it — those rows can only have meant that entity. With zero or several
active entities the rows are left NULL: choosing one would be a guess, and
the fallback still refuses the ambiguous case loudly.

Downgrade drops the FK, the index and the column (the scope is recovered by
the same single-active-entity fallback that predates it).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "034"
down_revision: Union[str, None] = "033"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the entity scope, its RESTRICT FK, the index, and backfill."""
    op.add_column(
        "invoices",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "The entity this invoice books to (F57); NULL on legacy rows, "
                "resolved from the single active entity"
            ),
        ),
    )
    op.create_index("ix_invoices_entity_id", "invoices", ["entity_id"])
    op.create_foreign_key(
        "fk_invoices_entity_id_entities",
        "invoices",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # Backfill: only when there is exactly one active entity — that is the
    # only case where the old fallback had an unambiguous answer.
    op.execute(
        sa.text(
            """
            UPDATE invoices
               SET entity_id = (
                       SELECT entities.id FROM entities
                        WHERE entities.is_active = true
                        LIMIT 1
                   )
             WHERE entity_id IS NULL
               AND (
                       SELECT count(*) FROM entities
                        WHERE entities.is_active = true
                   ) = 1
            """
        )
    )


def downgrade() -> None:
    """Drop the scope and everything the upgrade added for it."""
    op.drop_constraint(
        "fk_invoices_entity_id_entities", "invoices", type_="foreignkey"
    )
    op.drop_index("ix_invoices_entity_id", table_name="invoices")
    op.drop_column("invoices", "entity_id")
