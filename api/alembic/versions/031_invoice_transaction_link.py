"""031_invoice_transaction_link — the invoice's journal entry, on approval.

Revision ID: 031
Revises: 030
Create Date: 2026-11-28

F55: an invoice posted its own GL entry directly at send time, through
``TransactionService.post_transaction`` — never through the approval gate —
so a large invoice reached the ledger with no review. The invoice now owns a
draft transaction and the approval flow posts it.

``invoices.transaction_id UUID NULL REFERENCES transactions(id) ON DELETE
RESTRICT`` — NULL for an invoice that has not been approved yet (and for
rows created before this migration). RESTRICT, not CASCADE: an invoice may
never take a journal entry with it, so deleting a posted transaction while
an invoice points at it is refused by the database itself.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "031"
down_revision: Union[str, None] = "030"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the invoice → transaction link, its FK and a lookup index."""
    op.add_column(
        "invoices",
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "The journal entry this invoice posts (F55); NULL until the "
                "invoice is approved"
            ),
        ),
    )
    op.create_index("ix_invoices_transaction_id", "invoices", ["transaction_id"])
    op.create_foreign_key(
        "fk_invoices_transaction_id_transactions",
        "invoices",
        "transactions",
        ["transaction_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    """Drop the link (the invoice rows and their journals stay)."""
    op.drop_constraint(
        "fk_invoices_transaction_id_transactions",
        "invoices",
        type_="foreignkey",
    )
    op.drop_index("ix_invoices_transaction_id", table_name="invoices")
    op.drop_column("invoices", "transaction_id")
