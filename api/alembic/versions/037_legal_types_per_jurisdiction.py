"""037_legal_types_per_jurisdiction — legal_type leaves the database.

Revision ID: 037
Revises: 036
Create Date: 2026-11-29

F63-1 widened ``framework`` but left ``ck_entities_legal_type`` pinning the six
UK values, so ``llc``, ``s_corp``, ``c_corp``, ``sole_prop``, ``eu_limited`` and
``eu_sole_trader`` were refused *by the database*. Legal type is now a
per-jurisdiction fact (``services/jurisdiction_profiles.py``) and the validator
turns a bad one into a 422; a CHECK that knows one country's list cannot be
relaxed per row and only produced a 500-class IntegrityError for the rest.

Downgrade re-creates the six-value CHECK. It FAILS LOUDLY when non-UK rows
exist — that is the honest outcome, because dropping those rows to make a
schema change pass would delete real companies. Roll back on a copy, or clear
the US/EU entities deliberately first.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers
revision: str = "037"
down_revision: Union[str, None] = "036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The pre-F63 CHECK, kept as a literal: a migration must not import the
#: application model it is changing (the model no longer has the tuple).
_UK_LEGAL_TYPES_CHECK = (
    "legal_type = ANY(ARRAY['sole_trader', 'limited_company', 'partnership', "
    "'micro_entity', 'property_landlord', 'other'])"
)


def upgrade() -> None:
    """Drop the UK-only legal_type CHECK; validation moves to the validator."""
    op.drop_constraint("ck_entities_legal_type", "entities", type_="check")


def downgrade() -> None:
    """Restore the UK-only CHECK; fails loudly if non-UK rows exist."""
    op.create_check_constraint(
        "ck_entities_legal_type", "entities", _UK_LEGAL_TYPES_CHECK
    )
