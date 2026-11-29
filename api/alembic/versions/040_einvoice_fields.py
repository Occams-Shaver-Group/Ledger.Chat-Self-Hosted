"""040_einvoice_fields — the fields an EN 16931 document needs.

Revision ID: 040
Revises: 039 (the contact entity scope)
Create Date: 2026-11-29

F64-2a: three nullable invoice columns the standard asks for and this ledger
did not hold. All additive; no existing row changes meaning.

* ``buyer_reference``      — BT-10. Optional in EN 16931 core; required for a
  Factur-X document (the French mandate expects a buyer reference).
* ``payment_means_code``   — BT-81, UNTIDD 4461 (30 = credit transfer,
  58 = SEPA credit transfer). Emitted when present, never invented.
* ``vat_exemption_reason`` — BT-120, required when a line carries VAT
  category E.

Downgrade drops the three columns; nothing else depends on them.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "040"
down_revision: Union[str, None] = "039"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "invoices",
        sa.Column(
            "buyer_reference",
            sa.String(length=100),
            nullable=True,
            comment="BT-10 buyer reference (F64-2a)",
        ),
    )
    op.add_column(
        "invoices",
        sa.Column(
            "payment_means_code",
            sa.String(length=3),
            nullable=True,
            comment="BT-81 payment means, UNTIDD 4461 (e.g. '30')",
        ),
    )
    op.add_column(
        "invoices",
        sa.Column(
            "vat_exemption_reason",
            sa.String(length=500),
            nullable=True,
            comment="BT-120 exemption reason, required for a VAT category E line",
        ),
    )


def downgrade() -> None:
    op.drop_column("invoices", "vat_exemption_reason")
    op.drop_column("invoices", "payment_means_code")
    op.drop_column("invoices", "buyer_reference")
