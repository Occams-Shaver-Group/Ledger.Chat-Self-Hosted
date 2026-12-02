"""Give the fifteen directly-queried tables the ``entity_id`` column (T3).

These are the tables T1 found holding one company's data with no way to tell
which company: bank rules, documents, reconciliation sessions and matches,
recurring templates/transactions/invoices, VAT periods/returns/adjustments,
approval requests/steps, report templates/scheduled reports and chat memory
turns.  ``approval_settings`` is deliberately absent: the T2 taxonomy calls it
a deployment setting, not a company's data.

The column is nullable because one schema serves self-hosted, where NULL is
the legacy global book.  Under ``DEPLOYMENT_MODE=cloud`` the tripwire treats
NULL as a violation (TENANCY-ISOLATION §4d); the column does not encode that.

BACKFILL, AND WHY IT IS THIS SMALL
----------------------------------
The migration only attributes rows when attribution is unambiguous: if
``entities`` holds exactly one row, every existing row in these fifteen tables
is stamped with that entity's id.  Otherwise the rows stay NULL.  Guessing
which company an unattributed document or VAT period belongs to would corrupt
the books more thoroughly than leaving it visibly unscoped, and NULL means
exactly that -- unscoped and visible, never guessed.  The guard is evaluated
in the same UPDATE statement, so the decision is made from the data as it is
at migration time rather than from an assumption in this file.  Re-running is
a no-op for already-attributed rows (``WHERE entity_id IS NULL``).

Revision ID: 053
Revises: 052
Create Date: 2026-12-02
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "053"
down_revision: Union[str, None] = "052"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The fifteen tables from docs/contracts/T3-entity-scope.md.  approval_settings
#: is NOT here; it is tenant-level by the T2 taxonomy.
TABLES: tuple[str, ...] = (
    "bank_rules",
    "documents",
    "reconciliation_sessions",
    "reconciliation_matches",
    "recurring_templates",
    "recurring_transactions",
    "recurring_invoices",
    "vat_periods",
    "vat_returns",
    "vat_adjustments",
    "approval_requests",
    "approval_steps",
    "report_templates",
    "scheduled_reports",
    "chat_memory_turns",
)


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN entity_id UUID")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_entity_id_entities "
            "FOREIGN KEY (entity_id) REFERENCES entities(id) ON DELETE SET NULL"
        )
        op.execute(f"CREATE INDEX ix_{table}_entity_id ON {table} (entity_id)")
        # Guarded backfill: at most one entity -> every unattributed row is
        # that entity's; zero or several -> leave NULL (visible, not guessed).
        op.execute(
            f"UPDATE {table} SET entity_id = (SELECT id FROM entities LIMIT 1) "
            "WHERE entity_id IS NULL AND (SELECT count(*) FROM entities) = 1"
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP INDEX IF EXISTS ix_{table}_entity_id")
        op.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS fk_{table}_entity_id_entities"
        )
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS entity_id")
