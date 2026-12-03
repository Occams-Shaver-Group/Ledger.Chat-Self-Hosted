"""063_document_entity_attribution — every document belongs to one company.

Revision ID: 063
Revises: 062 (stock receipt journal)
Create Date: 2026-12-03

WHY THIS EXISTS
---------------
`Document` has carried ``entity_id`` since 053, but the document routes
declared ``scope="tenant"`` and nothing stamped the column, so documents were
tenant-wide by decision (``docs/contracts/T7-trust-boundary.md`` §5).  The
owner reversed that decision: a document is a row of one company's books, so
creation now names an entity, every document route binds it, and a document
from another entity is a 404.  New rows are attributed by the service; this
migration attributes what already exists.

THE BACKFILL, AND WHY IT IS THIS SMALL
--------------------------------------
The rule is attribution only when it is unambiguous: if ``entities`` holds
exactly one ACTIVE row, every NULL document is that company's.  ``is_active``
is the model's soft-delete flag (``src/models/entity.py``); a soft-deleted
company is not a company to attribute a live document to, so it does not
count.  Zero or several active entities means the database cannot say whose
the rows are: they stay NULL.

That is not a gap to paper over.  NULL is the legacy/global book's own scope
(one schema serves self-hosted), it is the value the column was designed to
carry, and a scoped read never shows those rows -- they are visibly
unattributed rather than guessed into somebody's books.  Guessing is the one
outcome that would corrupt a ledger silently.

THE NOTICE
----------
A migration that leaves rows unattributed must say so in the operator's
terminal, with the count, because "upgrade succeeded" otherwise reads as "all
documents are fixed".  ``print`` rather than a logger: Alembic's logging
configuration belongs to the caller's ``alembic.ini``, and a notice this
slice promises must not depend on a log level the operator did not set.

DOWNGRADE
---------
Deliberately a no-op.  The column predates this revision (053 owns its
lifecycle), and clearing the attribution would destroy provenance this
migration only added where it was provable -- there is no older state to
restore, only data to lose.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "063"
down_revision: Union[str, None] = "062"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Stamp every unattributed document with the single active entity's id.
#: The guard is evaluated in the same statement, from the data as it is at
#: migration time -- not from an assumption made in this file.  Re-running is
#: a no-op for already-attributed rows.
ATTRIBUTE_WHEN_UNAMBIGUOUS = """
UPDATE documents
   SET entity_id = (SELECT id FROM entities WHERE is_active LIMIT 1)
 WHERE entity_id IS NULL
   AND (SELECT count(*) FROM entities WHERE is_active) = 1
"""

#: What the notice reports: how many document rows are still unattributed.
REMAINING_UNATTRIBUTED = "SELECT count(*) FROM documents WHERE entity_id IS NULL"


def upgrade() -> None:
    """Attribute NULL documents when exactly one active entity exists."""
    op.execute(ATTRIBUTE_WHEN_UNAMBIGUOUS)

    remaining = op.get_bind().execute(sa.text(REMAINING_UNATTRIBUTED)).scalar() or 0
    if remaining:
        active = (
            op.get_bind()
            .execute(sa.text("SELECT count(*) FROM entities WHERE is_active"))
            .scalar()
            or 0
        )
        print(
            "063_document_entity_attribution: "
            f"{remaining} document row(s) left unattributed "
            f"({active} active entit{'y' if active == 1 else 'ies'}); "
            "they stay NULL (the legacy/global scope) and are invisible to "
            "every entity-scoped read. Attribute them deliberately.",
            flush=True,
        )


def downgrade() -> None:
    """No-op: 053 owns the column and attribution must not be un-proven."""
