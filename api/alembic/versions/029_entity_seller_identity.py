"""029_entity_seller_identity — the seller's own address, on the entity.

Revision ID: 029
Revises: 028
Create Date: 2026-11-28

F52: ``InvoiceService.generate_pdf`` printed a hardcoded seller block — the
template's ``| default('Agentic Accounting Ltd')`` /
``| default('71-75 Shelton Street')`` literals — on every invoice, so the
document named a company that may not be the one keeping the books.

The seller identity now has one home: the entity (its name and VAT number
already lived there). These columns are NULL until someone fills them in;
the invoice renderer refuses to print a seller whose name / address_line1 /
city / postcode are missing, rather than falling back to a literal.
``country`` carries a server default so existing rows keep a sensible value.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "029"
down_revision: Union[str, None] = "028"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    ("address_line1", sa.String(length=255), "Seller address line 1 (printed on invoices)"),
    ("address_line2", sa.String(length=255), "Seller address line 2"),
    ("city", sa.String(length=100), "Seller city / post town"),
    ("postcode", sa.String(length=20), "Seller postcode"),
    ("company_number", sa.String(length=20), "Companies House registration number"),
    ("email", sa.String(length=255), "Seller contact email printed on invoices"),
    ("phone", sa.String(length=50), "Seller contact phone printed on invoices"),
)


def upgrade() -> None:
    """Add the nullable seller-identity columns to ``entities``."""
    for name, type_, comment in _COLUMNS:
        op.add_column(
            "entities",
            sa.Column(name, type_, nullable=True, comment=comment),
        )
    op.add_column(
        "entities",
        sa.Column(
            "country",
            sa.String(length=100),
            nullable=False,
            server_default=sa.text("'United Kingdom'"),
            comment="Seller country",
        ),
    )


def downgrade() -> None:
    """Drop the seller-identity columns (name and VAT number stay)."""
    op.drop_column("entities", "country")
    for name, _type, _comment in reversed(_COLUMNS):
        op.drop_column("entities", name)
