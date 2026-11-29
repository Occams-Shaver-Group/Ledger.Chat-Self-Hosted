"""038_line_jurisdiction — an invoice line can say which tax it carries.

Revision ID: 038
Revises: 037
Create Date: 2026-11-29

F63-4 defect 4: ``ck_invoice_lines_vat_rate`` pinned the four UK labels, so
19%, 21%, 23% and 8.25% could not be stored at all, and defect 1: the label
was re-parsed by a four-key map, turning every other rate into 0% silently.

Three additive columns and the CHECK goes:

* ``vat_rate_bp``          — the parsed rate in basis points, so arithmetic
  never re-parses text (nullable: pre-038 rows are backfilled below; no row
  may be left NULL by this migration).
* ``tax_jurisdiction_id``  — the US nexus row a line was taxed under, RESTRICT
  on delete (a rate row a signed invoice was taxed under must not vanish).
* ``reverse_charge``       — NOT NULL DEFAULT false, so every existing row is
  "not reverse charged", which is what it was.

``vat_rate`` widens from VARCHAR(10) to VARCHAR(120): a US line stores the
``tax_jurisdictions.label`` verbatim ("Ohio state + local (blended)"), which
does not fit in ten characters.

Backfill: ``20% -> 2000, 5% -> 500, 0% -> 0, exempt -> 0``. The migration then
COUNTS rows whose label is outside that set and raises if any exist — a silent
NULL would reintroduce exactly the guess this contract removes.

Downgrade restores the four-label CHECK and narrows ``vat_rate`` back to ten
characters. It FAILS LOUDLY (RuntimeError naming the labels) when any row now
holds a rate outside the four UK labels: deleting those rows to make a schema
change pass would throw away real invoices. Roll back on a copy, or correct
the rows deliberately first.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "038"
down_revision: Union[str, None] = "037"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The legacy labels and the basis points each one means (F63-2's table).
_BACKFILL = (("20%", 2000), ("5%", 500), ("0%", 0), ("exempt", 0))

_UK_LABELS_CHECK = (
    "vat_rate = ANY(ARRAY['20%', '5%', '0%', 'exempt'])"
)


def upgrade() -> None:
    """Add the three columns, drop the four-label CHECK, backfill basis points."""
    op.add_column(
        "invoice_lines",
        sa.Column(
            "vat_rate_bp",
            sa.Integer(),
            nullable=True,
            comment="The parsed rate in basis points (F63-4)",
        ),
    )
    op.add_column(
        "invoice_lines",
        sa.Column(
            "tax_jurisdiction_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="The sales-tax nexus row this line was taxed under (F63-4)",
        ),
    )
    op.create_foreign_key(
        "fk_invoice_lines_tax_jurisdiction",
        "invoice_lines",
        "tax_jurisdictions",
        ["tax_jurisdiction_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.add_column(
        "invoice_lines",
        sa.Column(
            "reverse_charge",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="VAT reverse charge: the recipient accounts for the tax",
        ),
    )
    op.alter_column(
        "invoice_lines",
        "vat_rate",
        existing_type=sa.String(length=10),
        type_=sa.String(length=120),
        existing_nullable=False,
        comment=(
            "Rate label: a percentage ('20%', '8.25%') or 'exempt'; for a "
            "US line, the tax_jurisdiction row's own label"
        ),
    )
    op.drop_constraint(
        "ck_invoice_lines_vat_rate", "invoice_lines", type_="check"
    )

    # ── Backfill the four legacy labels ─────────────────────────────
    cases = " ".join(
        f"WHEN '{label}' THEN {bp}" for label, bp in _BACKFILL
    )
    op.execute(
        sa.text(
            f"UPDATE invoice_lines SET vat_rate_bp = CASE vat_rate "
            f"{cases} ELSE NULL END"
        )
    )
    unmapped = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM invoice_lines WHERE vat_rate_bp IS NULL"
        )
    ).scalar_one()
    if unmapped:
        labels = op.get_bind().execute(
            sa.text(
                "SELECT DISTINCT vat_rate FROM invoice_lines "
                "WHERE vat_rate_bp IS NULL ORDER BY 1"
            )
        ).scalars().all()
        raise RuntimeError(
            f"038_line_jurisdiction: {unmapped} invoice line(s) hold a rate "
            f"outside the four legacy labels ({', '.join(map(repr, labels))}). "
            "This migration cannot guess their basis points; correct the rows "
            "or roll forward with a mapping that names each one."
        )


def downgrade() -> None:
    """Restore the four-label CHECK; refuse loudly if rows escaped it.

    A row holding 8.25% cannot be expressed by the old CHECK. The honest
    outcome is this RuntimeError, not deleting invoices to make the schema
    change pass.
    """
    outside = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM invoice_lines "
            "WHERE vat_rate NOT IN ('20%', '5%', '0%', 'exempt')"
        )
    ).scalar_one()
    if outside:
        labels = op.get_bind().execute(
            sa.text(
                "SELECT DISTINCT vat_rate FROM invoice_lines "
                "WHERE vat_rate NOT IN ('20%', '5%', '0%', 'exempt') ORDER BY 1"
            )
        ).scalars().all()
        raise RuntimeError(
            f"038_line_jurisdiction downgrade refused: {outside} invoice "
            f"line(s) hold a rate the four-label CHECK cannot express "
            f"({', '.join(map(repr, labels))}). Correct or archive those rows "
            "deliberately before downgrading."
        )

    op.create_check_constraint(
        "ck_invoice_lines_vat_rate", "invoice_lines", _UK_LABELS_CHECK
    )
    op.alter_column(
        "invoice_lines",
        "vat_rate",
        existing_type=sa.String(length=120),
        type_=sa.String(length=10),
        existing_nullable=False,
    )
    op.drop_constraint(
        "fk_invoice_lines_tax_jurisdiction", "invoice_lines", type_="foreignkey"
    )
    op.drop_column("invoice_lines", "reverse_charge")
    op.drop_column("invoice_lines", "tax_jurisdiction_id")
    op.drop_column("invoice_lines", "vat_rate_bp")
