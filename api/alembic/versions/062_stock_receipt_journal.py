"""062_stock_receipt_journal — a stock receipt is the purchase document.

Revision ID: 062
Revises: 061 (credit note lines)
Create Date: 2026-12-03

``InventoryService.receive_stock`` moved quantity and value but posted no
journal, so the first sale of received stock credited an Inventory account
nothing had ever debited (GL 1200 went negative while the shelf was worth
something). A receipt now posts Dr Inventory (+ recoverable input tax) /
Cr Accounts Payable or Bank in the SAME transaction as the movement, and
this column is the link that makes the two facts one:

* ``stock_movements.transaction_id`` — the purchase journal the receipt
  posted. NULL for sales and sale returns, whose journal is the invoice's;
* UNIQUE — one journal may back at most one receipt movement, so a retried
  posting cannot receive the same units twice (the service's idempotency
  key is the friendly guard; this is the database backstop);
* ``ON DELETE RESTRICT`` — the journal is the accounting record and must not
  be deleted out from under the movement that received the units.

Downgrade drops the column. No data backfill is possible: pre-062 receipts
never had a journal to link.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "062"
down_revision: Union[str, None] = "061"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the receipt-to-journal link and its UNIQUE backstop."""
    op.add_column(
        "stock_movements",
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("transactions.id", ondelete="RESTRICT"),
            nullable=True,
            comment=(
                "The journal this RECEIPT posted (Dr stock / input tax, Cr AP "
                "or bank); NULL for sales and returns, whose journal is the "
                "invoice's. UNIQUE: one journal may back at most one receipt"
            ),
        ),
    )
    op.create_unique_constraint(
        "uq_stock_movements_transaction_id",
        "stock_movements",
        ["transaction_id"],
    )


def downgrade() -> None:
    """Drop the link (the movement, quantity and cost stay)."""
    op.drop_constraint(
        "uq_stock_movements_transaction_id",
        "stock_movements",
        type_="unique",
    )
    op.drop_column("stock_movements", "transaction_id")
