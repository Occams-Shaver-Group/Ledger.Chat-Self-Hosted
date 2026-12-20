"""064_cmif_import_and_migration_mode — CMIF staging + migration_mode switch.

Revision ID: 064
Revises: 063 (year-end audit events)

Contract F1: add ``entities.migration_mode`` (the entity-scoped cutover
switch that bypasses posting approval/counterparty/duplicate gates) and the
``cmif_import_batches`` staging table that records a parsed CMIF CSV bundle
without writing anything to the live ledger.

Additive: no existing row changes meaning. Downgrade drops the indexes and
table, then the entities column.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "064"
down_revision: Union[str, None] = "063"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VALID_CMIF_IMPORT_STATUSES = ("staged", "failed")


def upgrade() -> None:
    """Add migration_mode to entities and create the CMIF staging table."""
    op.add_column(
        "entities",
        sa.Column(
            "migration_mode",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment=(
                "Cutover mode: bypass posting gates during a Mode A migration"
            ),
        ),
    )

    op.create_table(
        "cmif_import_batches",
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
            comment="The single entity this staged import belongs to",
        ),
        sa.Column(
            "status",
            sa.String(length=10),
            server_default=sa.text("'staged'"),
            nullable=False,
            comment="Import lifecycle: staged | failed",
        ),
        sa.Column(
            "source_platform",
            sa.String(length=30),
            nullable=False,
            comment="Source accounting platform (e.g. sage, xero)",
        ),
        sa.Column(
            "cutover_date",
            sa.Date(),
            nullable=False,
            comment="Date the opening balances are struck",
        ),
        sa.Column(
            "currency",
            sa.String(length=3),
            nullable=False,
            comment="Entity base currency for the import",
        ),
        sa.Column(
            "manifest_hash",
            sa.String(length=64),
            nullable=True,
            comment="SHA-256 of the source manifest.json, when present",
        ),
        sa.Column(
            "freeze_proof_hash",
            sa.String(length=64),
            nullable=True,
            comment="SHA-256 proving the source was frozen before extraction",
        ),
        sa.Column(
            "bundle_sha256",
            sa.String(length=64),
            nullable=False,
            comment="Deterministic SHA-256 over the recognised CSV files",
        ),
        sa.Column(
            "counts",
            sa.JSON(),
            nullable=True,
            comment="Per-file row counts and tier summaries",
        ),
        sa.Column(
            "staged_bundle",
            sa.JSON(),
            nullable=False,
            comment=(
                "Canonical parsed rows: {'files': {filename: [{header: value}]}}"
            ),
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="User who staged the import; NULL if the user is deleted",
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
            ["created_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "entity_id",
            "bundle_sha256",
            name="uq_cmif_import_batches_entity_bundle",
        ),
        sa.CheckConstraint(
            f"status = ANY(ARRAY[{', '.join(repr(s) for s in VALID_CMIF_IMPORT_STATUSES)}])",
            name="ck_cmif_import_batches_status",
        ),
    )
    op.create_index(
        "ix_cmif_import_batches_entity_id",
        "cmif_import_batches",
        ["entity_id"],
    )
    op.create_index(
        "ix_cmif_import_batches_created_at",
        "cmif_import_batches",
        ["created_at"],
    )


def downgrade() -> None:
    """Drop the CMIF staging table and the migration_mode column."""
    op.drop_index(
        "ix_cmif_import_batches_created_at",
        table_name="cmif_import_batches",
    )
    op.drop_index(
        "ix_cmif_import_batches_entity_id",
        table_name="cmif_import_batches",
    )
    op.drop_table("cmif_import_batches")
    op.drop_column("entities", "migration_mode")
