"""Give the four financial-act tables a ``created_by`` actor (T5a).

``transactions``, ``postings``, ``invoices`` and ``credit_notes`` carried only
``created_at``, so "who posted this?" had no answer in the schema.  This adds
the actor column, the FK to ``users`` and the index a lookup by person needs.

NO BACKFILL, DELIBERATELY
-------------------------
Every existing row is written with ``created_by = NULL``.  There is no actor
to invent: the timestamp says when a row was written, never who wrote it, and
choosing a user -- the single owner, the most recent login, the migration's
runner -- would put a false name on a real financial document.  NULL means
exactly what it says: no recorded actor.  New rows are stamped by the
``before_flush`` hook in ``src/tenancy/attribution.py`` when a request has an
actor, and stay NULL when the writer is a scheduler or an importer.

``created_by`` is nullable for the same reason ``entity_id`` is: one schema
serves self-hosted, and ``ON DELETE SET NULL`` keeps the financial row when
the person's account is removed -- the document matters, the account does not.

Revision ID: 055
Revises: 054
Create Date: 2026-12-02
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "055"
down_revision: Union[str, None] = "054"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The four tables from docs/contracts/T5a-attribution.md.  Nothing else gains
#: the column: ``invoice_lines`` and ``vat_lines`` inherit their parent's actor
#: through ``invoice_id``/``posting_id`` and are not independently attributed.
TABLES: tuple[str, ...] = (
    "credit_notes",
    "invoices",
    "postings",
    "transactions",
)


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN created_by UUID")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_created_by_users "
            "FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL"
        )
        op.execute(f"CREATE INDEX ix_{table}_created_by ON {table} (created_by)")
        # No backfill: see the module docstring.  The column starts NULL.


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP INDEX IF EXISTS ix_{table}_created_by")
        op.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS fk_{table}_created_by_users"
        )
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS created_by")
