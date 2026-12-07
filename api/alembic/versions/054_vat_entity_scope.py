"""054_vat_entity_scope — a VAT period reports one company's book.

Revision ID: 054
Revises: 053 (documents entity scope)
Create Date: 2026-12-06

Kolega finding M29: ``vat_periods`` and ``vat_returns`` had no company
scope, and ``VatService.calculate_return`` summed every posted/reversed
transaction in the date range. On a multi-entity deployment one company's
9-box return therefore reported every company's VAT; the create/list/
calculate routes accepted no entity either, so there was no way to ask for
anything narrower.

``entity_id UUID NULL REFERENCES entities(id) ON DELETE SET NULL`` plus a
lookup index on both tables. NULL is the legacy/unattributed scope — exactly
like documents (053), contacts (039), accounts (F18), transactions,
invoices (034) and bank accounts. ``SET NULL`` because a VAT period is a
historical statement: removing a company must not erase the periods it
already filed (and ``entities`` deletion is a soft delete anyway).

Backfill, in evidence order:

1. ``vat_periods`` follow the LEDGER: when exactly ONE company has posted or
   reversed transactions inside the period's date range, the period reported
   that company's book and is stamped with it. This is the strongest
   evidence and it survives a soft-deleted company (a historical period is
   still its book, not the remaining active one's).
2. Failing that, where exactly ONE active entity exists AND the range holds
   no company-stamped transactions at all (pre-entity legacy rows), stamp
   that entity — the only case where the old implicit resolution had one
   answer. A range with SEVERAL companies' transactions stays NULL: choosing
   one would move another company's return into a guessed book.
3. ``vat_returns`` follow their PERIOD — the period is authoritative for
   which book the return was calculated from. A return whose period stayed
   NULL stays NULL too: the two must agree.

``uq_vat_periods_entity_range`` makes "one period per company and date range"
structural, so a double-click cannot create two returns for one quarter.
Existing exact duplicates are collapsed first, keeping the newest row (and
its return) per ``(entity_id, start_date, end_date)`` — the same
keep-the-newest rule migration 019 applied to duplicate returns. A NULL
entity is not deduplicated: Postgres treats NULLs as distinct in a unique
index, and two unattributed periods do not prove they are the same company's.

The evidence date is ``transactions.effective_date`` (the invoice/business
date every row carries); a cash-scheme period whose rows were recorded inside
but dated outside the range simply falls through to rule 2, which is safe.

Downgrade drops the indexes, the FKs and the columns. The scope is then gone,
and with it the isolation — that is exactly the pre-054 behaviour.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "054"
down_revision: Union[str, None] = "053"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Step 1 — the period's ledger names its company, when it names exactly one.
_BACKFILL_FROM_TRANSACTIONS = """
UPDATE vat_periods period
   SET entity_id = (
           SELECT tx.entity_id
             FROM transactions tx
            WHERE tx.entity_id IS NOT NULL
              AND tx.status IN ('posted', 'reversed')
              AND tx.effective_date >= period.start_date
              AND tx.effective_date <= period.end_date
            GROUP BY tx.entity_id
           HAVING count(*) > 0
            LIMIT 1
       )
 WHERE period.entity_id IS NULL
   AND (
           SELECT count(DISTINCT tx.entity_id)
             FROM transactions tx
            WHERE tx.entity_id IS NOT NULL
              AND tx.status IN ('posted', 'reversed')
              AND tx.effective_date >= period.start_date
              AND tx.effective_date <= period.end_date
       ) = 1
"""

#: Step 2 — legacy rows with no company-stamped ledger: the single active
#: entity, and only when there is exactly one.
_BACKFILL_FROM_SINGLE_ACTIVE_ENTITY = """
UPDATE vat_periods period
   SET entity_id = (
           SELECT entities.id FROM entities
            WHERE entities.is_active = true
            LIMIT 1
       )
 WHERE period.entity_id IS NULL
   AND (
           SELECT count(*) FROM entities
            WHERE entities.is_active = true
       ) = 1
   AND NOT EXISTS (
           SELECT 1
             FROM transactions tx
            WHERE tx.entity_id IS NOT NULL
              AND tx.status IN ('posted', 'reversed')
              AND tx.effective_date >= period.start_date
              AND tx.effective_date <= period.end_date
       )
"""

#: Collapse exact duplicate periods, keeping the newest per company+range.
#: Their cascaded returns go too (the FK is ON DELETE CASCADE); a duplicate
#: period was a double-filing artifact, and two returns for one quarter are
#: the very thing 019 removed.
_DEDUPE_PERIODS = """
DELETE FROM vat_periods older
USING vat_periods newer
WHERE older.entity_id IS NOT NULL
  AND older.entity_id = newer.entity_id
  AND older.start_date = newer.start_date
  AND older.end_date = newer.end_date
  AND (older.created_at, older.id) < (newer.created_at, newer.id)
"""


def upgrade() -> None:
    """Add the company scope to periods and returns, and backfill it."""
    op.add_column(
        "vat_periods",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "The company whose book this period reports (Kolega M29); "
                "NULL = legacy/unattributed"
            ),
        ),
    )
    op.create_index("ix_vat_periods_entity_id", "vat_periods", ["entity_id"])
    op.create_foreign_key(
        "fk_vat_periods_entity_id_entities",
        "vat_periods",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column(
        "vat_returns",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Owning company, copied from the period (Kolega M29); "
                "NULL = legacy row"
            ),
        ),
    )
    op.create_index("ix_vat_returns_entity_id", "vat_returns", ["entity_id"])
    op.create_foreign_key(
        "fk_vat_returns_entity_id_entities",
        "vat_returns",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # ---- 1. Periods follow the ledger: exactly one company's posted or
    #         reversed rows inside the range names the book.
    op.execute(sa.text(_BACKFILL_FROM_TRANSACTIONS))

    # ---- 2. Legacy rows with no company-stamped ledger: the only active
    #         entity, and only when exactly one exists.
    op.execute(sa.text(_BACKFILL_FROM_SINGLE_ACTIVE_ENTITY))

    # ---- 3. Returns follow their period — the period is the evidence.
    #         A period left NULL leaves its return NULL too: they must agree.
    op.execute(
        sa.text(
            """
            UPDATE vat_returns
               SET entity_id = vat_periods.entity_id
              FROM vat_periods
             WHERE vat_returns.entity_id IS NULL
               AND vat_returns.period_id = vat_periods.id
               AND vat_periods.entity_id IS NOT NULL
            """
        )
    )

    # ---- 4. Make one period per company+range structural.
    op.execute(_DEDUPE_PERIODS)
    op.create_index(
        "uq_vat_periods_entity_range",
        "vat_periods",
        ["entity_id", "start_date", "end_date"],
        unique=True,
    )


def downgrade() -> None:
    """Drop the scope; every company's periods collapse back into one set."""
    op.drop_index("uq_vat_periods_entity_range", table_name="vat_periods")
    op.drop_constraint(
        "fk_vat_returns_entity_id_entities", "vat_returns", type_="foreignkey"
    )
    op.drop_index("ix_vat_returns_entity_id", table_name="vat_returns")
    op.drop_column("vat_returns", "entity_id")
    op.drop_constraint(
        "fk_vat_periods_entity_id_entities", "vat_periods", type_="foreignkey"
    )
    op.drop_index("ix_vat_periods_entity_id", table_name="vat_periods")
    op.drop_column("vat_periods", "entity_id")
