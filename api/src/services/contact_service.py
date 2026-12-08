"""Business logic for Contact Management — ContactService."""

from __future__ import annotations

import difflib
import re
import uuid
from inspect import isawaitable
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.contact import Contact
from src.services.instrument import log_event
from src.validators.contact import (
    ContactCreate,
    ContactResponse,
    ContactUpdate,
)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class ContactServiceError(Exception):
    """Base exception for contact service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class DuplicateContactError(ContactServiceError):
    """Contact with same name, email, or VAT number already exists."""

    def __init__(self, field: str, value: str) -> None:
        super().__init__(
            f"Contact with {field} '{value}' already exists",
            status_code=409,
        )
        self.field = field
        self.value = value


class ContactNotFoundError(ContactServiceError):
    """Contact not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(
            f"Contact '{identifier}' not found",
            status_code=404,
        )


class ContactMergeError(ContactServiceError):
    """A merge that would combine the wrong cards (Contract F51)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=422)


async def _require_entity(db: AsyncSession, entity_id: uuid.UUID) -> None:
    """Refuse a contact scope that names no company (issue #6, 404).

    A card stamped with an unknown entity would be invisible to every
    company's book and only recoverable by hand — worse than refusing the
    request that named it.
    """
    from src.models.entity import Entity

    entity = await db.get(Entity, entity_id)
    if entity is None:
        raise ContactServiceError(
            f"entity '{entity_id}' not found", status_code=404
        )


def _book_scope(entity_id: Optional[uuid.UUID]) -> Any:
    """The company's OWN book as a SQL predicate (issue #6).

    ``None`` is the legacy NULL scope, not "every company": comparing a
    legacy card with an entity-owned one would let one company's duplicate
    check block another's.  Listings deliberately differ — see
    :meth:`ContactService.list_contacts`.
    """
    if entity_id is None:
        return Contact.entity_id.is_(None)
    return Contact.entity_id == entity_id


# ---------------------------------------------------------------------------
# Merge (Contract F51)
#
# A twin card created before F50 (or by hand) is folded back into one card
# with its history.  Nothing is deleted: the source is ARCHIVED, every row
# that pointed at it is repointed at the target, and the three balance
# counters are summed.  The whole thing is one transaction.
# ---------------------------------------------------------------------------

#: Which card types can be folded into each other.  A card filed as BOTH is
#: a supplier's card and a customer's card at once (F50), so it may merge
#: with either — but not with an ``other`` card, which is a different
#: family entirely.
_TYPE_FAMILY: dict[str, frozenset[str]] = {
    "supplier": frozenset({"supplier", "both"}),
    "customer": frozenset({"customer", "both"}),
    "both": frozenset({"supplier", "customer", "both"}),
    "other": frozenset({"other"}),
}


def same_type_family(left: str | None, right: str | None) -> bool:
    """May a ``right`` card be merged into a ``left`` card? (Contract F51)"""
    a = (left or "").strip().lower()
    b = (right or "").strip().lower()
    return b in _TYPE_FAMILY.get(a, frozenset({a}))


def _contact_foreign_keys() -> tuple[tuple[str, Any], ...]:
    """Every model that carries a contact reference, as (table, model).

    Found by grepping ``api/src/models`` for ``contact_id`` /
    ``ForeignKey("contacts.id")``: six tables hold one.  ``transactions``
    has no DB-level FK (it is an optional logical link), which is exactly
    why it must be repointed explicitly — no ON DELETE/UPDATE rule will do
    it for us.  Imported lazily so this module does not pull the whole ORM
    in at import time.
    """
    from src.models.bank_account import BankTransaction
    from src.models.invoice import CreditNote, Invoice
    from src.models.recurring import RecurringInvoice, RecurringTransaction
    from src.models.transaction import Transaction

    return (
        ("transactions", Transaction),
        ("invoices", Invoice),
        ("credit_notes", CreditNote),
        ("bank_transactions", BankTransaction),
        ("recurring_transactions", RecurringTransaction),
        ("recurring_invoices", RecurringInvoice),
    )


def _book_column_scope(model: Any, column: Any, entity_id: Optional[uuid.UUID]) -> Any:
    """Ship a table's own entity column to one book (NULL is a real book)."""
    if entity_id is None:
        return column.is_(None)
    return column == entity_id


def _repoint_scope(model: Any, entity_id: Optional[uuid.UUID]) -> Any:
    """SQL predicate confining one repointing UPDATE to a single book (F51).

    A merge moves every reference from the retired card to the survivor.
    ``contact_id`` alone is not a tenant boundary, so the models that carry
    their own company column are filtered by it here.  The dependent tables
    (bank transactions, recurring details, credit notes) have no company
    column of their own; their blast radius is bounded instead by refusing a
    NULL-book merge as soon as any company exists (see
    :func:`_refuse_ambiguous_legacy_merge`) — an entity-owned card can only
    be referenced inside its own book.
    """
    if hasattr(model, "entity_id"):
        return _book_column_scope(model, model.entity_id, entity_id)
    return None


async def _refuse_ambiguous_legacy_merge(db: AsyncSession) -> None:
    """Refuse a NULL-book merge once any company exists (F51).

    ``None`` is the legacy NULL book, not "all companies": on a deployment
    where legacy cards were shared by several companies, an unscoped merge
    would rewrite every company's dependent rows.  A store that cannot
    answer (pre-F11 schema) is the legacy deployment itself and stays
    allowed, matching ``resolve_entity_scope``'s best-effort rule.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.models.entity import Entity

    try:
        row = (
            await db.execute(select(Entity.id).limit(1))
        ).scalar_one_or_none()
    except (ProgrammingError, OperationalError):
        return
    if row is not None:
        raise ContactMergeError(
            "cannot merge legacy unscoped contacts while companies exist: "
            "specify the company (entity_id)"
        )


# ---------------------------------------------------------------------------
# Near-duplicate names (Contract F50)
#
# OCR reads "RYMAN STATIONERY" off a letterhead for the supplier filed as
# "Ryman".  Today that becomes a second card, and the second card is never
# used again.  The capture path asks instead: "did you mean Ryman?" — a
# question, not a merge.  Nothing here renames or combines anything (that is
# F51's job, explicitly and with a human's say-so).
# ---------------------------------------------------------------------------

#: How close two names must be before capture asks instead of creating (F50).
SIMILAR_CONTACT_THRESHOLD = 0.8

#: Company forms that never distinguish one supplier from another.
LEGAL_SUFFIX_TOKENS = frozenset({"ltd", "limited"})

#: Everything that is not a letter, digit or space separates words instead:
#: "Ryman & Co." → "ryman co", "Ryman's" → "ryman s".
_NAME_SEPARATORS = re.compile(r"[^\w\s]", re.UNICODE)


def _acceptable_types(contact_type: str | None) -> tuple[str, ...]:
    """Which card types can stand for this role (F50).

    A supplier's bill may be against a supplier — or against a card filed as
    BOTH, which is a supplier by definition.  Ignoring the ``both`` cards
    would leave the most complete card in the book invisible to the very
    check meant to find it.
    """
    return (contact_type, "both") if contact_type else ()


def normalise_contact_name(name: str) -> str:
    """Lowercase, punctuation-free, space-collapsed, without a legal suffix.

    ``"  RYMAN  STATIONERY Ltd. "`` → ``"ryman stationery"``.  This is the
    comparison form only — the stored ``contacts.name`` is never rewritten.
    """
    lowered = _NAME_SEPARATORS.sub(" ", (name or "").lower())
    tokens = [t for t in lowered.split() if t and t not in LEGAL_SUFFIX_TOKENS]
    return " ".join(tokens)


def contact_similarity(left: str, right: str) -> float:
    """How likely are these two names the same supplier? (0.0–1.0)

    * ``1.0`` — equal after normalisation (``"Ryman Ltd"`` ≡ ``"Ryman"``);
    * ``0.9`` — every word of the shorter name is in the longer one
      (``"Ryman"`` ⊂ ``"Ryman Stationery"``);
    * ``difflib.SequenceMatcher.ratio()`` when it clears the threshold —
      for a spelling drift, not for a string that merely looks similar;
    * ``0.0`` — below the threshold: a genuinely different name.
    """
    a = normalise_contact_name(left)
    b = normalise_contact_name(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    a_tokens, b_tokens = set(a.split()), set(b.split())
    if a_tokens <= b_tokens or b_tokens <= a_tokens:
        return 0.9
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return ratio if ratio >= SIMILAR_CONTACT_THRESHOLD else 0.0


# ---------------------------------------------------------------------------
# ContactService
# ---------------------------------------------------------------------------

class ContactService:
    """Stateless service for Contact CRUD operations and duplicate detection."""

    #: The only fields a client may change through ``update_contact``.  The
    #: Pydantic schema is the first gate; this explicit allow-list is the
    #: second, so a future schema field cannot silently become writable and
    #: re-stamp the card into another company or forge the AR/AP counters.
    UPDATABLE_FIELDS = frozenset(
        {
            "name",
            "type",
            "company",
            "email",
            "phone",
            "address_line1",
            "address_line2",
            "city",
            "postcode",
            "country",
            "vat_number",
            "payment_terms",
            "default_gl_account_id",
            "currency",
        }
    )

    # ------------------------------------------------------------------
    # Response mapping
    # ------------------------------------------------------------------

    @staticmethod
    def _to_response(contact: Contact) -> ContactResponse:
        """Map an ORM Contact instance to a ContactResponse."""
        return ContactResponse.model_validate(contact)

    # ------------------------------------------------------------------
    # Duplicate detection
    # ------------------------------------------------------------------

    @staticmethod
    async def _check_duplicates(
        db: AsyncSession,
        name: str,
        email: Optional[str] = None,
        vat_number: Optional[str] = None,
        exclude_id: Optional[uuid.UUID] = None,
        entity_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Check for duplicate contacts by name, email, or VAT number.

        The check runs INSIDE one company (issue #6): the US company may hold
        its own "Acme" card, and its card may carry an email/VAT number the
        UK company already uses — two companies do not share a counterparty
        book, so neither may block or claim the other's card.  ``entity_id=None``
        is the legacy NULL book, compared only with other NULL rows.

        Raises DuplicateContactError if a match is found.
        """
        conditions = []

        # Name match (exact, case-insensitive).  A card that has been
        # ARCHIVED — including one F51 merged into its survivor — does not
        # reserve its name: the name is in use again, and refusing it would
        # point at a card the contacts list no longer shows.
        conditions.append(
            and_(
                func.lower(Contact.name) == name.lower(),
                Contact.status == "active",
            )
        )

        # Email match (exact, case-insensitive) if provided
        if email:
            conditions.append(func.lower(Contact.email) == email.lower())

        # VAT number match (exact) if provided
        if vat_number:
            conditions.append(Contact.vat_number == vat_number)

        if not conditions:
            return

        stmt = select(Contact).where(or_(*conditions), _book_scope(entity_id))

        # Exclude self when updating
        if exclude_id is not None:
            stmt = stmt.where(Contact.id != exclude_id)

        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()

        if existing is None:
            return

        # Determine which field caused the conflict
        if email and existing.email and existing.email.lower() == email.lower():
            raise DuplicateContactError("email", email)
        if vat_number and existing.vat_number == vat_number:
            raise DuplicateContactError("VAT number", vat_number)
        if existing.name.lower() == name.lower() and existing.status == "active":
            raise DuplicateContactError("name", name)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    async def find_similar(
        db: AsyncSession,
        name: str,
        limit: int = 3,
        contact_type: str | None = None,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[dict[str, Any]]:
        """Existing contacts whose name probably IS this one (Contract F50).

        Returns ``[{id, name, type, score}]``, best score first, at most
        ``limit`` of them.  Only ACTIVE cards are considered — an archived
        (merged, F51) card must not invite a capture to attach to it.

        ``contact_type`` restricts the answer to the cards that could carry
        this entry: a bill is a supplier's, so a customer card with a similar
        name is not a candidate — attaching an expense bill to a customer
        names the wrong party on the wrong side of the ledger.  A card filed
        as BOTH can carry either, so it counts as a supplier and as a
        customer: the "both" Ryman is still the Ryman whose bill this is.

        ``entity_id`` restricts the scan to the company's OWN book (issue
        #6): a near-match on the UK company's Ryman must not stop the US
        company from adding its own Ryman.  ``None`` keeps the legacy
        unscoped scan (no entities in the deployment).

        The scoring runs in Python over the active book: a small business
        has hundreds of contacts, and ``difflib`` cannot run in Postgres
        without the pg_trgm extension this project does not install.
        """
        if not normalise_contact_name(name):
            return []

        acceptable = _acceptable_types(contact_type)
        query = select(Contact).where(Contact.status == "active")
        if acceptable:
            query = query.where(Contact.type.in_(acceptable))
        if entity_id is not None:
            query = query.where(Contact.entity_id == entity_id)
        result = await db.scalars(query)
        rows = result.all()
        if isawaitable(rows):  # a session double whose .all() is a coroutine
            rows = await rows
        scored: list[dict[str, Any]] = []
        for contact in rows or ():
            # The type is filtered in SQL AND here: a session double that
            # ignores the predicate (test fakes do) must not answer with a
            # customer card for a supplier's bill.
            if acceptable and getattr(contact, "type", None) not in acceptable:
                continue
            score = contact_similarity(name, getattr(contact, "name", "") or "")
            if score <= 0.0:
                continue
            scored.append(
                {
                    "id": contact.id,
                    "name": contact.name,
                    "type": contact.type,
                    "score": round(score, 3),
                }
            )

        scored.sort(key=lambda c: (-c["score"], (c["name"] or "").lower()))
        return scored[: max(0, int(limit))]

    @staticmethod
    async def create_contact(
        db: AsyncSession,
        data: ContactCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ContactResponse:
        """Create a new contact after duplicate checks, in the caller's company.

        ``entity_id`` is the request's server-resolved SELECTED company and
        is the only write target (Kolega H2).  The body's ``entity_id`` is
        IGNORED: before that rule existed, a caller the route gave no context
        could stamp a card into any company whose id it knew — the body was
        the scope.  Without a selected company the card belongs to the
        legacy/global book, never to a body-named one.  An explicit company
        must exist — an unknown id is a 404, not a card nobody can see.

        Raises DuplicateContactError if name, email, or VAT number already
        exists IN THE SAME COMPANY.
        """
        scope = entity_id
        if scope is not None:
            await _require_entity(db, scope)

        await ContactService._check_duplicates(
            db,
            name=data.name,
            email=data.email,
            vat_number=data.vat_number,
            entity_id=scope,
        )

        contact = Contact(
            entity_id=scope,
            type=data.type,
            name=data.name,
            company=data.company,
            email=data.email,
            phone=data.phone,
            address_line1=data.address_line1,
            address_line2=data.address_line2,
            city=data.city,
            postcode=data.postcode,
            country=data.country,
            vat_number=data.vat_number,
            payment_terms=data.payment_terms,
            default_gl_account_id=data.default_gl_account_id,
            currency=data.currency,
        )
        db.add(contact)
        await db.commit()
        await db.refresh(contact)
        return ContactService._to_response(contact)

    @staticmethod
    async def get_contact(
        db: AsyncSession,
        contact_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[ContactResponse]:
        """Return a single contact by ID, or None if not found.

        When ``entity_id`` is given the card must belong to that company
        (issue #6): an id copied from another company's book answers 404,
        never that company's card.
        """
        stmt = select(Contact).where(Contact.id == contact_id)
        if entity_id is not None:
            stmt = stmt.where(Contact.entity_id == entity_id)
        result = await db.execute(stmt)
        contact = result.scalar_one_or_none()
        return ContactService._to_response(contact) if contact else None

    @staticmethod
    async def list_contacts(
        db: AsyncSession,
        *,
        type: Optional[str] = None,
        status: str = "active",
        search: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[ContactResponse], int]:
        """List contacts with optional filters. Returns (items, total_count).

        ``entity_id`` is the company whose book is being read (issue #6):
        only cards stamped with that company are returned, so a newly formed
        company starts with an empty Contacts panel.  ``None`` keeps the
        legacy unscoped listing (every row, including entity-owned ones) for
        a deployment or client that has no company scope — the UI always
        sends the selected company.
        """
        stmt = select(Contact)

        # ---- Filters ----
        if entity_id is not None:
            stmt = stmt.where(Contact.entity_id == entity_id)
        if type:
            stmt = stmt.where(Contact.type == type)
        if status:
            stmt = stmt.where(Contact.status == status)
        if search:
            search_term = f"%{search}%"
            stmt = stmt.where(
                or_(
                    Contact.name.ilike(search_term),
                    Contact.company.ilike(search_term),
                    Contact.email.ilike(search_term),
                )
            )

        # ---- Count ----
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # ---- Fetch ----
        stmt = stmt.order_by(Contact.name).offset(offset).limit(limit)
        result = await db.execute(stmt)
        contacts = list(result.scalars().all())

        return [ContactService._to_response(c) for c in contacts], total

    @staticmethod
    async def update_contact(
        db: AsyncSession,
        contact_id: uuid.UUID,
        data: ContactUpdate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ContactResponse:
        """Partially update a contact. Returns updated contact.

        A scoped call may only update a card of that company (issue #6); the
        duplicate check runs inside the CARD'S own company, so a US edit is
        never blocked by a same-named UK card.

        Raises ContactNotFoundError if contact does not exist (or is outside
        the requested company).
        Raises DuplicateContactError if updated fields conflict with another
        contact in the same company.
        """
        stmt = select(Contact).where(Contact.id == contact_id)
        if entity_id is not None:
            stmt = stmt.where(Contact.entity_id == entity_id)
        result = await db.execute(stmt)
        contact = result.scalar_one_or_none()

        if contact is None:
            raise ContactNotFoundError(str(contact_id))

        update_data = data.model_dump(exclude_unset=True)

        # Check duplicates if name, email, or VAT number is being updated
        if any(k in update_data for k in ("name", "email", "vat_number")):
            await ContactService._check_duplicates(
                db,
                name=update_data.get("name", contact.name),
                email=update_data.get("email", contact.email),
                vat_number=update_data.get("vat_number", contact.vat_number),
                exclude_id=contact_id,
                entity_id=contact.entity_id,
            )

        for field in ContactService.UPDATABLE_FIELDS:
            if field in update_data:
                setattr(contact, field, update_data[field])

        await db.commit()
        await db.refresh(contact)
        return ContactService._to_response(contact)

    @staticmethod
    async def archive_contact(
        db: AsyncSession,
        contact_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ContactResponse:
        """Archive a contact by setting status='archived'.

        A scoped call may only archive a card of that company (issue #6).

        Raises ContactNotFoundError if contact does not exist (or is outside
        the requested company).
        """
        stmt = select(Contact).where(Contact.id == contact_id)
        if entity_id is not None:
            stmt = stmt.where(Contact.entity_id == entity_id)
        result = await db.execute(stmt)
        contact = result.scalar_one_or_none()

        if contact is None:
            raise ContactNotFoundError(str(contact_id))

        contact.status = "archived"
        await db.commit()
        await db.refresh(contact)
        return ContactService._to_response(contact)

    # ------------------------------------------------------------------
    # Merge (Contract F51)
    # ------------------------------------------------------------------

    @staticmethod
    async def merge(
        db: AsyncSession,
        target_id: uuid.UUID,
        source_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        """Fold ``source`` into ``target`` and archive the source (F51).

        Every contact reference in the database moves from the source to
        the target (the six tables found by grepping ``src/models`` for
        ``contact_id``), the three balance counters are summed, and the
        source is ARCHIVED — the existing mechanism.  There is no DELETE
        anywhere: a merged card keeps its name, email and VAT number for
        the audit trail; it simply stops being active.

        A merge stays INSIDE one company (issue #6): both cards must belong
        to the same book, because the references moved include transactions
        and invoices of every entity — folding a US card into a UK one would
        repoint the US books at a UK counterparty.  ``entity_id`` scopes the
        lookups AND the repointing UPDATEs that carry their own company
        column.  ``None`` is the legacy NULL book, not "all companies": a
        NULL-scoped merge is refused once any company exists, so the shared
        legacy book cannot be rewritten under a multi-company deployment.

        Returns ``{target, source_archived, moved, carried}``; ``moved``
        maps each scanned table to the number of rows repointed (including
        zeroes, so the list of what was checked is visible) and ``carried``
        names the UNIQUE identity fields (email, VAT number) that moved from
        the retired card to the survivor.

        Raises ContactNotFoundError (404) for an unknown id, including a
        card that belongs to another company, and ContactMergeError (422)
        for a self-merge, an archived card, a cross-company merge, or a
        cross-family merge.  Nothing is committed until every step has
        succeeded.
        """
        if entity_id is None:
            # A NULL-scoped card may be shared by several companies in a
            # legacy deployment; once any company exists the merge is
            # ambiguous and is refused rather than rewriting other books.
            await _refuse_ambiguous_legacy_merge(db)

        target_stmt = select(Contact).where(
            Contact.id == target_id, _book_scope(entity_id)
        )
        source_stmt = select(Contact).where(
            Contact.id == source_id, _book_scope(entity_id)
        )
        target = (await db.execute(target_stmt)).scalar_one_or_none()
        if target is None:
            raise ContactNotFoundError(str(target_id))

        source = (await db.execute(source_stmt)).scalar_one_or_none()
        if source is None:
            raise ContactNotFoundError(str(source_id))

        if target.id == source.id:
            raise ContactMergeError("a contact cannot be merged into itself")
        if target.entity_id != source.entity_id:
            raise ContactMergeError(
                "cannot merge contacts from different companies: a merge "
                "moves every reference, including the other company's books"
            )
        if target.status == "archived":
            raise ContactMergeError(
                f"contact '{target.name}' is archived and cannot be a merge target"
            )
        if source.status == "archived":
            raise ContactMergeError(
                f"contact '{source.name}' is already archived"
            )
        if not same_type_family(target.type, source.type):
            raise ContactMergeError(
                f"cannot merge a {source.type} contact into a {target.type} "
                "contact: they are different type families"
            )

        moved: dict[str, int] = {}
        # Captured before commit so the log line never needs a lazy load
        # from an expired instance.
        target_id_str, target_name = str(target.id), target.name
        source_id_str, source_name = str(source.id), source.name
        try:
            # ---- 1. Repoint every contact reference (no DELETE anywhere) ----
            for table, model in _contact_foreign_keys():
                stmt = update(model).where(model.contact_id == source.id)
                scope_predicate = _repoint_scope(model, entity_id)
                if scope_predicate is not None:
                    stmt = stmt.where(scope_predicate)
                result = await db.execute(
                    stmt.values(contact_id=target.id).execution_options(
                        synchronize_session=False
                    )
                )
                moved[table] = int(result.rowcount or 0)

            # ---- 2. Sum the three balance counters into the target ----
            target.total_invoiced = (target.total_invoiced or 0) + (
                source.total_invoiced or 0
            )
            target.total_paid = (target.total_paid or 0) + (source.total_paid or 0)
            target.total_owing = (target.total_owing or 0) + (source.total_owing or 0)

            # ---- 3. Move the identity the survivor is missing ----
            # email and vat_number are UNIQUE across ALL cards, archived ones
            # included: leaving them on the retired row would both hide them
            # from the survivor and block any capture that still carries
            # them.  The surviving card is the one that owns them now.
            carried: dict[str, str] = {}
            released = False
            for field in ("email", "vat_number"):
                value = getattr(source, field, None)
                if not value:
                    continue
                if not getattr(target, field, None):
                    carried[field] = value
                # The retired card always releases the value: these two
                # columns are UNIQUE across live and archived rows.
                setattr(source, field, None)
                released = True
            if released:
                # ... and it must release it BEFORE the survivor takes it.
                # SQLAlchemy orders the two UPDATEs by primary key, so a
                # single flush would put the value on the survivor first
                # half the time and hit the unique index.
                await db.flush()
            for field, value in carried.items():
                setattr(target, field, value)

            # ---- 4. Archive the source (the existing mechanism) ----
            source.status = "archived"

            # ---- 5. ONE commit — nothing above is visible before this ----
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        await db.refresh(target)
        log_event(
            module="contacts",
            function="merge",
            event="contact_merged",
            state_snapshot={
                "target_id": target_id_str,
                "target_name": target_name,
                "source_id": source_id_str,
                "source_name": source_name,
                "moved": moved,
                "carried": sorted(carried),
                "by": str(user_id) if user_id else None,
            },
            contract="F51-merge",
            contract_held=True,
        )
        return {
            "target": ContactService._to_response(target),
            "source_archived": True,
            "moved": moved,
            "carried": sorted(carried),
        }

    @staticmethod
    async def find_or_create(
        db: AsyncSession,
        name: str,
        email: Optional[str] = None,
        vat_number: Optional[str] = None,
        type: str = "supplier",
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[ContactResponse, bool]:
        """Find a contact by email, VAT number, or name; create if not found.

        Returns (contact, created) where created is True if a new contact
        was auto-created.

        Only ACTIVE cards are found.  An archived card is retired — F51
        merges a twin into its survivor and archives it — so a capture that
        still carries the twin's name must not file silently against the
        card the UI no longer shows: asking, or creating a card the human
        can see, both beat a ghost.

        The lookup runs inside ``entity_id``'s own book (issue #6): the US
        company's bill for "Ryman" must not silently attach to the UK
        company's Ryman card, and the card it creates is stamped with the
        US company.  ``entity_id=None`` keeps the legacy NULL book.
        """
        scope = _book_scope(entity_id)

        # Try exact match on email first
        if email:
            stmt = select(Contact).where(
                func.lower(Contact.email) == email.lower(),
                Contact.status == "active",
                scope,
            )
            result = await db.execute(stmt)
            contact = result.scalar_one_or_none()
            if contact:
                return ContactService._to_response(contact), False

        # Try exact match on VAT number
        if vat_number:
            stmt = select(Contact).where(
                Contact.vat_number == vat_number,
                Contact.status == "active",
                scope,
            )
            result = await db.execute(stmt)
            contact = result.scalar_one_or_none()
            if contact:
                return ContactService._to_response(contact), False

        # Try case-insensitive name match
        stmt = select(Contact).where(
            func.lower(Contact.name) == name.lower(),
            Contact.status == "active",
            scope,
        )
        result = await db.execute(stmt)
        contact = result.scalar_one_or_none()
        if contact:
            return ContactService._to_response(contact), False

        # Not found — auto-create with the caller's type
        create_data = ContactCreate(
            name=name,
            type=type,
            email=email,
            vat_number=vat_number,
            entity_id=entity_id,
        )
        created = await ContactService.create_contact(
            db, create_data, entity_id=entity_id
        )
        return created, True


# ---------------------------------------------------------------------------
# Counterparties on ledger entries
#
# A purchase or a sale always has one. A private seller, a market stall or a
# cash purchase is a counterparty too — "Cash" — and a journal that genuinely
# has none (depreciation, accruals) never reaches this code. The rule exists
# because a blank `contact_id` is indistinguishable from an omission: it
# cannot be audited, and the counterparty is the first thing anyone asks for.
# ---------------------------------------------------------------------------

#: What people say instead of a supplier name when there is no supplier record.
CASH_ALIASES = frozenset({
    "cash",
    "cash purchase",
    "cash sale",
    "petty cash",
    "private seller",
    "private individual",
    "second hand",
    "second-hand",
})

#: The single contact that stands for all of them.
CASH_CONTACT_NAME = "Cash"


def is_cash_counterparty(name: str) -> bool:
    """Does this name mean "no supplier record, paid in cash"?"""
    return (name or "").strip().lower() in CASH_ALIASES


async def resolve_counterparty(
    db: AsyncSession,
    name: str,
    *,
    default_type: str = "supplier",
    entity_id: Optional[uuid.UUID] = None,
) -> tuple[ContactResponse, bool]:
    """Resolve what the user called the other side of a transaction.

    "cash", "private seller", "petty cash" and friends all resolve to ONE
    contact named ``Cash`` (type ``other``), so a private purchase is a
    recorded counterparty rather than a blank. Anything else is found or
    created with the caller's type — ``supplier`` for money out,
    ``customer`` for money in.

    The card is resolved inside the transaction's own company (issue #6), so
    "Cash" or "Ryman" on the US book is never the UK company's card.

    Returns ``(contact, created)``.
    """
    cleaned = (name or "").strip()
    if not cleaned:
        raise ContactServiceError(
            "a transaction needs a counterparty: a supplier/customer name, "
            "or 'cash' for a private seller",
            status_code=422,
        )
    if is_cash_counterparty(cleaned):
        return await ContactService.find_or_create(
            db, name=CASH_CONTACT_NAME, type="other", entity_id=entity_id
        )
    return await ContactService.find_or_create(
        db, name=cleaned, type=default_type, entity_id=entity_id
    )


async def suggest_counterparty(
    db: AsyncSession,
    account_ids: list[uuid.UUID],
    *,
    entity_id: Optional[uuid.UUID] = None,
) -> Optional[dict[str, Any]]:
    """The counterparty this account is usually paid to, if there is one.

    Asked at capture ("who was the phone bill from?") the useful answer is
    usually the last one: a business pays the same broadband supplier every
    month. This returns the most recently used contact on those accounts, with
    how many times it has been used, so the question can propose rather than
    interrogate — and still be a question.
    """
    if not account_ids:
        return None

    from src.models.contact import Contact
    from src.models.transaction import Posting, Transaction

    stmt = (
        select(Contact.name, func.count().label("uses"),
               func.max(Transaction.effective_date).label("last"))
        .select_from(Contact)
        .join(Transaction, Transaction.contact_id == Contact.id)
        .join(Posting, Posting.transaction_id == Transaction.id)
        .where(Posting.account_id.in_(account_ids))
        .group_by(Contact.name)
        .order_by(func.max(Transaction.effective_date).desc())
        .limit(1)
    )
    if entity_id is not None:
        stmt = stmt.where(Transaction.entity_id == entity_id)

    row = (await db.execute(stmt)).first()
    if row is None:
        return None
    return {"name": row[0], "uses": int(row[1])}
