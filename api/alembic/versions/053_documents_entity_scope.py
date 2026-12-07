"""053_documents_entity_scope — a document belongs to the company it serves.

Revision ID: 053
Revises: 052 (login throttle)
Create Date: 2026-12-06

Kolega finding H8: ``documents`` had no scope at all. ``GET /documents``,
``GET /documents/{id}`` and the download endpoint filtered only by status or
id, so any authenticated caller could list, read and download every company's
receipts, bills and archived invoice copies. ``link_document`` also attached a
document to any transaction id — including one from another company's book.

``documents.entity_id UUID NULL REFERENCES entities(id) ON DELETE SET NULL``
plus a lookup index. NULL is the legacy/unattached scope, exactly like
contacts (039), accounts (F18), transactions, invoices (034) and bank
accounts. A scoped read never returns a NULL row: an unattached legacy
document is not evidence that any particular company owns it.

Backfill, in evidence order:

1. A document attached to a TRANSACTION belongs to that transaction's
   company — the posting it justifies names the book.
2. Otherwise a document attached to an INVOICE belongs to the invoice's
   company (F53's archived sent copies and hybrids).
3. Unattached rows and rows whose transaction/invoice is itself legacy
   (NULL) stay NULL: no owner can be proven, and guessing one would move
   another company's document into the wrong book.

Downgrade drops the FK, the index and the column. The scope is then gone, and
with it the protection — that is exactly the pre-053 behaviour.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "053"
down_revision: Union[str, None] = "052"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the company scope and backfill from the attached rows."""
    op.add_column(
        "documents",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "The company whose book owns this document (Kolega H8); "
                "NULL = legacy/unattached"
            ),
        ),
    )
    op.create_index("ix_documents_entity_id", "documents", ["entity_id"])
    op.create_foreign_key(
        "fk_documents_entity_id_entities",
        "documents",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # ---- 1. Follow the draft: a document that justifies a transaction
    #         belongs to the book that owns the transaction.
    op.execute(
        sa.text(
            """
            UPDATE documents
               SET entity_id = transactions.entity_id
              FROM transactions
             WHERE documents.entity_id IS NULL
               AND documents.transaction_id = transactions.id
               AND transactions.entity_id IS NOT NULL
            """
        )
    )

    # ---- 2. Otherwise follow the invoice (archived sent copies, hybrids).
    op.execute(
        sa.text(
            """
            UPDATE documents
               SET entity_id = invoices.entity_id
              FROM invoices
             WHERE documents.entity_id IS NULL
               AND documents.invoice_id = invoices.id
               AND invoices.entity_id IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    """Drop the scope; unattached rows collapse back into one global book."""
    op.drop_constraint(
        "fk_documents_entity_id_entities", "documents", type_="foreignkey"
    )
    op.drop_index("ix_documents_entity_id", table_name="documents")
    op.drop_column("documents", "entity_id")
