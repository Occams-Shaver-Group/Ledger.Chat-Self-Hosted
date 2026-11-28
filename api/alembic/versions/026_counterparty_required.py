"""026_counterparty_required — a purchase that names nobody cannot post.

Revision ID: 026
Revises: 025
Create Date: 2026-11-28

The live gap (F46, second pass): a phone bill message produced a
Telephone & Internet draft with no counterparty, and the preview approved it
because the orchestrator's contact step was "best-effort — a failure degrades
to a draft WITHOUT a contact, never a blocked transaction". That is right for a
failure to *find* a contact and wrong for a missing one.

The requirement is recorded on the row rather than guessed at posting time from
account classes: payroll and VAT journals carry expense legs and legitimately
have no counterparty, so "Expense on the row" cannot tell a phone bill from a
wage run. The capturer says what it captured.

Nothing is backfilled: existing journals stay unflagged, and the rows where a
counterparty was genuinely missing are already visible as `contact_id IS NULL`
in the account drill-down, with a "set" button.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "026"
down_revision: Union[str, None] = "025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column(
            "counterparty_required",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment=(
                "Captured as a purchase or sale with no counterparty named; "
                "may not post until one is recorded (F46)"
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("transactions", "counterparty_required")
