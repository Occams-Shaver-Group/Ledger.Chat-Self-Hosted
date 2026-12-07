"""057_scheduled_report_entity_scope — a scheduled report belongs to one book.

Revision ID: 057
Revises: 056 (bank rule entity scope)
Create Date: 2026-12-07

Kolega SEC-R4: ``scheduled_reports`` carried no company scope, so
``list_schedules``/``get_schedule`` returned every scheduled delivery in the
deployment, including the personal address each one mails P&L and balance
sheet data to. The scope now lives on the schedule, exactly like bank
accounts, documents (053), VAT (054), recurring templates (055) and bank
rules (056); the report runner also passes it to the report it generates.

``entity_id UUID NULL REFERENCES entities(id) ON DELETE SET NULL`` plus a
lookup index. NULL is the legacy/unattributed schedule (and the no-entity
deployment): list/get/delete treat it as the NULL-scoped book only, never as
"every company".

Backfill: where ``entity_id IS NULL`` and exactly ONE active entity exists,
stamp it — those schedules can only have meant that company. With zero or
several active entities they stay NULL: choosing one would be a guess, and an
operator must assign it explicitly.

Downgrade drops the index, the FK and the column.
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


def upgrade() -> None:
    """Add the entity scope, its SET NULL FK, the index, and backfill."""
    op.add_column(
        "scheduled_reports",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Company whose report this schedule mails (Kolega SEC-R4); "
                "NULL = legacy/unattributed schedule"
            ),
        ),
    )
    op.create_index(
        "ix_scheduled_reports_entity_id", "scheduled_reports", ["entity_id"]
    )
    op.create_foreign_key(
        "fk_scheduled_reports_entity_id_entities",
        "scheduled_reports",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.execute(
        sa.text(
            """
            UPDATE scheduled_reports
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
        "fk_scheduled_reports_entity_id_entities",
        "scheduled_reports",
        type_="foreignkey",
    )
    op.drop_index(
        "ix_scheduled_reports_entity_id", table_name="scheduled_reports"
    )
    op.drop_column("scheduled_reports", "entity_id")
