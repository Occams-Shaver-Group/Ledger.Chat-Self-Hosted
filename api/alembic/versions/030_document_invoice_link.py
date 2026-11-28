"""030_document_invoice_link — keep the copy of the invoice that was sent.

Revision ID: 030
Revises: 029
Create Date: 2026-11-28

F53: the invoice PDF was rendered on every request, so "the invoice we sent"
was not a fact anywhere — editing an address or a line changed the document
that had already gone out. Sending now renders the PDF once, stores it and
links it to the invoice; the download serves that archived copy.

``documents.invoice_id UUID NULL REFERENCES invoices(id) ON DELETE SET NULL``
— NULL for ordinary uploaded bills (and for rows stored before this
migration). Deleting an invoice leaves the archived document in place; the
link is what goes.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "030"
down_revision: Union[str, None] = "029"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the invoice link column, its FK and a lookup index."""
    op.add_column(
        "documents",
        sa.Column(
            "invoice_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Invoice whose sent copy this document is (F53); NULL = not an invoice copy",
        ),
    )
    op.create_index("ix_documents_invoice_id", "documents", ["invoice_id"])
    op.create_foreign_key(
        "fk_documents_invoice_id_invoices",
        "documents",
        "invoices",
        ["invoice_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Drop the link (the archived bytes stay on their rows)."""
    op.drop_constraint(
        "fk_documents_invoice_id_invoices",
        "documents",
        type_="foreignkey",
    )
    op.drop_index("ix_documents_invoice_id", table_name="documents")
    op.drop_column("documents", "invoice_id")
