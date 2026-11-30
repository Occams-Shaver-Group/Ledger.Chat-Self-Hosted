"""042_entity_delete_name_reuse — a deleted company releases its name.

Revision ID: 042
Revises: 041 (the FX columns)
Create Date: 2026-11-30

Issue #9 — an unused company can now be soft-deleted
(``entities.is_active = false``). The original ``ix_entities_name`` index
was globally unique, so the name stayed reserved forever and the user who
deleted a company created by mistake could not create the corrected one
under the same name.

The index becomes partial: names stay unique among ACTIVE companies, while
any number of deleted companies may share one. ``EntityService._name_taken``
applies the same rule in application code (and refuses to edit an inactive
row), so the application and the database agree.

Downgrade restores the global unique index. It will fail if two deleted
companies currently share a name — the operator must rename one first,
which is the correct choice for a rollback that predates name reuse.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "042"
down_revision: Union[str, None] = "041"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index("ix_entities_name", table_name="entities")
    op.create_index(
        "ix_entities_name",
        "entities",
        ["name"],
        unique=True,
        postgresql_where=sa.text("is_active"),
        sqlite_where=sa.text("is_active"),
    )


def downgrade() -> None:
    op.drop_index("ix_entities_name", table_name="entities")
    op.create_index(
        "ix_entities_name",
        "entities",
        ["name"],
        unique=True,
    )
