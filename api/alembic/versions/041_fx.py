"""041_fx — a foreign document, posted in the entity's base currency.

Revision ID: 041
Revises: 040 (the e-invoice fields)
Create Date: 2026-11-30

F64-3a, Contract ``docs/loop/f64/CONTRACT-F64-3.md``. Three nullable columns;
no existing row changes meaning.

* ``transactions.exchange_rate_e8`` — base minor units per document minor
  unit × 1e8 (GBP base, EUR document at £0.85/€ -> 85_000_000). NULL on a
  transaction means it was posted in the entity's currency (the pre-FX rows
  and every new same-currency row).
* ``transactions.base_currency`` — the entity's currency at journal time.
  A snapshot: changing the entity's currency later must not restate history.
* ``invoices.exchange_rate_e8`` — the rate the invoice was approved at; NULL
  for a same-currency invoice.

``postings.debit_amount`` / ``credit_amount`` are base minor units by
definition (they already were for every same-currency row, so no row is
rewritten).

Downgrade drops the three columns; nothing else depends on them.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "041"
down_revision: Union[str, None] = "040"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "transactions",
        sa.Column(
            "exchange_rate_e8",
            sa.BigInteger(),
            nullable=True,
            comment=(
                "F64-3: base minor per document minor × 1e8; NULL = the "
                "journal is in the entity's own currency"
            ),
        ),
    )
    op.add_column(
        "transactions",
        sa.Column(
            "base_currency",
            sa.String(length=3),
            nullable=True,
            comment=(
                "F64-3: the entity's currency when the journal was created "
                "(snapshot; NULL = legacy pre-FX row)"
            ),
        ),
    )
    op.add_column(
        "invoices",
        sa.Column(
            "exchange_rate_e8",
            sa.BigInteger(),
            nullable=True,
            comment=(
                "F64-3: the rate the invoice was approved at, base minor per "
                "document minor × 1e8; NULL = same-currency invoice"
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("invoices", "exchange_rate_e8")
    op.drop_column("transactions", "base_currency")
    op.drop_column("transactions", "exchange_rate_e8")
