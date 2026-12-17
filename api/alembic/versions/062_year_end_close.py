"""062_year_end_close — year-end close foundation tables and reference date.

Revision ID: 062
Revises: 061 (migration approval payload)

Year-end close needs a place to record the statutory filing periods, the
close lifecycle for each fiscal year, the per-entity posting lock, and the
generated accounts-pack files. This migration creates those four tables and
adds an optional ``entities.accounting_reference_date`` anchoring the
accounting periods (e.g. incorporation or first-period date).

A fiscal year close is unique per ``(entity_id, fiscal_year_end)`` while it
is active — a reopened close no longer blocks opening its successor — hence
the partial unique index on ``status <> 'reopened'``.

Additive: no existing row changes meaning. Downgrade drops the indexes and
tables in reverse dependency order, then the entities column.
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

VALID_CLOSE_STATUSES = ("open", "review", "closing", "closed", "reopened")


def upgrade() -> None:
    """Add the accounting reference date and create the year-end tables."""
    op.add_column(
        "entities",
        sa.Column(
            "accounting_reference_date",
            sa.Date(),
            nullable=True,
            comment=(
                "Reference date anchoring year-end accounting periods "
                "(e.g. incorporation or first period date)"
            ),
        ),
    )

    op.create_table(
        "filing_periods",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Owning accounting entity",
        ),
        sa.Column(
            "regime",
            sa.String(length=32),
            nullable=False,
            comment="Filing regime key (e.g. uk-companies-house, uk-hmrc)",
        ),
        sa.Column(
            "start_date",
            sa.Date(),
            nullable=False,
            comment="First day of the filing period",
        ),
        sa.Column(
            "end_date",
            sa.Date(),
            nullable=False,
            comment="Last day of the filing period",
        ),
        sa.Column(
            "label",
            sa.String(length=255),
            nullable=False,
            comment="Human-readable period label",
        ),
        sa.Column(
            "statutory_reference",
            sa.String(length=128),
            nullable=True,
            comment="External statutory reference / submission identifier",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "end_date >= start_date",
            name="ck_filing_periods_dates",
        ),
        sa.CheckConstraint(
            "length(trim(regime)) > 0",
            name="ck_filing_periods_regime_nonempty",
        ),
    )
    op.create_index(
        "ix_filing_periods_entity_id",
        "filing_periods",
        ["entity_id"],
    )
    op.create_index(
        "ix_filing_periods_entity_dates",
        "filing_periods",
        ["entity_id", "start_date", "end_date"],
    )

    op.create_table(
        "fiscal_year_closes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Owning accounting entity",
        ),
        sa.Column(
            "fiscal_year_start",
            sa.Date(),
            nullable=False,
            comment="First day of the fiscal year being closed",
        ),
        sa.Column(
            "fiscal_year_end",
            sa.Date(),
            nullable=False,
            comment="Last day of the fiscal year being closed",
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'open'"),
            nullable=False,
            comment="Close lifecycle: open|review|closing|closed|reopened",
        ),
        sa.Column(
            "retained_earnings_account_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Equity account receiving the year's result",
        ),
        sa.Column(
            "net_profit_minor",
            sa.BigInteger(),
            nullable=True,
            comment="Net profit for the year in base minor units",
        ),
        sa.Column(
            "closing_journal_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Journal that closed the year's P&L into retained earnings",
        ),
        sa.Column(
            "reversal_journal_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Journal that reopened the year's P&L balances",
        ),
        sa.Column(
            "pack_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
            comment="Version of the generated year-end pack",
        ),
        sa.Column(
            "pack_superseded_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the current pack version was superseded",
        ),
        sa.Column(
            "closed_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the close completed",
        ),
        sa.Column(
            "closed_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="User who completed the close",
        ),
        sa.Column(
            "reopened_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the close was reopened",
        ),
        sa.Column(
            "reopened_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="User who reopened the close",
        ),
        sa.Column(
            "reopen_reason",
            sa.Text(),
            nullable=True,
            comment="Why the close was reopened",
        ),
        sa.Column(
            "pack_manifest",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="Manifest of the generated year-end pack",
        ),
        sa.Column(
            "approval_request_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Approval request gating the close, if any",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["retained_earnings_account_id"],
            ["accounts.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["closing_journal_id"],
            ["transactions.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["reversal_journal_id"],
            ["transactions.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["closed_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["reopened_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["approval_request_id"],
            ["approval_requests.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "fiscal_year_end >= fiscal_year_start",
            name="ck_fiscal_year_closes_dates",
        ),
        sa.CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_CLOSE_STATUSES)}])",
            name="ck_fiscal_year_closes_status",
        ),
        sa.CheckConstraint(
            "pack_version > 0",
            name="ck_fiscal_year_closes_pack_version_positive",
        ),
    )
    op.create_index(
        "uq_fiscal_year_closes_entity_year_active",
        "fiscal_year_closes",
        ["entity_id", "fiscal_year_end"],
        unique=True,
        postgresql_where=sa.text("status <> 'reopened'"),
    )
    op.create_index(
        "ix_fiscal_year_closes_entity_id",
        "fiscal_year_closes",
        ["entity_id"],
    )
    op.create_index(
        "ix_fiscal_year_closes_status",
        "fiscal_year_closes",
        ["status"],
    )
    op.create_index(
        "ix_fiscal_year_closes_approval_request_id",
        "fiscal_year_closes",
        ["approval_request_id"],
    )

    op.create_table(
        "period_locks",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Owning accounting entity (one lock row per entity)",
        ),
        sa.Column(
            "locked_through",
            sa.Date(),
            nullable=True,
            comment="Posting is locked through this date (inclusive)",
        ),
        sa.Column(
            "close_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Close that set this lock, if any",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["close_id"],
            ["fiscal_year_closes.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("entity_id"),
    )
    op.create_index(
        "ix_period_locks_close_id",
        "period_locks",
        ["close_id"],
    )

    op.create_table(
        "year_end_pack_files",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "close_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Close that owns this pack file",
        ),
        sa.Column(
            "filename",
            sa.String(length=255),
            nullable=False,
            comment="Filename within the pack",
        ),
        sa.Column(
            "content_type",
            sa.String(length=127),
            nullable=False,
            comment="MIME type of the file",
        ),
        sa.Column(
            "bytes",
            sa.Integer(),
            nullable=False,
            comment="File size in bytes",
        ),
        sa.Column(
            "sha256",
            sa.String(length=64),
            nullable=False,
            comment="SHA-256 hex digest of the file content",
        ),
        sa.Column(
            "content",
            sa.LargeBinary(),
            nullable=True,
            comment="Inline file content; NULL when stored as an object",
        ),
        sa.Column(
            "object_key",
            sa.String(length=512),
            nullable=True,
            comment="Object-store key; NULL when stored inline",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["close_id"],
            ["fiscal_year_closes.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "close_id",
            "filename",
            name="uq_year_end_pack_files_close_filename",
        ),
        sa.CheckConstraint(
            "bytes >= 0",
            name="ck_year_end_pack_files_bytes_nonnegative",
        ),
        sa.CheckConstraint(
            "content IS NOT NULL OR object_key IS NOT NULL",
            name="ck_year_end_pack_files_has_storage",
        ),
        sa.CheckConstraint(
            "length(sha256) = 64",
            name="ck_year_end_pack_files_sha256_len",
        ),
    )


def downgrade() -> None:
    """Drop the year-end tables and the accounting reference date."""
    op.drop_table("year_end_pack_files")

    op.drop_index("ix_period_locks_close_id", table_name="period_locks")
    op.drop_table("period_locks")

    op.drop_index(
        "ix_fiscal_year_closes_approval_request_id",
        table_name="fiscal_year_closes",
    )
    op.drop_index(
        "ix_fiscal_year_closes_status",
        table_name="fiscal_year_closes",
    )
    op.drop_index(
        "ix_fiscal_year_closes_entity_id",
        table_name="fiscal_year_closes",
    )
    op.drop_index(
        "uq_fiscal_year_closes_entity_year_active",
        table_name="fiscal_year_closes",
    )
    op.drop_table("fiscal_year_closes")

    op.drop_index(
        "ix_filing_periods_entity_dates",
        table_name="filing_periods",
    )
    op.drop_index(
        "ix_filing_periods_entity_id",
        table_name="filing_periods",
    )
    op.drop_table("filing_periods")

    op.drop_column("entities", "accounting_reference_date")
