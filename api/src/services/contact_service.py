"""Business logic for Contact Management — ContactService."""

from __future__ import annotations

import difflib
import re
import uuid
from inspect import isawaitable
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.contact import Contact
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
    ) -> None:
        """Check for duplicate contacts by name, email, or VAT number.

        Raises DuplicateContactError if a match is found.
        """
        conditions = []

        # Name match (exact, case-insensitive)
        conditions.append(func.lower(Contact.name) == name.lower())

        # Email match (exact, case-insensitive) if provided
        if email:
            conditions.append(func.lower(Contact.email) == email.lower())

        # VAT number match (exact) if provided
        if vat_number:
            conditions.append(Contact.vat_number == vat_number)

        if not conditions:
            return

        stmt = select(Contact).where(or_(*conditions))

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
        if existing.name.lower() == name.lower():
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
    ) -> ContactResponse:
        """Create a new contact after duplicate checks.

        Raises DuplicateContactError if name, email, or VAT number already exists.
        """
        await ContactService._check_duplicates(
            db,
            name=data.name,
            email=data.email,
            vat_number=data.vat_number,
        )

        contact = Contact(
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
    ) -> Optional[ContactResponse]:
        """Return a single contact by ID, or None if not found."""
        stmt = select(Contact).where(Contact.id == contact_id)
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
    ) -> tuple[list[ContactResponse], int]:
        """List contacts with optional filters. Returns (items, total_count)."""
        stmt = select(Contact)

        # ---- Filters ----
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
    ) -> ContactResponse:
        """Partially update a contact. Returns updated contact.

        Raises ContactNotFoundError if contact does not exist.
        Raises DuplicateContactError if updated fields conflict with another contact.
        """
        stmt = select(Contact).where(Contact.id == contact_id)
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
            )

        for field, value in update_data.items():
            setattr(contact, field, value)

        await db.commit()
        await db.refresh(contact)
        return ContactService._to_response(contact)

    @staticmethod
    async def archive_contact(
        db: AsyncSession,
        contact_id: uuid.UUID,
    ) -> ContactResponse:
        """Archive a contact by setting status='archived'.

        Raises ContactNotFoundError if contact does not exist.
        """
        stmt = select(Contact).where(Contact.id == contact_id)
        result = await db.execute(stmt)
        contact = result.scalar_one_or_none()

        if contact is None:
            raise ContactNotFoundError(str(contact_id))

        contact.status = "archived"
        await db.commit()
        await db.refresh(contact)
        return ContactService._to_response(contact)

    @staticmethod
    async def find_or_create(
        db: AsyncSession,
        name: str,
        email: Optional[str] = None,
        vat_number: Optional[str] = None,
        type: str = "supplier",
    ) -> tuple[ContactResponse, bool]:
        """Find a contact by email, VAT number, or name; create if not found.

        Returns (contact, created) where created is True if a new contact
        was auto-created.
        """
        # Try exact match on email first
        if email:
            stmt = select(Contact).where(
                func.lower(Contact.email) == email.lower()
            )
            result = await db.execute(stmt)
            contact = result.scalar_one_or_none()
            if contact:
                return ContactService._to_response(contact), False

        # Try exact match on VAT number
        if vat_number:
            stmt = select(Contact).where(Contact.vat_number == vat_number)
            result = await db.execute(stmt)
            contact = result.scalar_one_or_none()
            if contact:
                return ContactService._to_response(contact), False

        # Try case-insensitive name match
        stmt = select(Contact).where(
            func.lower(Contact.name) == name.lower()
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
        )
        created = await ContactService.create_contact(db, create_data)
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
) -> tuple[ContactResponse, bool]:
    """Resolve what the user called the other side of a transaction.

    "cash", "private seller", "petty cash" and friends all resolve to ONE
    contact named ``Cash`` (type ``other``), so a private purchase is a
    recorded counterparty rather than a blank. Anything else is found or
    created with the caller's type — ``supplier`` for money out,
    ``customer`` for money in.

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
            db, name=CASH_CONTACT_NAME, type="other"
        )
    return await ContactService.find_or_create(
        db, name=cleaned, type=default_type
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
