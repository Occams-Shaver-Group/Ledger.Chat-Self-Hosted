"""F71 chat audit trail; F72 entity-scoped VAT rate labels; demo addresses.

Revision ID: 049
Revises: 048
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "049"
down_revision: Union[str, None] = "048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


VAT_RATE_CHECK = r"vat_rate ~ '^[0-9]+(\.[0-9]{1,2})?%$' OR vat_rate = 'exempt'"
OPTIONAL_VAT_RATE_CHECK = f"vat_rate IS NULL OR {VAT_RATE_CHECK}"


def upgrade() -> None:
    op.create_table(
        "orchestrator_turns",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("session_id", sa.String(length=128), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("transaction_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("prev_hash", sa.String(length=64), nullable=True),
        sa.Column("hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["transaction_id"], ["transactions.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_orchestrator_turns_session_id",
        "orchestrator_turns",
        ["session_id"],
    )
    op.create_index(
        "ix_orchestrator_turns_user_id",
        "orchestrator_turns",
        ["user_id"],
    )
    op.create_index(
        "ix_orchestrator_turns_entity_id",
        "orchestrator_turns",
        ["entity_id"],
    )
    op.create_index(
        "ix_orchestrator_turns_transaction_id",
        "orchestrator_turns",
        ["transaction_id"],
    )
    op.create_index(
        "ix_orchestrator_turns_session_created",
        "orchestrator_turns",
        ["session_id", "created_at"],
    )

    op.execute("ALTER TABLE accounts DROP CONSTRAINT IF EXISTS ck_accounts_vat_rate")
    op.create_check_constraint(
        "ck_accounts_vat_rate", "accounts", OPTIONAL_VAT_RATE_CHECK
    )
    op.execute("ALTER TABLE vat_lines DROP CONSTRAINT IF EXISTS ck_vat_lines_rate")
    op.create_check_constraint("ck_vat_lines_rate", "vat_lines", VAT_RATE_CHECK)
    op.execute(
        "ALTER TABLE recurring_transactions DROP CONSTRAINT IF EXISTS ck_rt_vat_rate"
    )
    op.create_check_constraint(
        "ck_rt_vat_rate", "recurring_transactions", OPTIONAL_VAT_RATE_CHECK
    )

    # The EU seed used a descriptive label where the rate itself belongs.
    # Rename it only when the percentage label is not already present.
    op.execute(
        """
        UPDATE tax_jurisdictions AS t
           SET label = v.new_label
          FROM (VALUES
                  ('DE', 'EU standard — Germany', '19%'),
                  ('FR', 'EU standard — France', '20%'),
                  ('IE', 'EU standard — Ireland', '23%'),
                  ('NL', 'EU standard — Netherlands', '21%')
               ) AS v(country, old_label, new_label)
         WHERE t.country = v.country
           AND t.state IS NULL
           AND t.locality IS NULL
           AND t.label = v.old_label
           AND NOT EXISTS (
                 SELECT 1 FROM tax_jurisdictions x
                  WHERE x.country = t.country
                    AND x.state IS NULL
                    AND x.locality IS NULL
                    AND x.label = v.new_label
               )
        """
    )

    # Representative regional addresses for the three demo companies.
    op.execute(
        """
        UPDATE entities
           SET address_line1 = '1 Finsbury Avenue',
               city = 'London',
               postcode = 'EC2M 2PF'
         WHERE name = 'DEMO — UK Ltd'
        """
    )
    op.execute(
        """
        UPDATE entities
           SET address_line1 = 'Friedrichstraße 1',
               city = 'Berlin',
               postcode = '10117'
         WHERE name = 'DEMO — EU GmbH'
        """
    )
    op.execute(
        """
        UPDATE entities
           SET address_line1 = '1 Market Street',
               city = 'San Francisco',
               postcode = '94105'
         WHERE name = 'DEMO — US Inc.'
        """
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE recurring_transactions DROP CONSTRAINT IF EXISTS ck_rt_vat_rate"
    )
    op.create_check_constraint(
        "ck_rt_vat_rate",
        "recurring_transactions",
        "vat_rate IS NULL OR vat_rate = ANY(ARRAY['20%', '5%', '0%', 'exempt'])",
    )
    op.execute("ALTER TABLE vat_lines DROP CONSTRAINT IF EXISTS ck_vat_lines_rate")
    op.create_check_constraint(
        "ck_vat_lines_rate",
        "vat_lines",
        "vat_rate = ANY(ARRAY['20%', '5%', '0%', 'exempt'])",
    )
    op.execute("ALTER TABLE accounts DROP CONSTRAINT IF EXISTS ck_accounts_vat_rate")
    op.create_check_constraint(
        "ck_accounts_vat_rate",
        "accounts",
        "vat_rate IS NULL OR vat_rate = ANY(ARRAY['20%', '5%', '0%', 'exempt'])",
    )
    op.drop_index("ix_orchestrator_turns_session_created", table_name="orchestrator_turns")
    op.drop_index("ix_orchestrator_turns_transaction_id", table_name="orchestrator_turns")
    op.drop_index("ix_orchestrator_turns_entity_id", table_name="orchestrator_turns")
    op.drop_index("ix_orchestrator_turns_user_id", table_name="orchestrator_turns")
    op.drop_index("ix_orchestrator_turns_session_id", table_name="orchestrator_turns")
    op.drop_table("orchestrator_turns")
