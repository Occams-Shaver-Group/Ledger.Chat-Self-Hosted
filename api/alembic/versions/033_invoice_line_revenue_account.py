"""033_invoice_line_revenue_account — a line owns the account it credits.

Revision ID: 033
Revises: 032
Create Date: 2026-11-29

F57, decision 1 (owner, 2026-11-29): an invoice line carries its own revenue
account. Before this, ``build_invoice_postings`` credited every sale to 4000,
so a chat sale of web development could not be told from one of goods and a
hand-made invoice could not either.

``invoice_lines.revenue_account_code VARCHAR(10) NULL`` — NULL means "no
account was chosen", and the posting builder falls back to 4000 for that line.
Nullable, not defaulted: a NULL is a fact ("nobody chose"), a stored '4000'
would pretend they did. Downgrade drops the column, so it is reversible.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "033"
down_revision: Union[str, None] = "032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the per-line revenue account code."""
    op.add_column(
        "invoice_lines",
        sa.Column(
            "revenue_account_code",
            sa.String(length=10),
            nullable=True,
            comment=(
                "Revenue account this line credits (F57); NULL falls back "
                "to 4000 in the posting builder"
            ),
        ),
    )


def downgrade() -> None:
    """Drop the per-line revenue account code (the lines stay)."""
    op.drop_column("invoice_lines", "revenue_account_code")
