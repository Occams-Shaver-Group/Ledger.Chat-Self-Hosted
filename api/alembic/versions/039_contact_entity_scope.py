"""039_contact_entity_scope — a contact belongs to the company that added it.

Revision ID: 039
Revises: 038
Create Date: 2026-11-29

Issue #6: after the US company was formed the Contacts panel still showed
the UK company's suppliers and customers.  Contacts had no entity scope at
all — one global book, rendered for every company in the database.  Two
companies in one group but different countries do not share a counterparty
book: a new company must start with ZERO contacts.

``contacts.entity_id UUID NULL REFERENCES entities(id) ON DELETE SET NULL``
plus a lookup index.  NULL is the legacy/global scope, exactly like
accounts (F18), bank accounts, transactions and invoices (F57).

Uniqueness moves from the database to the company: ``contacts.email`` and
``contacts.vat_number`` were globally UNIQUE, which would let the UK
company's "Acme" block the US company's own card of the same name/email.
The two unique indexes are replaced by four partial ones —

* ``uq_contacts_entity_email`` / ``uq_contacts_entity_vat`` —
  unique per ``(entity_id, value)`` where the scope is set;
* ``uq_contacts_legacy_email`` / ``uq_contacts_legacy_vat`` —
  unique on the value where the scope is NULL (legacy rows keep the old
  guarantee).

Backfill, in evidence order:

1. A contact USED by transactions/invoices of exactly ONE entity belongs to
   that entity.  The books already say which company the card served, so
   that fact wins over any guess.
2. Every remaining contact belonged to the company that existed when it was
   created — the OLDEST active entity.  That is the reported live case: the
   UK company was the only book when those cards were added, and the US
   company was formed later.  Cards used by two companies (possible while
   contacts were global) fall here too: no single owner can be proven.
3. With no active entity the rows stay NULL (the legacy global book), the
   only honest assignment.  Contacts have no per-row fallback (unlike
   invoices, 034), so a NULL row would simply disappear from every
   company's panel — the backfill is not optional.

Downgrade drops the scope and restores the global unique indexes.  It
FAILS LOUDLY when the same email/VAT number now exists in two scopes —
merging or deleting real contact cards to make a schema change pass would
destroy data, so the operator is told which values conflict instead.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "039"
down_revision: Union[str, None] = "038"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the company scope, make uniqueness per company, and backfill."""
    op.add_column(
        "contacts",
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "The company this contact belongs to (issue #6); NULL = "
                "legacy/global scope"
            ),
        ),
    )
    op.create_index("ix_contacts_entity_id", "contacts", ["entity_id"])
    op.create_foreign_key(
        "fk_contacts_entity_id_entities",
        "contacts",
        "entities",
        ["entity_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Uniqueness is now per company (the legacy NULL scope keeps it globally).
    op.drop_index("ix_contacts_email", table_name="contacts")
    op.drop_index("ix_contacts_vat_number", table_name="contacts")
    op.create_index(
        "uq_contacts_entity_email",
        "contacts",
        ["entity_id", "email"],
        unique=True,
        postgresql_where=sa.text("entity_id IS NOT NULL"),
    )
    op.create_index(
        "uq_contacts_entity_vat",
        "contacts",
        ["entity_id", "vat_number"],
        unique=True,
        postgresql_where=sa.text("entity_id IS NOT NULL"),
    )
    op.create_index(
        "uq_contacts_legacy_email",
        "contacts",
        ["email"],
        unique=True,
        postgresql_where=sa.text("entity_id IS NULL"),
    )
    op.create_index(
        "uq_contacts_legacy_vat",
        "contacts",
        ["vat_number"],
        unique=True,
        postgresql_where=sa.text("entity_id IS NULL"),
    )

    # ---- 1. Follow the books: a card used by exactly ONE entity belongs
    #         to that entity.  Both tables hold the entity on each row, so
    #         this is evidence, not a guess.
    op.execute(
        sa.text(
            """
            WITH used AS (
                SELECT contact_id,
                       min(entity_id::text)::uuid AS entity_id,
                       count(DISTINCT entity_id) AS entities
                  FROM (
                        SELECT contact_id, entity_id FROM transactions
                         WHERE contact_id IS NOT NULL AND entity_id IS NOT NULL
                        UNION ALL
                        SELECT contact_id, entity_id FROM invoices
                         WHERE contact_id IS NOT NULL AND entity_id IS NOT NULL
                       ) AS usage
                 GROUP BY contact_id
            )
            UPDATE contacts
               SET entity_id = used.entity_id
              FROM used
             WHERE contacts.entity_id IS NULL
               AND used.contact_id = contacts.id
               AND used.entities = 1
            """
        )
    )

    # ---- 2. Everything left belonged to the company that existed when it
    #         was created: the OLDEST active entity (the reported UK -> US
    #         sequence).  Shared/never-used cards cannot prove an owner.
    op.execute(
        sa.text(
            """
            UPDATE contacts
               SET entity_id = (
                       SELECT entities.id FROM entities
                        WHERE entities.is_active = true
                        ORDER BY entities.created_at, entities.id
                        LIMIT 1
                   )
             WHERE entity_id IS NULL
               AND EXISTS (
                       SELECT 1 FROM entities
                        WHERE entities.is_active = true
                   )
            """
        )
    )


def downgrade() -> None:
    """Drop the scope; refuse to recreate the global unique indexes on dupes."""
    # ``coalesce(entity_id::text, 'legacy')`` is the scope key: COUNT(DISTINCT
    # entity_id) would ignore the NULL scope and let a legacy-vs-company
    # clash through, failing later as a raw duplicate-key error instead of
    # this explanation.
    duplicates = op.get_bind().execute(
        sa.text(
            """
            SELECT email AS value, count(*) AS rows
              FROM contacts
             WHERE email IS NOT NULL
             GROUP BY email
            HAVING count(DISTINCT coalesce(entity_id::text, 'legacy')) > 1
             ORDER BY 1
            """
        )
    ).all()
    duplicate_vats = op.get_bind().execute(
        sa.text(
            """
            SELECT vat_number AS value, count(*) AS rows
              FROM contacts
             WHERE vat_number IS NOT NULL
             GROUP BY vat_number
            HAVING count(DISTINCT coalesce(entity_id::text, 'legacy')) > 1
             ORDER BY 1
            """
        )
    ).all()
    if duplicates or duplicate_vats:
        values = [str(row[0]) for row in (*duplicates, *duplicate_vats)]
        raise RuntimeError(
            "039_contact_entity_scope downgrade refused: the same contact "
            "identity now exists in more than one company "
            f"({', '.join(map(repr, values))}). The pre-039 schema can only "
            "hold one of each; merge or correct those cards deliberately "
            "before downgrading."
        )

    op.drop_index("uq_contacts_legacy_vat", table_name="contacts")
    op.drop_index("uq_contacts_legacy_email", table_name="contacts")
    op.drop_index("uq_contacts_entity_vat", table_name="contacts")
    op.drop_index("uq_contacts_entity_email", table_name="contacts")
    op.create_index("ix_contacts_email", "contacts", ["email"], unique=True)
    op.create_index(
        "ix_contacts_vat_number", "contacts", ["vat_number"], unique=True
    )

    op.drop_constraint(
        "fk_contacts_entity_id_entities", "contacts", type_="foreignkey"
    )
    op.drop_index("ix_contacts_entity_id", table_name="contacts")
    op.drop_column("contacts", "entity_id")
