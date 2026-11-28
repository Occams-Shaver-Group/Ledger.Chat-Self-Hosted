"""022_scheduled_report_runs — record what the runner did (Finding 30).

Revision ID: 022
Revises: 021
Create Date: 2026-11-28

A scheduled report used to be a row nobody read. The runner now claims a due
row, generates the report and (when SMTP is configured) mails it, so the row
needs somewhere to say what actually happened — ``sent``, ``generated``,
``no_mailer`` or ``failed`` — plus the error text and an attempt count. A
schedule that has never run keeps NULL in all four columns, which is how the
API tells "never attempted" from "attempted and skipped".
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "022"
down_revision: Union[str, None] = "021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "scheduled_reports",
        sa.Column(
            "last_run",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the runner last attempted this schedule",
        ),
    )
    op.add_column(
        "scheduled_reports",
        sa.Column(
            "last_status",
            sa.String(length=20),
            nullable=True,
            comment="Outcome of the last attempt: sent|generated|no_mailer|failed",
        ),
    )
    op.add_column(
        "scheduled_reports",
        sa.Column(
            "last_error",
            sa.Text(),
            nullable=True,
            comment="Why the last attempt failed, or why it was not sent",
        ),
    )
    op.add_column(
        "scheduled_reports",
        sa.Column(
            "run_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Attempts recorded by the runner",
        ),
    )


def downgrade() -> None:
    op.drop_column("scheduled_reports", "run_count")
    op.drop_column("scheduled_reports", "last_error")
    op.drop_column("scheduled_reports", "last_status")
    op.drop_column("scheduled_reports", "last_run")
