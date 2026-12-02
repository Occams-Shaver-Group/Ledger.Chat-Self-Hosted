"""Give the six remaining ledger tables the ``entity_id`` column (T3b).

T3 worked at module level, so each of these looked covered by a parent model
in the same file that already carried ``entity_id``: ``Invoice.entity_id`` was
taken to cover ``invoice_lines`` and ``credit_notes``.  It does not.  The
tripwire only sees the tables a statement actually names, so a directly
queried child without the column is an unfilterable read and an
unconstrainable write.  These six are the ledger's hot path -- ``postings``
is the double-entry rows themselves and ``vat_lines`` is what the 9-box
return sums.

The column is nullable because one schema serves self-hosted, where NULL is
the legacy global book.  Under ``DEPLOYMENT_MODE=cloud`` the tripwire treats
NULL as a violation (TENANCY-ISOLATION §4d); the column does not encode that.

BACKFILL, AND WHY IT IS THIS SMALL
----------------------------------
The migration only attributes rows when attribution is unambiguous: if
``entities`` holds exactly one row, every existing row in these six tables is
stamped with that entity's id.  Otherwise the rows stay NULL.  Guessing which
company an unattributed posting belongs to would corrupt the double-entry
books more thoroughly than leaving it visibly unscoped, and NULL means exactly
that -- unscoped and visible, never guessed.  The guard is evaluated in the
same UPDATE statement, so the decision is made from the data as it is at
migration time rather than from an assumption in this file.  Re-running is a
no-op for already-attributed rows (``WHERE entity_id IS NULL``).

Revision ID: 054
Revises: 053
Create Date: 2026-12-02
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "054"
down_revision: Union[str, None] = "053"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The six tables from docs/contracts/T3b-entity-scope-remaining.md.  The six
#: that legitimately stay unscoped (approval_settings, users, entities,
#: tax_jurisdictions, bug_reports, sandbox_redemptions) are NOT here.
TABLES: tuple[str, ...] = (
    "bank_transactions",
    "credit_notes",
    "invoice_lines",
    "ledger_outbox",
    "postings",
    "vat_lines",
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
