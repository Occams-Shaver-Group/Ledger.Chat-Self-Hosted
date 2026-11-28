"""028_document_reference — keep the supplier's own invoice number.

Revision ID: 028
Revises: 027
Create Date: 2026-11-28

F48: "have I already entered this bill?" could not be answered — the
supplier's invoice number was extracted by the ``supplier-invoice`` facts
model and then dropped. It is kept on the entry in a NEW nullable column so a
second capture of the same bill can be refused before another draft exists.

``transactions.document_reference VARCHAR(64) NULL`` — NULL when the number
was not read (or the row predates this migration). ``transactions.reference``
is untouched: that stays the JE reference assigned at posting. The
``(contact_id, document_reference)`` index serves the duplicate lookup.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "028"
down_revision: Union[str, None] = "027"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the supplier reference column and its duplicate-lookup index."""
    op.add_column(
        "transactions",
        sa.Column(
            "document_reference",
            sa.String(length=64),
            nullable=True,
            comment=(
                "The supplier's own invoice number, as extracted (F48); "
                "NULL when none was read. Not the JE reference."
            ),
        ),
    )
    op.create_index(
        "ix_transactions_contact_document_reference",
        "transactions",
        ["contact_id", "document_reference"],
    )


def downgrade() -> None:
    """Drop the reference and its index (the JE reference stays)."""
    op.drop_index(
        "ix_transactions_contact_document_reference", table_name="transactions"
    )
    op.drop_column("transactions", "document_reference")
