"""020_vat_return_submission_columns — add the missing MTD columns.

Revision ID: 020
Revises: 019
Create Date: 2026-11-28

The ORM declares four HMRC-submission columns on ``vat_returns`` that no
migration ever created (``submission_id``, ``correlation_id``,
``submission_status``, ``hmrc_receipt``). Every ORM read of the table —
including the selectin load of a period's returns — failed on Postgres
with ``column vat_returns.submission_id does not exist``, so a VAT return
could not be calculated at all on a migrated database. Adds the columns
and the index the model declares, all nullable, so existing rows are
untouched.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "020"
down_revision: Union[str, None] = "019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    sa.Column(
        "submission_id",
        sa.String(length=100),
        nullable=True,
        comment="HMRC MTD submission ID / receipt ID",
    ),
    sa.Column(
        "correlation_id",
        sa.String(length=100),
        nullable=True,
        comment="HMRC correlation ID from fraud-prevention headers",
    ),
    sa.Column(
        "submission_status",
        sa.String(length=30),
        nullable=True,
        comment="HMRC submission status: pending|accepted|rejected",
    ),
    sa.Column(
        "hmrc_receipt",
        sa.String(),
        nullable=True,
        comment="Full HMRC submission receipt JSON",
    ),
)


def upgrade() -> None:
    """Add the four submission columns + the submission_id index."""
    for column in _COLUMNS:
        op.add_column("vat_returns", column)
    op.create_index(
        "ix_vat_returns_submission_id", "vat_returns", ["submission_id"]
    )


def downgrade() -> None:
    """Drop the submission columns and their index."""
    op.drop_index("ix_vat_returns_submission_id", table_name="vat_returns")
    for column in reversed(_COLUMNS):
        op.drop_column("vat_returns", column.name)
