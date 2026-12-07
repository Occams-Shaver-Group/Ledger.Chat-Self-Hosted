"""056_bank_rule_entity_scope — a bank rule belongs to one company's book.

Revision ID: 056
Revises: 055 (recurring entity scope)
Create Date: 2026-12-07

Kolega BR-1: ``bank_rules`` carried no company scope, so ``apply_all_pending``
ran every active rule against every company's imported statement — a rule
written for one company's "TESCO" merchant categorized another company's
transactions. The scope now lives on the rule, exactly like bank accounts,
documents (053), VAT (054) and recurring templates (055), and rule
application resolves the bank account's company before selecting rules.

``entity_id UUID NULL REFERENCES entities(id) ON DELETE SET NULL`` plus a
lookup index. NULL is the legacy/unattributed rule (and the no-entity
deployment): application treats it as belonging to a NULL-scoped (legacy)
bank account only, never to every company.

Backfill: where ``entity_id IS NULL`` and exactly ONE active entity exists,
stamp it — those rules can only have meant that company. With zero or several
active entities they stay NULL: choosing one would be a guess, and the
owner/admin gate on an unattributed rule is the safe boundary until an
operator assigns it.

Downgrade drops the index, the FK and the column (the pre-056 behaviour: the
scope is gone, and with it the isolation).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "056"
down_revision: Union[str, None] = "055"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the entity scope, its SET NULL FK, the index, and backfill."""
    op.add_column(
        "bank_rules",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Company whose bank transactions this rule may categorize "
                "(Kolega BR-1); NULL = legacy/unattributed rule"
            ),
        ),
    )
    op.create_index("ix_bank_rules_entity_id", "bank_rules", ["entity_id"])
    op.create_foreign_key(
        "fk_bank_rules_entity_id_entities",
        "bank_rules",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Backfill: only when there is exactly one active entity — the only case
    # where the old implicit answer was unambiguous.
    op.execute(
        sa.text(
            """
            UPDATE bank_rules
               SET entity_id = (
                       SELECT entities.id FROM entities
                        WHERE entities.is_active = true
                        LIMIT 1
                   )
             WHERE entity_id IS NULL
               AND (
                       SELECT count(*) FROM entities
                        WHERE entities.is_active = true
                   ) = 1
            """
        )
    )


def downgrade() -> None:
    """Drop the scope and everything the upgrade added for it."""
    op.drop_constraint(
        "fk_bank_rules_entity_id_entities",
        "bank_rules",
        type_="foreignkey",
    )
    op.drop_index("ix_bank_rules_entity_id", table_name="bank_rules")
    op.drop_column("bank_rules", "entity_id")
