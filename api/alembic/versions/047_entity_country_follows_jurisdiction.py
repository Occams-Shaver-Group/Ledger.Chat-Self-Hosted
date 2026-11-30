"""047_entity_country_follows_jurisdiction — a US company is not a UK one.

Revision ID: 047
Revises: 046 (bill FX revaluations)
Create Date: 2026-11-30

Issue #15. Until now ``entities.country`` defaulted to the literal
``'United Kingdom'`` for every jurisdiction, and ``EntityCreate`` carried the
same default. A company created with ``jurisdiction='US'`` and no address of
its own was therefore stored as a United States company — llc, us-gaap, USD,
01-01, sales_tax — whose postal country read ``United Kingdom``. The Company
tab prints that field inside the seller address
("Business address — printed on every invoice"), so the company was marked as
a UK company in exactly the section the reporter named. Migration 036 left
``country`` alone on purpose ("``country`` stays the printed postal country,
free text"), which is why the UK placeholder survived the jurisdiction
backfill.

The application fix makes the jurisdiction profile supply the country when a
caller names none, exactly as it already supplies the currency, the fiscal
year and the tax system. This migration repairs the rows the old default
already wrote.

The guarded population is deliberately narrow: a non-GB company still holding
the untouched UK placeholder. A GB company keeps "United Kingdom"; a non-GB
company whose postal country is anything else (including a real UK address)
is left alone, because the field is free text and a named address is a fact.

The one value that cannot be told apart from the placeholder is the
placeholder itself. Before this deploy no UI could set a non-GB company's
country — the field arrived with the same form that sends the jurisdiction's
own name — so a non-GB row reading exactly "United Kingdom" is the old
default, and it is corrected. A US company that genuinely trades from a UK
address can name that address in Company → Edit afterwards.

Downgrade is a documented no-op: the corrected value is the true one, and
restoring the UK placeholder would put a false country back on every invoice
of a US, German, French, Irish or Dutch company. The names below are frozen
history, not a read of the live profile table — a future profile edit must
not rewrite what this migration did.
"""

from collections.abc import Sequence
from typing import Union

from alembic import op

# revision identifiers
revision: str = "047"
down_revision: Union[str, None] = "046"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: The jurisdiction profiles that existed when this migration was written.
#: GB is absent on purpose: "United Kingdom" is already its true country.
_COUNTRY_BY_JURISDICTION = {
    "US": "United States",
    "DE": "Germany",
    "FR": "France",
    "IE": "Ireland",
    "NL": "Netherlands",
}

_CASES = " ".join(
    f"WHEN '{code}' THEN '{name}'"
    for code, name in _COUNTRY_BY_JURISDICTION.items()
)
_CODES = ", ".join(f"'{code}'" for code in _COUNTRY_BY_JURISDICTION)

#: The one correction: non-GB rows still carrying the schema placeholder.
_CORRECTION = (
    "UPDATE entities SET country = CASE jurisdiction "
    f"{_CASES} END "
    "WHERE jurisdiction IN (" + _CODES + ") "
    "AND country = 'United Kingdom'"
)


def upgrade() -> None:
    op.execute(_CORRECTION)


def downgrade() -> None:
    """No-op: reverting would restore a false country on a real company."""
    # The pre-fix state is indistinguishable from a company that genuinely
    # named the UK as its postal country, so there is nothing safe to undo.
    return None
