"""023_seed_report_templates — the five templates the runner can run.

Revision ID: 023
Revises: 022
Create Date: 2026-11-28

``report_templates`` was created empty and nothing ever seeded it, so
``POST /api/v1/reports/schedules`` could not succeed on any deployment and
``report.schedule`` from chat failed with "no template named …" no matter
what the user asked for (review finding 30). A schedule is a foreign key to
this table; without rows the runner has nothing to run.

The ids are derived from the name (uuid5) so the seed is deterministic and a
re-run is a no-op, and ``ON CONFLICT (name) DO NOTHING`` leaves an existing
row — including one an operator edited — untouched.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "023"
down_revision: Union[str, None] = "022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# name, display_name, description
TEMPLATES = [
    (
        "profit_and_loss",
        "Profit & Loss",
        "Revenue less expenses over a date range, with a prior-period comparison.",
    ),
    (
        "balance_sheet",
        "Balance Sheet",
        "Assets, liabilities and equity as at a date, including current-period profit.",
    ),
    (
        "trial_balance",
        "Trial Balance",
        "Every account with its debit and credit balance for a date range.",
    ),
    (
        "aged_ar",
        "Aged Receivables",
        "Outstanding customer invoices bucketed by age.",
    ),
    (
        "aged_ap",
        "Aged Payables",
        "Outstanding supplier bills bucketed by age.",
    ),
]


def upgrade() -> None:
    import uuid as _uuid

    bind = op.get_bind()
    for name, display_name, description in TEMPLATES:
        template_id = _uuid.uuid5(
            _uuid.NAMESPACE_URL, f"ledger.chat/report-templates/{name}"
        )
        bind.execute(
            sa.text(
                """
                INSERT INTO report_templates
                    (id, name, display_name, description, category,
                     parameters_schema)
                VALUES
                    (CAST(:id AS uuid), :name, :display_name, :description,
                     'financial', '{}'::jsonb)
                ON CONFLICT (name) DO NOTHING
                """
            ),
            {
                "id": template_id,
                "name": name,
                "display_name": display_name,
                "description": description,
            },
        )


def downgrade() -> None:
    bind = op.get_bind()
    for name, _display_name, _description in TEMPLATES:
        bind.execute(
            sa.text("DELETE FROM report_templates WHERE name = :name"),
            {"name": name},
        )
