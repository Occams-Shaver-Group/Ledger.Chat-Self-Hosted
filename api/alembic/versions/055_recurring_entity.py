"""055_recurring_entity — a recurring template names the company it books to.

Revision ID: 055
Revises: 054 (vat entity scope)
Create Date: 2026-12-07

Kolega M26: ``recurring_templates`` carried no company scope, so every
scheduled run re-resolved "the single active entity" and a multi-entity
deployment could only refuse with 409 — a series that had a clear owner in
the books could never run. The scope is now stored on the template, exactly
like invoices (034), documents (053) and VAT periods (054), and the run path
uses it before any active-entity lookup.

``entity_id UUID NULL REFERENCES entities(id) ON DELETE SET NULL`` plus a
lookup index. NULL is the legacy row (and the no-entity deployment): the run
path keeps the old single-active-entity fallback and still refuses the
ambiguous case loudly. ``SET NULL`` because removing a company must not erase
a template whose history it already wrote (and ``entities`` deletion is a
soft delete anyway).

Backfill: where ``entity_id IS NULL`` and exactly ONE active entity exists,
set it — those rows can only have meant that entity. With zero or several
active entities the rows are left NULL: choosing one would be a guess, and
the fallback still refuses the ambiguous case at run time.

Downgrade drops the index, the FK and the column (the scope is recovered by
the same single-active-entity fallback that predates it).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "055"
down_revision: Union[str, None] = "054"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the entity scope, its SET NULL FK, the index, and backfill."""
    op.add_column(
        "recurring_templates",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Entity this template books to (M26); NULL on legacy rows, "
                "resolved from the single active entity"
            ),
        ),
    )
    op.create_index(
        "ix_templates_entity_id", "recurring_templates", ["entity_id"]
    )
    op.create_foreign_key(
        "fk_recurring_templates_entity_id_entities",
        "recurring_templates",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Backfill: only when there is exactly one active entity — that is the
    # only case where the old fallback had an unambiguous answer.
    op.execute(
        sa.text(
            """
            UPDATE recurring_templates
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
        "fk_recurring_templates_entity_id_entities",
        "recurring_templates",
        type_="foreignkey",
    )
    op.drop_index("ix_templates_entity_id", table_name="recurring_templates")
    op.drop_column("recurring_templates", "entity_id")
