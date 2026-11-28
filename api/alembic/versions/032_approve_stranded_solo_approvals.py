"""032_approve_stranded_solo_approvals — decide the requests nobody could.

Revision ID: 032
Revises: 031
Create Date: 2026-11-28

Before this fix, a SOLO account (one user, no independent approver) above the
£500 line was handed a pending approval request whose only possible decision
belonged to the person who raised it. Nothing ever decided it, so the entry
could never post and the user was told a second approver was needed on a
single-user book — the £1,020-invoice defect.

`create_request` now decides a solo request at creation. This migration
corrects the rows the old code already stranded: a pending request that is
marked `solo_approver` (only the old solo path set that flag) with a single
level, on an account that STILL has no independent approver, is approved and
its step recorded as the requester's own decision.

The account is re-checked at migration time: if a second approver exists now,
the request is left pending — that second signature is real and must be given.

Downgrade is deliberately a no-op. Undoing a recorded approval is an audit
problem, not a schema problem, and re-opening these requests would recreate
exactly the dead end this fixes.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "032"
down_revision: Union[str, None] = "031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Roles that can decide at least the lowest approval level (mirrors
#: ``approval_service.APPROVER_ROLES``; spelled out so the migration does not
#: import application code that may change under it).
APPROVER_ROLES = ("owner", "admin", "accountant", "bookkeeper")

CORRECTION = (
    "Self-authorised — no other approver exists on this account; recorded by "
    "migration 032, not a second signature"
)

#: The rows the old code stranded: pending, flagged solo, one level, and the
#: account still has nobody else who could decide.
_STRANDED = f"""
    status = 'pending'
    AND solo_approver = true
    AND total_levels = 1
    AND NOT EXISTS (
        SELECT 1 FROM users u
         WHERE u.is_active = true
           AND u.role IN {APPROVER_ROLES}
           AND u.id <> approval_requests.requested_by
    )
"""


def upgrade() -> None:
    """Approve the solo requests that no other approver could ever decide."""
    bind = op.get_bind()

    # Steps first — while the predicate still sees the requests as pending.
    bind.execute(
        sa.text(
            f"""
            UPDATE approval_steps
               SET status = 'approved',
                   comment = :why,
                   approver_id = (
                       SELECT ar.requested_by
                         FROM approval_requests ar
                        WHERE ar.id = approval_steps.approval_request_id
                   ),
                   decided_at = now()
             WHERE status = 'pending'
               AND approval_request_id IN (
                   SELECT approval_requests.id
                     FROM approval_requests
                    WHERE {_STRANDED}
               )
            """
        ),
        {"why": CORRECTION},
    )

    bind.execute(
        sa.text(
            f"""
            UPDATE approval_requests
               SET status = 'approved',
                   updated_at = now()
             WHERE {_STRANDED}
            """
        )
    )


def downgrade() -> None:
    """No-op: a recorded approval is evidence, not schema.

    Re-opening these requests would restore a state in which the only
    possible approver could never approve.
    """
