"""036_jurisdiction_and_tax — an entity can say where and how it is taxed.

Revision ID: 036
Revises: 035
Create Date: 2026-11-29

F63 phase 0. Until now ``framework`` was CHECKed to ``uk-gaap|ifrs``, so a US
company could not be expressed at all, and nothing could say "this company
collects sales tax in Ohio". Three columns on ``entities`` carry the scoping
facts (``country`` stays the printed postal country, free text):

* ``jurisdiction``     — ISO 3166-1 alpha-2 (GB | US | an EU member),
* ``tax_system``       — vat | sales_tax | none,
* ``accounting_basis`` — accrual | cash.

All three are NOT NULL with a UK default, so an existing client that knows
nothing about them keeps working unchanged: a UK company behaves exactly as
before.

The framework CHECK is dropped and recreated to admit ``us-gaap``.

``tax_jurisdictions`` holds the rates a state-and-local sales tax needs
(``rate_bp`` in basis points so 8.25% is 825, never a float) and
``entity_tax_registrations`` joins an entity to the jurisdictions it is
registered in. A registration RESTRICTs deletion of its jurisdiction — a rate
row someone is registered under must not vanish — while deleting the entity
CASCADEs its registrations, because they are its own facts.

Both tables start empty, so only ``entities`` needs a backfill. The columns are
added nullable, backfilled, then made NOT NULL, which is safe on a table with
rows.

Downgrade drops both tables and the three columns, and restores the old
two-value framework CHECK.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "036"
down_revision: Union[str, None] = "035"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The three entity columns, in creation order: name, type, default, comment.
_ENTITY_COLUMNS = (
    (
        "jurisdiction",
        sa.CHAR(length=2),
        "'GB'",
        "ISO 3166-1 alpha-2 country code",
    ),
    (
        "tax_system",
        sa.String(length=16),
        "'vat'",
        "Tax system: vat|sales_tax|none",
    ),
    (
        "accounting_basis",
        sa.String(length=8),
        "'accrual'",
        "Accounting basis: accrual|cash",
    ),
)

_FRAMEWORK_CHECK_NEW = "framework = ANY(ARRAY['uk-gaap', 'ifrs', 'us-gaap'])"
_FRAMEWORK_CHECK_OLD = "framework = ANY(ARRAY['uk-gaap', 'ifrs'])"


def upgrade() -> None:
    """Add the jurisdiction/tax columns, widen the framework CHECK, create the
    two tax tables."""
    # 1. The three scoping columns — nullable first, so the backfill is real
    #    and a table with rows cannot fail the NOT NULL.
    for name, type_, _default, comment in _ENTITY_COLUMNS:
        op.add_column(
            "entities",
            sa.Column(name, type_, nullable=True, comment=comment),
        )

    # 2. Backfill existing rows: a UK company, on VAT, on an accrual basis.
    op.execute(
        "UPDATE entities SET "
        "jurisdiction = COALESCE(jurisdiction, 'GB'), "
        "tax_system = COALESCE(tax_system, 'vat'), "
        "accounting_basis = COALESCE(accounting_basis, 'accrual')"
    )

    # 3. Now they can be NOT NULL, with the default an old client relies on.
    for name, type_, default, _comment in _ENTITY_COLUMNS:
        op.alter_column(
            "entities",
            name,
            existing_type=type_,
            nullable=False,
            server_default=sa.text(default),
        )

    # 4. us-gaap becomes a legal framework; the CHECK must say so.
    op.drop_constraint("ck_entities_framework", "entities", type_="check")
    op.create_check_constraint(
        "ck_entities_framework", "entities", _FRAMEWORK_CHECK_NEW
    )
    op.create_check_constraint(
        "ck_entities_jurisdiction",
        "entities",
        "jurisdiction ~ '^[A-Z]{2}$'",
    )
    op.create_check_constraint(
        "ck_entities_tax_system",
        "entities",
        "tax_system = ANY(ARRAY['vat', 'sales_tax', 'none'])",
    )
    op.create_check_constraint(
        "ck_entities_accounting_basis",
        "entities",
        "accounting_basis = ANY(ARRAY['accrual', 'cash'])",
    )

    # 5. The rates a state-and-local sales tax needs.
    op.create_table(
        "tax_jurisdictions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "country",
            sa.CHAR(length=2),
            nullable=False,
            comment="ISO 3166-1 alpha-2 country code",
        ),
        sa.Column(
            "state",
            sa.String(length=8),
            nullable=True,
            comment="e.g. 'OH'; NULL for a country-level rate",
        ),
        sa.Column(
            "locality",
            sa.String(length=64),
            nullable=True,
            comment="e.g. 'Columbus'",
        ),
        sa.Column(
            "label",
            sa.String(length=120),
            nullable=False,
            comment="'Ohio state + local (blended)'",
        ),
        sa.Column(
            "rate_bp",
            sa.Integer(),
            nullable=False,
            comment="Basis points: 2000 = 20%, 825 = 8.25%",
        ),
        sa.Column(
            "recoverable",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="Whether tax paid under this jurisdiction is reclaimable",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    # NULL-permissive UNIQUE would let the UK rows (state NULL) duplicate.
    op.create_index(
        "ux_tax_jurisdictions_scope",
        "tax_jurisdictions",
        [
            "country",
            sa.text("COALESCE(state, '')"),
            sa.text("COALESCE(locality, '')"),
            "label",
        ],
        unique=True,
    )

    # 6. Which jurisdictions an entity is registered in.
    op.create_table(
        "entity_tax_registrations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("entities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "tax_jurisdiction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tax_jurisdictions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "registration_number",
            sa.String(length=64),
            nullable=True,
            comment="State sales-tax permit / VAT number in that jurisdiction",
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "entity_id",
            "tax_jurisdiction_id",
            name="uq_entity_tax_registrations_entity_jurisdiction",
        ),
    )


def downgrade() -> None:
    """Drop both tables, the three columns, and restore the old CHECK."""
    op.drop_table("entity_tax_registrations")
    op.drop_index("ux_tax_jurisdictions_scope", table_name="tax_jurisdictions")
    op.drop_table("tax_jurisdictions")

    op.drop_constraint(
        "ck_entities_accounting_basis", "entities", type_="check"
    )
    op.drop_constraint("ck_entities_tax_system", "entities", type_="check")
    op.drop_constraint("ck_entities_jurisdiction", "entities", type_="check")
    op.drop_constraint("ck_entities_framework", "entities", type_="check")
    op.create_check_constraint(
        "ck_entities_framework", "entities", _FRAMEWORK_CHECK_OLD
    )

    for name, type_, _default, _comment in reversed(_ENTITY_COLUMNS):
        op.drop_column("entities", name)
