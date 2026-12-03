"""064_transaction_mirror_hub — an entry names the account its money moved through.

Revision ID: 064
Revises: 063 (document entity attribution)
Create Date: 2026-12-03

WHY THIS EXISTS
---------------
``build_formance_postings`` paired debit and credit legs greedily, so a
marketplace payout mirrored as ``2210 -> 5000`` and ``2210 -> 4900``: the
VAT account "paid" the fees and the refunds. Every balance was right and the
story was false (F3 in ``docs/investigation/FORMANCE-COVERAGE.md``). No
ordering fixes it — revenue + VAT against settlement + fees + refunds always
exhausts one credit across two debits.

The fix is a declared hub: the account the money actually moved through. The
column stores that declaration with the entry, because the mirror is built
from the ROW (at posting time, and again by ``verify_parity``) long after the
caller that knew the settlement account has gone. It is a code, not a
foreign key, for the same reason ``Posting.asset`` is a string: the mirror
maps account ids to codes to write Formance addresses, and a code that no
longer resolves must be a refusal, not a silent join.

WHY NULLABLE WITH NO BACKFILL
-----------------------------
NULL means "pair greedily" — literally what every row written before this
revision was mirrored with. Backfilling a hub would re-narrate history on a
guess, which is the one outcome this slice refuses; the declaration takes
effect on the next mirror of a row that carries it, and old rows keep the
postings they already have.

DOWNGRADE
---------
Drops the column. The entry's own legs and the postings already written are
the truth; this column only governs how the mirror NARRATES them, so
restoring the pre-064 schema loses no amount, account or balance — it
restores greedy pairing, which is exactly the older state.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "064"
down_revision: Union[str, None] = "063"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the declared mirror hub (nullable, no backfill, no index)."""
    op.add_column(
        "transactions",
        sa.Column(
            "mirror_hub_account_code",
            sa.String(length=10),
            nullable=True,
            comment=(
                "F3: the account code the entry's money actually moved "
                "through; the Formance mirror posts every other leg against "
                "it. NULL = greedy pairing (every pre-F3 row)."
            ),
        ),
    )


def downgrade() -> None:
    """Drop the declared mirror hub (restores greedy pairing)."""
    op.drop_column("transactions", "mirror_hub_account_code")
