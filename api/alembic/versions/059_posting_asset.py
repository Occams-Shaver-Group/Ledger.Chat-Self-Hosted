"""059_posting_asset — every posting may name its own asset (point 5).

Revision ID: 059
Revises: 058 (invoice partial settlement)
Create Date: 2026-12-03

A journal leg may now carry its own Formance asset (``GBP/2``, ``JPY/0``,
``BTC/8``), so a currency conversion is a real double-entry transaction:
each asset balances in its own units instead of an assumed ``<currency>/2``
being applied to every leg.

The column is additive and nullable with NO default: NULL means "derive
``<currency>/2`` from the transaction" and is exactly what every existing
row means, so there is no backfill. Nothing is indexed — the column is
read with its posting, never filtered on. Downgrade drops it, restoring
the single-asset assumption (and, with it, refuses no data: NULL is the
only possible state of a restored row's asset).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "059"
down_revision: Union[str, None] = "058"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the per-leg asset column (nullable, no backfill, no index)."""
    op.add_column(
        "postings",
        sa.Column(
            "asset",
            sa.String(length=20),
            nullable=True,
            comment=(
                "Per-leg Formance asset as '<CODE>/<precision>' (GBP/2, "
                "JPY/0, BTC/8); NULL = derive '<currency>/2' from the "
                "transaction. One account holds one asset per transaction."
            ),
        ),
    )


def downgrade() -> None:
    """Drop the per-leg asset column (restores the single-asset mirror)."""
    op.drop_column("postings", "asset")
