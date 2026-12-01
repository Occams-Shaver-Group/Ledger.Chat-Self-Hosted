"""Approval mode names describe the signer, not an automated decision.

Revision ID: 050
Revises: 049
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "050"
down_revision: Union[str, None] = "049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MODES = ("not_required", "self_authorised", "auto", "single", "dual", "triple")


def upgrade() -> None:
    op.execute(
        "ALTER TABLE approval_requests DROP CONSTRAINT IF EXISTS ck_approval_requests_mode"
    )
    op.create_check_constraint(
        "ck_approval_requests_mode",
        "approval_requests",
        "approval_mode = ANY(ARRAY["
        + ", ".join(repr(mode) for mode in MODES)
        + "])",
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE approval_requests DROP CONSTRAINT IF EXISTS ck_approval_requests_mode"
    )
    op.create_check_constraint(
        "ck_approval_requests_mode",
        "approval_requests",
        "approval_mode = ANY(ARRAY['auto', 'single', 'dual', 'triple'])",
    )
