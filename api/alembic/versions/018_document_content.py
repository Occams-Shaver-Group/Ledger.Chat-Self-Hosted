"""018_document_content — store document bytes (Finding 29).

Revision ID: 018
Revises: 017
Create Date: 2026-11-28

Uploads were never persisted: ``upload_document`` computed a fake object
key and dropped the bytes, and download returned ``bytes(file_size)`` of
zeros. Adds ``content BYTEA NULL`` (the original file) and
``content_sha256 VARCHAR(64) NULL`` (content address / integrity check).
NULL content = a row uploaded before storage was wired; the download
endpoint answers 410 for those instead of fabricating a body.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "018"
down_revision: Union[str, None] = "017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the stored content columns."""
    op.add_column(
        "documents",
        sa.Column(
            "content",
            sa.LargeBinary(),
            nullable=True,
            comment="Original file bytes; NULL for rows uploaded before storage",
        ),
    )
    op.add_column(
        "documents",
        sa.Column(
            "content_sha256",
            sa.String(length=64),
            nullable=True,
            comment="SHA-256 of content (content address / integrity check)",
        ),
    )


def downgrade() -> None:
    """Drop the stored content columns (the bytes are lost)."""
    op.drop_column("documents", "content_sha256")
    op.drop_column("documents", "content")
