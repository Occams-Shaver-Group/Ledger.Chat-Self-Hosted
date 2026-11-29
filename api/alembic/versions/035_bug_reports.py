"""035_bug_reports — an in-app bug report is a row before it is an issue.

Revision ID: 035
Revises: 034
Create Date: 2026-11-29

F62. The report is stored first so that a triage failure, a GitHub refusal or
a mail outage cannot lose it: the row is the record of what the owner sent and
what the gate decided.

Everything is nullable except the report itself — ``notes``, ``status`` and
``user_id``. A quarantined or held report has no issue number by definition,
and the screenshot is optional because the browser may not be able to render
one.

No backfill: the table starts empty.

Downgrade drops the table.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "035"
down_revision: Union[str, None] = "034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the bug report table and its two lookup indexes."""
    op.create_table(
        "bug_reports",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            comment=(
                "filed | quarantined | held — held means triage could not run, "
                "so nothing left the app"
            ),
        ),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column(
            "context",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="Console ring buffer, failed requests, route, versions",
        ),
        sa.Column(
            "screenshot",
            sa.LargeBinary(),
            nullable=True,
            comment="PNG of the view; kept here because the repo is public",
        ),
        sa.Column("screenshot_type", sa.String(length=40), nullable=True),
        sa.Column(
            "risk_score",
            sa.Float(),
            nullable=True,
            comment="JEV probability that this is instruction-shaped text",
        ),
        sa.Column("triage_layer", sa.String(length=20), nullable=True),
        sa.Column("triage_note", sa.Text(), nullable=True),
        sa.Column(
            "fingerprint",
            sa.String(length=64),
            nullable=True,
            comment="Normalised failure hash: duplicates comment, they do not multiply",
        ),
        sa.Column("issue_number", sa.Integer(), nullable=True),
        sa.Column("issue_url", sa.String(length=500), nullable=True),
        sa.Column("emailed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("transport_error", sa.Text(), nullable=True),
    )
    op.create_index("ix_bug_reports_fingerprint", "bug_reports", ["fingerprint"])
    op.create_index("ix_bug_reports_created_at", "bug_reports", ["created_at"])


def downgrade() -> None:
    """Drop the table and its indexes."""
    op.drop_index("ix_bug_reports_created_at", table_name="bug_reports")
    op.drop_index("ix_bug_reports_fingerprint", table_name="bug_reports")
    op.drop_table("bug_reports")
