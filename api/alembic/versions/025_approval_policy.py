"""025_approval_policy — an approval requirement nobody can satisfy is a dead end.

Revision ID: 025
Revises: 024
Create Date: 2026-11-28

The live defect this repairs: a £1,500 purchase created an approval request
with `total_levels = 2` on an account that has **one** user, and that user is
the requester — whom `approve_step` refuses to let approve. The request could
never be decided, so the transaction stayed in draft with no way forward.

Two things were wrong and both are fixed here and in the service:

1. The level count ignored how many independent approvers exist. It now cannot
   exceed them, and `solo_approver` records the case where none exist (the
   requester then supplies the only decision, on the record).
2. Requests created by the posting gate (`orchestrator._enforce_approval`) had
   no `approval_steps` rows at all, so even a valid approver would have hit
   `StepNotFoundError`. This migration gives every pending request the steps it
   should have had.

The migration also stores the policy itself: `approval_settings` is a
singleton, defaulting to **single-user auth** (dual approval off), because an
account is single-user until it is not.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "025"
down_revision: Union[str, None] = "024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. The policy — one row, owned by an owner/admin.
    # ------------------------------------------------------------------
    op.create_table(
        "approval_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column(
            "dual_approval_enabled",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "dual_approval_threshold_pence",
            sa.Integer(),
            server_default=sa.text("50000"),
            nullable=False,
        ),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["updated_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("id = 1", name="ck_approval_settings_singleton"),
        sa.CheckConstraint(
            "dual_approval_threshold_pence > 0",
            name="ck_approval_settings_threshold_positive",
        ),
    )
    op.execute(
        sa.text(
            "INSERT INTO approval_settings "
            "(id, dual_approval_enabled, dual_approval_threshold_pence) "
            "VALUES (1, false, 50000)"
        )
    )

    # ------------------------------------------------------------------
    # 2. What the request actually required, and whether it was decided
    #    without an independent approver.
    # ------------------------------------------------------------------
    op.add_column(
        "approval_requests",
        sa.Column(
            "approval_mode",
            sa.String(length=16),
            server_default=sa.text("'single'"),
            nullable=False,
        ),
    )
    op.add_column(
        "approval_requests",
        sa.Column(
            "solo_approver",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_approval_requests_mode",
        "approval_requests",
        "approval_mode = ANY(ARRAY['auto', 'single', 'dual', 'triple'])",
    )

    # ------------------------------------------------------------------
    # 3. Cap every pending request at what the account can satisfy.
    #    `n` counts the *other* active users: the requester cannot approve,
    #    so a requirement of L levels needs L users besides them.
    # ------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            WITH others AS (
                SELECT ar.id AS request_id,
                       (SELECT count(*) FROM users u
                         WHERE u.is_active AND u.id <> ar.requested_by) AS n
                  FROM approval_requests ar
                 WHERE ar.status = 'pending'
            )
            UPDATE approval_requests ar
               SET total_levels  = LEAST(ar.total_levels, GREATEST(o.n, 1)),
                   current_level = LEAST(ar.current_level, GREATEST(o.n, 1)),
                   solo_approver = (o.n = 0),
                   approval_mode = CASE
                       WHEN o.n = 0 THEN 'single'
                       WHEN o.n = 1 THEN 'single'
                       WHEN o.n = 2 THEN 'dual'
                       ELSE 'triple'
                   END
              FROM others o
             WHERE o.request_id = ar.id
            """
        )
    )

    # Steps beyond the (possibly reduced) requirement were never decidable.
    op.execute(
        sa.text(
            """
            DELETE FROM approval_steps s
             USING approval_requests ar
             WHERE s.approval_request_id = ar.id
               AND s.level > ar.total_levels
            """
        )
    )

    # Every pending request gets the steps it should have had. This is the
    # second half of the live defect: the posting gate built requests by hand,
    # with no steps, so approving them raised StepNotFoundError.
    op.execute(
        sa.text(
            """
            INSERT INTO approval_steps
                   (approval_request_id, approver_id, level, status,
                    comment, decided_at)
            SELECT ar.id, NULL, levels.n, 'pending', NULL, NULL
              FROM approval_requests ar
              CROSS JOIN LATERAL generate_series(1, ar.total_levels) AS levels(n)
             WHERE ar.status = 'pending'
               AND NOT EXISTS (
                   SELECT 1 FROM approval_steps s
                    WHERE s.approval_request_id = ar.id
                      AND s.level = levels.n
               )
            """
        )
    )

    # A cap can leave the current level already decided (it was approved when
    # the request needed more levels). That request is finished, not stuck.
    op.execute(
        sa.text(
            """
            UPDATE approval_requests ar
               SET status = 'approved'
             WHERE ar.status = 'pending'
               AND EXISTS (
                   SELECT 1 FROM approval_steps s
                    WHERE s.approval_request_id = ar.id
                      AND s.level = ar.current_level
                      AND s.status = 'approved'
               )
            """
        )
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_approval_requests_mode", "approval_requests", type_="check"
    )
    op.drop_column("approval_requests", "solo_approver")
    op.drop_column("approval_requests", "approval_mode")
    op.drop_table("approval_settings")
