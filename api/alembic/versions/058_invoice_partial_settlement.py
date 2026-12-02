"""058_invoice_partial_settlement — part-payments and partial credits (P3).

Revision ID: 058
Revises: 057 (tenants)
Create Date: 2026-12-02

An invoice is no longer settled by exactly one receipt.  ``invoice_settlements``
loses its invoice-wide UNIQUE constraint and gains the DOCUMENT portion each
receipt settles (``amount_document``); a plain index on ``invoice_id`` serves
the read that now returns a list.  The receipt journal stays unique: one cash
movement can be allocated once, however many receipts an invoice takes.

WHY ``amount_document`` IS BACKFILLED AT THE INVOICE TOTAL
----------------------------------------------------------
Before this migration every stored settlement was a FULL settlement, so the
document portion of each existing row IS its invoice's total.  The column is
added nullable, backfilled, and only then made NOT NULL -- a NOT NULL column
added to a populated table with no default would either fail or silently
invent zero outstanding on rows that are fully settled.

WHY THE STATUS CHECK IS RECREATED
---------------------------------
``partially_paid`` is a new lifecycle state: less than the invoice total has
been allocated but the document is still live.  The old ``ck_invoices_status``
enumerates the statuses, so it must be dropped and recreated with the new
value or the first partial settlement would be refused at the constraint.

Downgrade restores the one-settlement-per-invoice constraint and the old
status list.  It deliberately does not delete extra settlements: if an
invoice has more than one, the restored UNIQUE constraint will refuse the
downgrade rather than destroy financial rows to make room for it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "058"
down_revision: Union[str, None] = "057"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_STATUSES: tuple[str, ...] = (
    "draft", "sent", "viewed", "paid", "overdue", "cancelled",
)
NEW_STATUSES: tuple[str, ...] = (
    "draft", "sent", "viewed", "partially_paid", "paid", "overdue", "cancelled",
)


def _status_check(statuses: tuple[str, ...]) -> str:
    return "status = ANY(ARRAY[" + ", ".join(
        repr(status) for status in statuses
    ) + "])"


def upgrade() -> None:
    """Add the document allocation, allow many settlements, add the status."""
    op.add_column(
        "invoice_settlements",
        sa.Column(
            "amount_document",
            sa.Integer(),
            nullable=True,
            comment="Document minor units this receipt settles",
        ),
    )
    # Every existing row was a full settlement: its document portion is the
    # invoice's total. Backfill BEFORE the NOT NULL so no row is left NULL.
    op.execute(
        "UPDATE invoice_settlements "
        "SET amount_document = invoices.total "
        "FROM invoices "
        "WHERE invoices.id = invoice_settlements.invoice_id"
    )
    op.alter_column(
        "invoice_settlements",
        "amount_document",
        existing_type=sa.Integer(),
        nullable=False,
    )

    op.drop_constraint(
        "uq_invoice_settlements_invoice_id",
        "invoice_settlements",
        type_="unique",
    )
    op.create_index(
        "ix_invoice_settlements_invoice_id",
        "invoice_settlements",
        ["invoice_id"],
    )

    op.drop_constraint("ck_invoices_status", "invoices", type_="check")
    op.create_check_constraint(
        "ck_invoices_status", "invoices", _status_check(NEW_STATUSES)
    )


def downgrade() -> None:
    """Restore one settlement per invoice and the pre-P3 status list."""
    op.drop_constraint("ck_invoices_status", "invoices", type_="check")
    op.create_check_constraint(
        "ck_invoices_status", "invoices", _status_check(OLD_STATUSES)
    )

    op.drop_index(
        "ix_invoice_settlements_invoice_id",
        table_name="invoice_settlements",
    )
    # Refuses (rather than deletes) when an invoice has several settlements.
    op.create_unique_constraint(
        "uq_invoice_settlements_invoice_id",
        "invoice_settlements",
        ["invoice_id"],
    )

    op.drop_column("invoice_settlements", "amount_document")
