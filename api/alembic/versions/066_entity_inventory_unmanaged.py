"""066_entity_inventory_unmanaged — entities.inventory_unmanaged (D8 caveat).

Revision ID: 066
Revises: 065 (inventory item ledger)

Contract F3 (D8 caveat): an entity migrated with stock but whose COGS is not
calculated by the inventory engine carries a visible caveat on its Profit &
Loss report.  ``entities.inventory_unmanaged`` is that flag — false by default
and NOT NULL, cleared only once the entity has managed inventory items.

Additive: no existing row changes meaning.  Downgrade drops the column.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "066"
down_revision: Union[str, None] = "065"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMN_COMMENT = (
    "D8: migrated stock entity whose COGS is not calculated; "
    "P&L carries a visible caveat"
)


def upgrade() -> None:
    """Add the NOT NULL default-false inventory_unmanaged flag to entities."""
    op.add_column(
        "entities",
        sa.Column(
            "inventory_unmanaged",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment=COLUMN_COMMENT,
        ),
    )


def downgrade() -> None:
    """Drop entities.inventory_unmanaged."""
    op.drop_column("entities", "inventory_unmanaged")
