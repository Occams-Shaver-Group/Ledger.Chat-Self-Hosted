"""019_one_vat_return_per_period — unique return per period (Finding 26).

Revision ID: 019
Revises: 018
Create Date: 2026-11-28

``calculate_return`` appended a new ``vat_returns`` row on every call, so a
recalculated period could hold several returns and double-count its VAT.
The service now amends the existing return in place; this migration makes
the invariant structural:

1. collapse existing duplicates, keeping the newest return per period
   (older duplicates and their cascaded adjustments are removed),
2. replace the plain ``period_id`` index with a UNIQUE one.

A duplicate insert now fails loudly (mapped to 409) instead of silently
splitting a period across two returns.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers
revision: str = "019"
down_revision: Union[str, None] = "018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DEDUPE = """
DELETE FROM vat_returns older
USING vat_returns newer
WHERE older.period_id = newer.period_id
  AND (older.created_at, older.id) < (newer.created_at, newer.id)
"""


def upgrade() -> None:
    """Deduplicate existing returns, then enforce one per period."""
    op.execute(_DEDUPE)
    op.drop_index("ix_vat_returns_period_id", table_name="vat_returns")
    op.create_index(
        "uq_vat_returns_period_id",
        "vat_returns",
        ["period_id"],
        unique=True,
    )


def downgrade() -> None:
    """Return to a plain (non-unique) period_id index."""
    op.drop_index("uq_vat_returns_period_id", table_name="vat_returns")
    op.create_index("ix_vat_returns_period_id", "vat_returns", ["period_id"])
