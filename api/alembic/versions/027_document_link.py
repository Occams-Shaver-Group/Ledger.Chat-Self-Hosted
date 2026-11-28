"""027_document_link — a stored document points at the entry it justifies.

Revision ID: 027
Revises: 026
Create Date: 2026-11-28

F47: the chat attachment path (POST /api/v1/orchestrator/document) extracted
the upload's text and threw the bytes away, so the bill behind an entry could
never be retrieved. The upload is now stored through DocumentService
(content-addressed ``documents/<sha256>``) and the resulting row is linked to
the draft the preview creates.

``documents.transaction_id UUID NULL REFERENCES transactions(id)
ON DELETE SET NULL`` — NULL for documents uploaded outside the orchestrator
(and for rows stored before this migration). The transaction side is never
touched: the document follows the entry, not the other way round.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "027"
down_revision: Union[str, None] = "026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the link column, its FK and a lookup index."""
    op.add_column(
        "documents",
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Draft/posting this document justifies (F47); "
                "NULL = unattached"
            ),
        ),
    )
    op.create_index(
        "ix_documents_transaction_id", "documents", ["transaction_id"]
    )
    op.create_foreign_key(
        "fk_documents_transaction_id_transactions",
        "documents",
        "transactions",
        ["transaction_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Drop the link (the stored bytes stay)."""
    op.drop_constraint(
        "fk_documents_transaction_id_transactions",
        "documents",
        type_="foreignkey",
    )
    op.drop_index("ix_documents_transaction_id", table_name="documents")
    op.drop_column("documents", "transaction_id")
