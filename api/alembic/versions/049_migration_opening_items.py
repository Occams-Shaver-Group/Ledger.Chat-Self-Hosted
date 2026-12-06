"""049_migration_opening_items — Mode A cutover batches and opening items.

Revision ID: 049
Revises: 048 (sandbox redemptions)
Create Date: 2026-12-06

Contract F-MA-01 (``docs/loop/mode-a-cutover/CONTRACT-F-MA-01.md``).

Additive: ``migration_batches`` records one cutover per entity and the
equity clearing account its opening journals balance through;
``opening_items`` records the open AR/AP/bank facts carried across, each
linked to the posted two-leg journal that introduced it.  ``transactions``
gains an optional ``migration_batch_id`` so an opening journal can be traced
back to its batch.

No existing row changes meaning.  Downgrade drops the new index and column,
then the items table and the batches table (items first, because of the
``batch_id`` foreign key).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "049"
down_revision: Union[str, None] = "048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the batch and item tables, then link transactions to a batch."""
    op.create_table(
        "migration_batches",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=10),
            server_default=sa.text("'staged'"),
            nullable=False,
            comment="Batch lifecycle: staged | posted | reversed | failed",
        ),
        sa.Column("source_platform", sa.String(length=30), nullable=False),
        sa.Column("cutover_date", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("tax_basis", sa.String(length=10), nullable=True),
        sa.Column("manifest_hash", sa.String(length=64), nullable=True),
        sa.Column("freeze_proof_hash", sa.String(length=64), nullable=True),
        sa.Column("approval_name", sa.String(length=255), nullable=True),
        sa.Column(
            "approval_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("approval_scope", sa.Text(), nullable=True),
        sa.Column("approval_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "clearing_account_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column("counts", sa.JSON(), nullable=True),
        sa.Column(
            "idempotency_key",
            postgresql.UUID(as_uuid=True),
            nullable=False,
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
            ["clearing_account_id"], ["accounts.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_migration_batches_idempotency_key",
        ),
        sa.CheckConstraint(
            "status = ANY(ARRAY['staged', 'posted', 'reversed', 'failed'])",
            name="ck_migration_batches_status",
        ),
        sa.CheckConstraint(
            "tax_basis IS NULL OR tax_basis = ANY(ARRAY['accrual', 'cash'])",
            name="ck_migration_batches_tax_basis",
        ),
    )
    op.create_index(
        "ix_migration_batches_entity_id",
        "migration_batches",
        ["entity_id"],
    )

    op.create_table(
        "opening_items",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("source_system", sa.String(length=30), nullable=False),
        sa.Column("external_id", sa.String(length=128), nullable=False),
        sa.Column("contact_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "document_reference", sa.String(length=64), nullable=True
        ),
        sa.Column("issue_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("exchange_rate_e8", sa.BigInteger(), nullable=True),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("base_amount_minor", sa.Integer(), nullable=False),
        sa.Column("outstanding_minor", sa.Integer(), nullable=False),
        sa.Column("tax_code", sa.String(length=32), nullable=True),
        sa.Column("tax_amount_minor", sa.Integer(), nullable=True),
        sa.Column("tax_basis", sa.String(length=10), nullable=True),
        sa.Column(
            "bank_account_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column(
            "status",
            sa.String(length=10),
            server_default=sa.text("'open'"),
            nullable=False,
            comment="Item lifecycle: open | settled | void",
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
            ["batch_id"], ["migration_batches.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["contact_id"], ["contacts.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["bank_account_id"], ["accounts.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"], ["transactions.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "entity_id",
            "source_system",
            "external_id",
            name="uq_opening_items_entity_source_external",
        ),
        sa.CheckConstraint(
            "kind = ANY(ARRAY['ar_invoice', 'ar_credit', 'ap_bill', "
            "'ap_credit', 'bank_withdrawal', 'bank_deposit'])",
            name="ck_opening_items_kind",
        ),
        sa.CheckConstraint(
            "status = ANY(ARRAY['open', 'settled', 'void'])",
            name="ck_opening_items_status",
        ),
        sa.CheckConstraint(
            "tax_basis IS NULL OR tax_basis = ANY(ARRAY['accrual', 'cash'])",
            name="ck_opening_items_tax_basis",
        ),
        sa.CheckConstraint(
            "amount_minor > 0",
            name="ck_opening_items_amount_positive",
        ),
        sa.CheckConstraint(
            "base_amount_minor > 0",
            name="ck_opening_items_base_amount_positive",
        ),
        sa.CheckConstraint(
            "outstanding_minor >= 0",
            name="ck_opening_items_outstanding_non_negative",
        ),
        sa.CheckConstraint(
            "tax_amount_minor IS NULL OR tax_amount_minor >= 0",
            name="ck_opening_items_tax_amount_non_negative",
        ),
    )
    op.create_index(
        "ix_opening_items_entity_kind_due_date",
        "opening_items",
        ["entity_id", "kind", "due_date"],
    )
    op.create_index(
        "ix_opening_items_entity_contact_id",
        "opening_items",
        ["entity_id", "contact_id"],
    )
    op.create_index(
        "ix_opening_items_batch_id",
        "opening_items",
        ["batch_id"],
    )

    op.add_column(
        "transactions",
        sa.Column(
            "migration_batch_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Mode A cutover batch that produced this opening journal "
                "(F-MA-01); NULL for ordinary entries"
            ),
        ),
    )
    op.create_foreign_key(
        "fk_transactions_migration_batch_id",
        "transactions",
        "migration_batches",
        ["migration_batch_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_transactions_migration_batch_id",
        "transactions",
        ["migration_batch_id"],
    )


def downgrade() -> None:
    """Remove the transaction link, then the item and batch tables."""
    op.drop_index(
        "ix_transactions_migration_batch_id",
        table_name="transactions",
    )
    op.drop_constraint(
        "fk_transactions_migration_batch_id",
        "transactions",
        type_="foreignkey",
    )
    op.drop_column("transactions", "migration_batch_id")

    op.drop_index("ix_opening_items_batch_id", table_name="opening_items")
    op.drop_index(
        "ix_opening_items_entity_contact_id",
        table_name="opening_items",
    )
    op.drop_index(
        "ix_opening_items_entity_kind_due_date",
        table_name="opening_items",
    )
    op.drop_table("opening_items")

    op.drop_index(
        "ix_migration_batches_entity_id",
        table_name="migration_batches",
    )
    op.drop_table("migration_batches")
