"""Business logic for Invoicing — InvoiceService — Module 6."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional

from sqlalchemy import Integer, cast, func, inspect as sa_inspect, or_, select, update
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload


def _settlement_lookup_unavailable(exc: BaseException) -> bool:
    """True only for the benign cases an invoice READ may tolerate.

    The settlement is an enrichment: a database that predates migration 043
    has no table, and a stubbed session in a unit test may have no result.
    Anything else (a real database error) surfaces — a settled invoice must
    never silently read as unsettled.
    """
    if isinstance(exc, StopAsyncIteration):
        return True
    message = str(exc).lower()
    return "invoice_settlements" in message and (
        "does not exist" in message
        or "no such table" in message
        or "undefinedtable" in message
    )

from src.models.contact import Contact
from src.models.invoice import (
    CreditNote,
    CreditNoteLine,
    Invoice,
    InvoiceLine,
    InvoiceSettlement,
)
from src.services.currency import symbol_for
from src.services.inventory_service import (
    InventoryService,
    InventoryServiceError,
    returned_cost,
    round_half_up,
)
from src.services.report_presentation import (
    identity_labels_for,
    postal_country_for,
    tax_labels_for,
)
from src.validators.invoice import (
    CreditNoteLineCreate,
    CreditNoteLineResponse,
    CreditNoteResponse,
    InvoiceCreate,
    InvoiceLineCreate,
    InvoiceListResponse,
    InvoiceResponse,
    InvoiceSettle,
    InvoiceSettlementResponse,
    InvoiceSettlementsResponse,
    InvoiceUpdate,
)

if TYPE_CHECKING:  # imported lazily at runtime to keep model loading light
    from src.models.entity import Entity
    from src.models.transaction import Transaction
    from src.validators.transaction import PostingCreate

logger = logging.getLogger(__name__)

# Point 6 — the two cost legs' description markers. The credit-note reversal
# has to tell the self-balancing COGS pair (Dr cost / Cr stock) apart from the
# invoice's monetary legs (AR / revenue / VAT) so it can reverse the cost
# value in full on a closing credit without disturbing the existing pro-rata
# revenue reversal. A marker in the generated description is the only signal
# the postings carry; account ids alone cannot say which leg is which.
COGS_LEG_TAG = " — COGS "
INVENTORY_LEG_TAG = " — Inventory "


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class InvoiceServiceError(Exception):
    """Base exception for invoice service errors."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: Optional[str] = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


class InvoiceNotFoundError(InvoiceServiceError):
    """Invoice not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Invoice '{identifier}' not found", status_code=404)


class InvoiceImmutableError(InvoiceServiceError):
    """Attempted to modify a sent invoice."""

    def __init__(self, invoice_id: uuid.UUID, status: str) -> None:
        super().__init__(
            f"Invoice {invoice_id} is already {status} and cannot be modified",
            status_code=422,
        )


class InvoiceLifecycleError(InvoiceServiceError):
    """Invalid status transition."""

    def __init__(self, invoice_id: uuid.UUID, current: str, target: str) -> None:
        super().__init__(
            f"Cannot transition invoice {invoice_id} from '{current}' to '{target}'",
            status_code=422,
        )


class ContactNotFoundError(InvoiceServiceError):
    """Contact not found."""

    def __init__(self, contact_id: uuid.UUID) -> None:
        super().__init__(f"Contact '{contact_id}' not found", status_code=404)


class SellerIdentityError(InvoiceServiceError):
    """The seller cannot be named on the invoice (F52).

    Never a fallback literal: an invoice that names a company other than the
    one keeping the books is worse than no invoice. The missing field names
    travel with the error so the caller can say exactly what to fill in.
    """

    def __init__(
        self,
        message: str,
        missing_fields: Optional[list[str]] = None,
    ) -> None:
        super().__init__(
            message,
            status_code=422,
            error_type="seller_identity_incomplete",
        )
        self.missing_fields = list(missing_fields or [])


class InvoiceNotApprovedError(InvoiceServiceError):
    """The invoice's journal entry has not been posted, so it cannot be issued.

    F55: sending is issuing, not posting. An invoice whose DR/CR is still a
    draft (or does not exist) has not been approved, and issuing it would put
    a document in a customer's hands for an entry that is not on the books.
    """

    def __init__(
        self,
        invoice_id: uuid.UUID,
        *,
        transaction_id: Optional[uuid.UUID] = None,
        transaction_status: Optional[str] = None,
    ) -> None:
        where = (
            "it has no journal entry yet"
            if transaction_id is None
            else f"its journal entry {transaction_id} is still "
            f"{transaction_status or 'draft'}"
        )
        super().__init__(
            f"Invoice {invoice_id} cannot be sent: {where}. Approve the "
            "invoice first — approving posts its DR/CR, and only then can the "
            "document be issued.",
            status_code=422,
            error_type="invoice_not_approved",
        )
        self.transaction_id = transaction_id
        self.transaction_status = transaction_status


class InvoiceAlreadyPostedError(InvoiceServiceError):
    """The invoice's journal entry is posted, so the invoice may not be deleted.

    F55: a rejected draft is discarded because nothing reached the ledger.
    A posted entry is append-only — the invoice must be credited or cancelled,
    never deleted out from under a live journal.
    """

    def __init__(self, invoice_id: uuid.UUID, transaction_id: uuid.UUID) -> None:
        super().__init__(
            f"Invoice {invoice_id} has already posted its journal entry "
            f"({transaction_id}) and cannot be deleted. Issue a credit note "
            "(or cancel the invoice) instead — the ledger is append-only.",
            status_code=422,
            error_type="invoice_already_posted",
        )
        self.transaction_id = transaction_id


#: Fields a seller block must carry before any invoice can be printed (F52).
SELLER_REQUIRED_FIELDS = ("name", "address_line1", "city", "postcode")

#: The account a sales line credits when it names none (F57).
DEFAULT_REVENUE_ACCOUNT_CODE = "4000"


def payment_terms_due_date(issue_date: date, payment_terms: Optional[str]) -> date:
    """``issue_date`` + the contact's payment terms, in whole days (F57).

    Mirrors the recurring-invoice rule: ``Net <n>`` → n days,
    ``Due on Receipt`` → same day, anything else → 30. Kept integer-only so
    the due date is a fact, never a float rounding accident.
    """
    terms = (payment_terms or "").strip()
    days = 30
    if terms.upper().startswith("NET "):
        try:
            days = int(terms.split()[1])
        except (IndexError, ValueError):
            days = 30
    elif terms.lower().replace(" ", "") == "dueonreceipt":
        days = 0
    return issue_date + timedelta(days=days)


def render_pdf_bytes(html: str) -> bytes:
    """Render HTML to PDF bytes (WeasyPrint).

    Kept as a module-level seam so ``render_invoice_html`` can be tested
    without a browser engine — WeasyPrint needs system libraries that are
    not present on every machine.
    """
    from weasyprint import HTML

    return HTML(string=html).write_pdf()


# ---------------------------------------------------------------------------
# VAT calculation
# ---------------------------------------------------------------------------

def _calculate_vat(unit_price: int, quantity: int, vat_rate: str) -> tuple[int, int]:
    """Calculate vat_amount and line_total for a line item.

    Uses the same integer helper as the constructors and the VAT engine
    (review finding 22): no float rounding, no per-path disagreement. The
    label is parsed by :mod:`src.services.vat_math`, which raises on an
    unknown one instead of silently booking zero (F63-4 defect 1).
    """
    from src.services.vat_math import vat_from_net

    net = unit_price * quantity
    vat_amount = vat_from_net(net, vat_rate)
    line_total = net + vat_amount
    return vat_amount, line_total


# ---------------------------------------------------------------------------
# The per-tax-system line rule (F63-4 C) — ONE table, ONE place
# ---------------------------------------------------------------------------

#: What a line may say under each tax system (the contract's table):
#:
#: * ``vat``       — a parseable label, no jurisdiction, reverse charge only at 0;
#: * ``sales_tax`` — an ACTIVE US registration id, rate/label from that row,
#:                   a stated label must agree with it, no reverse charge;
#: * ``none``      — nothing: no rate above 0, no jurisdiction, no reverse charge.
TAX_SYSTEM_VAT = "vat"
TAX_SYSTEM_SALES_TAX = "sales_tax"
TAX_SYSTEM_NONE = "none"


@dataclass(frozen=True)
class LineTax:
    """How one invoice line is taxed — the resolver's whole answer.

    ``vat_rate`` is what gets stored and printed; ``vat_rate_bp`` is what the
    arithmetic uses, so the text is parsed exactly once.
    """

    vat_rate_bp: int
    vat_rate: str
    tax_jurisdiction_id: Optional[uuid.UUID] = None
    reverse_charge: bool = False


def _tax_refusal(message: str, error_type: str) -> InvoiceServiceError:
    """A 422 for a line the entity's tax system does not allow."""
    return InvoiceServiceError(message, status_code=422, error_type=error_type)


@dataclass(frozen=True)
class CreditLineFact:
    """One resolved credit-note line, as the journal and the stock need it.

    The stored row keeps the quantity, price, rate and pence; the REVENUE
    ACCOUNT is resolved here and not persisted (the contract's table has no
    such column), because the journal is posted at creation, when the
    override is still in hand. ``item_id`` and ``cost_pence`` are what the
    stock return and the cost reversal move.
    """

    invoice_line_id: Optional[uuid.UUID]
    item_id: Optional[uuid.UUID]
    description: str
    quantity: int
    unit_price: int
    vat_rate: str
    net_pence: int
    vat_pence: int
    cost_pence: int
    revenue_account_code: str


def _rate_label(rate_bp: int) -> str:
    """A stored basis-point rate as a parseable label: ``725 -> '7.25%'``.

    ``700 -> '7%'``, ``2000 -> '20%'``, ``0 -> '0%'``. ``Decimal`` keeps the
    spelling exact and shortest, so the text the line stores is always one
    ``InvoiceLineCreate.vat_rate`` accepts (F63-4: a US line's stored label
    must round-trip; the descriptive jurisdiction label stays on its row).
    """
    from src.services.tax_rate_service import bp_percent

    return f"{format(bp_percent(rate_bp), 'f')}%"


# ---------------------------------------------------------------------------
# Response mapping
# ---------------------------------------------------------------------------

def _settlement_to_response(
    settlement: Optional[InvoiceSettlement],
) -> Optional[InvoiceSettlementResponse]:
    """Map a stored allocation to its response (F64-3b)."""
    if settlement is None:
        return None
    return InvoiceSettlementResponse.model_validate(settlement)


def _invoice_to_response(
    invoice: Invoice,
    settlement: Optional[InvoiceSettlement] = None,
) -> InvoiceResponse:
    """Map an ORM Invoice to an InvoiceResponse.

    F58: the customer's NAME travels with the invoice. A client that only has
    the id (a chat hand-off, a stale contact cache) can then name the
    customer instead of showing a blank. ``contact`` is selectin-loaded with
    every invoice, so this costs no extra query; an invoice whose
    relationship was never loaded (a detached object) carries no name rather
    than triggering an async lazy load in a sync mapper.

    F63-4c: each line's ``tax_state`` is derived from its stored
    ``tax_jurisdiction`` row by the same rule (selectin-loaded; unloaded →
    absent, never a lazy load).
    """
    response = InvoiceResponse.model_validate(invoice)
    state = sa_inspect(invoice)
    if "contact" not in state.unloaded:
        contact = invoice.contact
        if contact is not None:
            response.contact_name = contact.name
    # F63-4c — a line's STATE comes from the registration row it stores. The
    # row is selectin-loaded with the lines; an unloaded one is left absent
    # rather than triggering an async lazy load inside this sync mapper.
    if "lines" not in state.unloaded:
        for response_line, line in zip(response.lines, invoice.lines):
            line_state = sa_inspect(line)
            if "tax_jurisdiction" in line_state.unloaded:
                continue
            jurisdiction = line.tax_jurisdiction
            if jurisdiction is not None:
                response_line.tax_state = jurisdiction.state
    if settlement is not None:
        # F64-3b — the allocation travels with the invoice so a client can
        # show the realised difference without a second call.
        response.settlement = _settlement_to_response(settlement)
    return response


def _credit_note_to_response(
    cn: CreditNote,
    lines: Optional[list[CreditNoteLine]] = None,
) -> CreditNoteResponse:
    """Map an ORM CreditNote to its response, naming what it returned.

    ``lines`` is passed by the create path, which holds the rows it just
    wrote. When omitted the collection is read only if it is LOADED — an
    unloaded relationship stays empty rather than triggering an async lazy
    load inside this sync mapper (the ``_invoice_to_response`` pattern).
    """
    if lines is None:
        state = sa_inspect(cn)
        lines = [] if "lines" in state.unloaded else list(cn.lines or [])
    return CreditNoteResponse(
        id=cn.id,
        invoice_id=cn.invoice_id,
        reference=cn.reference,
        contact_id=cn.contact_id,
        total=cn.total,
        reason=cn.reason,
        created_at=cn.created_at,
        lines=[CreditNoteLineResponse.model_validate(line) for line in lines],
    )


def _allocate_pro_rata(total: int, weights: list[int]) -> list[int]:
    """Split ``total`` across ``weights`` with the largest-remainder rule.

    The shares sum to ``total`` exactly and each is proportional to its
    weight, so a reversal balances to the penny without a plug leg. Zero
    weights get zero; an all-zero weight list cannot arise here (a leg list
    is built only from non-zero amounts) and yields all-zero shares.
    """
    weight_total = sum(weights)
    if weight_total <= 0:
        return [0 for _ in weights]
    shares = [total * weight // weight_total for weight in weights]
    largest = max(range(len(weights)), key=lambda index: weights[index])
    shares[largest] += total - sum(shares)
    return shares


# ---------------------------------------------------------------------------
# InvoiceService
# ---------------------------------------------------------------------------


class InvoiceService:
    """Stateless service for invoice lifecycle, credit notes, and PDF generation."""

    # ------------------------------------------------------------------
    # Reference generation
    # ------------------------------------------------------------------

    @staticmethod
    async def _generate_inv_reference(db: AsyncSession, issue_date: date) -> str:
        """Generate the next INV-YYYY-NNNN reference for the given year.

        Highest live reference + 1, NOT count + 1 (F55): numbering happens on
        approval and a rejected draft's row is deleted, so the live references
        are not necessarily contiguous. Counting would hand out a number that
        is already taken and the unique constraint would refuse the invoice.

        MAX+1 is collision-free against the rows that still exist, but it does
        NOT preserve a gap in every case: rejecting a draft whose number is
        BELOW the highest live one leaves a permanent gap (0001 rejected while
        0002 is live, the next approval takes 0003), while rejecting the
        HIGHEST-numbered draft releases the top of the sequence and the next
        approval reuses that number. Both behaviours are pinned by test.
        """
        year = issue_date.year
        prefix = f"INV-{year}-"

        suffix = cast(func.substr(Invoice.reference, len(prefix) + 1), Integer)
        stmt = select(func.coalesce(func.max(suffix), 0)).where(
            Invoice.reference.like(f"{prefix}%")
        )
        result = await db.execute(stmt)
        highest = result.scalar_one()

        return f"{prefix}{int(highest) + 1:04d}"

    @staticmethod
    async def peek_invoice_reference(db: AsyncSession, issue_date: date) -> str:
        """The number approval WOULD take, without taking it.

        Computed only: it delegates to ``_generate_inv_reference`` so the
        proposal is the same MAX+1 the approval path will run, never a
        parallel rule that could drift from it. Nothing is written and no
        number is reserved, so two drafts can be shown the same one and the
        first approved takes it.
        """
        return await InvoiceService._generate_inv_reference(db, issue_date)

    @staticmethod
    async def _generate_cn_reference(db: AsyncSession) -> str:
        """Generate the next CN-YYYY-NNNN reference for the current year."""
        year = datetime.now(timezone.utc).year
        prefix = f"CN-{year}-"

        stmt = select(func.count()).where(
            CreditNote.reference.like(f"CN-{year}-%")
        )
        result = await db.execute(stmt)
        count = result.scalar_one() + 1

        return f"{prefix}{count:04d}"

    # ------------------------------------------------------------------
    # Tax system: which rate a line carries (F63-4 C)
    # ------------------------------------------------------------------

    @staticmethod
    async def _entity_tax_system(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> str:
        """The tax system this entity's invoice lines are priced under.

        The entity's own ``tax_system`` column is the fact (an unregistered
        company is legitimately ``none``); ``profile_for`` supplies the
        jurisdiction's default when the column is somehow empty. No entity
        is the legacy global book — a UK one — so it stays ``vat`` (F63-4 F).
        """
        if entity_id is None:
            return TAX_SYSTEM_VAT

        from src.models.entity import Entity
        from src.services.jurisdiction_profiles import (
            JurisdictionProfileError,
            profile_for,
        )

        entity = await db.get(Entity, entity_id)
        if entity is None:
            return TAX_SYSTEM_VAT
        if entity.tax_system:
            return entity.tax_system
        try:
            return profile_for(entity.jurisdiction).tax_system
        except JurisdictionProfileError:
            return TAX_SYSTEM_VAT

    @staticmethod
    def _active_registration_query(entity_id: uuid.UUID):
        """The ONE registration predicate: this entity, ACTIVE, country US.

        Every lookup below extends this statement with its own key (an id, a
        state, or nothing), so "is_active" and "country='US'" cannot be
        dropped from one query and kept in another — a second copy of the
        predicate is the defect this repository keeps finding (F63-4c).
        """
        from src.models.tax import EntityTaxRegistration, TaxJurisdiction

        return (
            select(TaxJurisdiction)
            .join(
                EntityTaxRegistration,
                EntityTaxRegistration.tax_jurisdiction_id == TaxJurisdiction.id,
            )
            .where(
                EntityTaxRegistration.entity_id == entity_id,
                EntityTaxRegistration.is_active.is_(True),
                TaxJurisdiction.country == "US",
            )
        )

    @staticmethod
    async def _active_sales_tax_jurisdiction(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        jurisdiction_id: uuid.UUID,
    ):
        """The ACTIVE US registration row a line names, or ``None``.

        "Registered in Ohio" is a row in ``entity_tax_registrations``; the
        rate the line is taxed at is THAT row's, never the client's text and
        never another entity's nexus.
        """
        if entity_id is None:
            return None

        from src.models.tax import TaxJurisdiction

        stmt = InvoiceService._active_registration_query(entity_id).where(
            TaxJurisdiction.id == jurisdiction_id
        )
        result = await db.execute(stmt)
        return result.scalars().first()

    @staticmethod
    async def _active_sales_tax_jurisdiction_by_state(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        state: str,
    ):
        """The ACTIVE US registration row in ``state``, or ``None`` (F63-4c).

        A state is a LOOKUP KEY, not a rate: the row it finds supplies the
        rate, the label and the id, exactly as naming the row's id would.
        """
        if entity_id is None:
            return None

        from src.models.tax import TaxJurisdiction

        stmt = (
            InvoiceService._active_registration_query(entity_id)
            .where(TaxJurisdiction.state == state)
            .order_by(TaxJurisdiction.label)
        )
        result = await db.execute(stmt)
        return result.scalars().first()

    @staticmethod
    async def _active_sales_tax_jurisdictions(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> list:
        """Every ACTIVE US registration the entity holds, ordered by state.

        The caller uses this when a line names NO jurisdiction: the answer is
        a fact when there is exactly one row, and a question when there is
        more than one.
        """
        if entity_id is None:
            return []

        from src.models.tax import TaxJurisdiction

        stmt = InvoiceService._active_registration_query(entity_id).order_by(
            TaxJurisdiction.state, TaxJurisdiction.label
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def _resolve_line_tax(
        db: AsyncSession,
        tax_system: str,
        line: "InvoiceLineCreate",
        entity_id: Optional[uuid.UUID],
    ) -> LineTax:
        """What this line may say under this entity's tax system — one table.

        Used by create, re-price and credit-note, so the three paths cannot
        disagree. A refusal is always a 422 with the reason in the message:
        a silent 0 is exactly the defect F63-4 removes. F63-4c adds
        ``tax_state``: a US state code that the resolver turns into the
        entity's ACTIVE registration, refused on a non-sales_tax entity and
        when it is given together with an explicit id.
        """
        from src.services.tax_rate_service import (
            UnknownTaxRateError,
            parse_rate_label,
        )

        label = getattr(line, "vat_rate", None)
        jurisdiction_id = getattr(line, "tax_jurisdiction_id", None)
        tax_state = getattr(line, "tax_state", None)
        tax_state = str(tax_state).upper() if tax_state else None
        reverse_charge = bool(getattr(line, "reverse_charge", False))
        where = f"invoice line {line.description!r}"

        # Naming a row AND a state is allowed only when they AGREE: a GET
        # returns both, and a client that echoes the line back must not be
        # refused for it. Disagreement is the thing worth refusing — the id
        # says one registration, the state another, and a line is taxed under
        # one. (Checked inside the sales_tax branch, where both can resolve.)

        def parse(text: str) -> int:
            try:
                return parse_rate_label(text)
            except UnknownTaxRateError as exc:
                raise _tax_refusal(
                    f"{where}: {exc}",
                    "invoice_line_tax_rate_invalid",
                ) from None

        # ── Sales tax: the nexus row decides, the client only names it ──
        if tax_system == TAX_SYSTEM_SALES_TAX:
            if reverse_charge:
                raise _tax_refusal(
                    f"{where}: reverse charge is a VAT concept; this entity's "
                    "tax system is 'sales_tax'.",
                    "invoice_line_reverse_charge_not_allowed",
                )
            derived = jurisdiction_id is None and tax_state is None
            if tax_state is not None:
                # The state names an existing registration; that row supplies
                # the rate, label and id below, exactly as its id would.
                row = await InvoiceService._active_sales_tax_jurisdiction_by_state(
                    db, entity_id, tax_state
                )
                if row is not None and jurisdiction_id is not None:
                    by_id = await InvoiceService._active_sales_tax_jurisdiction(
                        db, entity_id, jurisdiction_id
                    )
                    if by_id is None or by_id.id != row.id:
                        raise _tax_refusal(
                            f"{where}: tax_jurisdiction_id {jurisdiction_id} "
                            f"and tax_state {tax_state!r} name different "
                            "registrations — a line is taxed under one.",
                            "invoice_line_tax_jurisdiction_conflict",
                        )
                if row is None:
                    rows = await InvoiceService._active_sales_tax_jurisdictions(
                        db, entity_id
                    )
                    registered = ", ".join(
                        sorted(r.state or r.label for r in rows)
                    ) or "none"
                    raise _tax_refusal(
                        f'{where}: "{tax_state}" is not an active registration '
                        f"of this entity; registered: {registered}",
                        "invoice_line_tax_jurisdiction_not_registered",
                    )
            elif derived:
                # With one registration there is exactly one possible
                # answer; that is a fact, not a guess — the same rule as a
                # single active entity. Zero registrations stay a refusal
                # (there is nothing to tax under), and several stay a
                # refusal unless the line states a zero (below).
                rows = await InvoiceService._active_sales_tax_jurisdictions(
                    db, entity_id
                )
                if not rows:
                    raise _tax_refusal(
                        f"{where}: a sales_tax line must name the "
                        "tax_jurisdiction_id it is taxed under, and this "
                        "entity has no active US sales-tax registration — "
                        "register the entity first.",
                        "invoice_line_tax_jurisdiction_required",
                    )
                # A stated ZERO is a claim that the sale is exempt (resale
                # certificate, exempt goods), and an untaxed sale does not
                # depend on WHERE it would otherwise have been taxed — so it
                # is honoured across the registration count. It comes AFTER
                # the zero-registration refusal: "exempt" is a tax position
                # an entity may take only once it is registered somewhere,
                # otherwise the guard above is optional. Naming a
                # jurisdiction AND stating zero stays a 422.
                if label is not None and parse(label) == 0:
                    return LineTax(
                        vat_rate_bp=0,
                        vat_rate=label,
                        tax_jurisdiction_id=None,
                        reverse_charge=False,
                    )
                if len(rows) > 1:
                    states = ", ".join(
                        row.state or row.label for row in rows
                    )
                    raise _tax_refusal(
                        f"{where}: this entity collects sales tax in "
                        f"{len(rows)} states ({states}); the line must name "
                        "the tax_jurisdiction_id it is taxed under (or the "
                        "tax_state).",
                        "invoice_line_tax_jurisdiction_required",
                    )
                # The single row supplies all three facts. A caller that
                # cannot name a state (chat, MCP) sends a generic label —
                # its rate text is not a claim about WHICH registration
                # applies, and refusing it would block every US invoice.
                row = rows[0]
            else:
                row = await InvoiceService._active_sales_tax_jurisdiction(
                    db, entity_id, jurisdiction_id
                )
                if row is None:
                    raise _tax_refusal(
                        f"{where}: tax jurisdiction {jurisdiction_id} is not an "
                        "active US sales-tax registration of this entity — "
                        "register the entity in that jurisdiction first.",
                        "invoice_line_tax_jurisdiction_not_registered",
                    )
            # A line that NAMED a jurisdiction also named a rate; it must be
            # that row's. A line that named a STATE did not: a state says
            # WHERE, not HOW MUCH, and chat/MCP cannot spell a US rate (their
            # facts enum has only 20/5/0/exempt) — so their label is the same
            # placeholder the single-registration path already ignores. A
            # stated ZERO is still a claim, though: naming a state and
            # charging nothing contradicts itself (G4) and is refused.
            if label is not None:
                stated = parse(label)
                if stated != row.rate_bp and (
                    jurisdiction_id is not None or stated == 0
                ):
                    raise _tax_refusal(
                        f"{where}: the line states {label!r} "
                        f"({stated} bp) but jurisdiction {row.id} "
                        f"is {row.rate_bp} bp — a line cannot name a rate its "
                        "registration does not have.",
                        "invoice_line_tax_rate_mismatch",
                    )
            return LineTax(
                vat_rate_bp=row.rate_bp,
                # The STORED label must be a rate the line schema accepts, so
                # a GET→PATCH echo of an unchanged line is not a 422. The
                # descriptive text ("Ohio (state + local, blended)") belongs
                # to the jurisdiction row, which the id still names.
                vat_rate=_rate_label(row.rate_bp),
                tax_jurisdiction_id=row.id,
            )

        # ── Nothing is taxed at all ─────────────────────────────────────
        if tax_system == TAX_SYSTEM_NONE:
            if jurisdiction_id is not None or tax_state is not None:
                raise _tax_refusal(
                    f"{where}: this entity's tax system is 'none', so the line "
                    "cannot name a tax jurisdiction or a tax_state.",
                    "invoice_line_tax_jurisdiction_not_allowed",
                )
            if reverse_charge:
                raise _tax_refusal(
                    f"{where}: this entity's tax system is 'none', so there is "
                    "no reverse charge to account for.",
                    "invoice_line_reverse_charge_not_allowed",
                )
            bp = parse(label) if label else 0
            if bp > 0:
                raise _tax_refusal(
                    f"{where}: this entity's tax system is 'none', so it "
                    f"cannot charge {label!r} — every line is untaxed.",
                    "invoice_line_tax_rate_not_allowed",
                )
            return LineTax(vat_rate_bp=0, vat_rate=label or "0%")

        # ── VAT: the label is the rate, the client parses nothing ───────
        if tax_state is not None:
            raise _tax_refusal(
                f"{where}: this entity's tax system is 'vat', so tax_state "
                f"{tax_state!r} does not apply — a US state is not a VAT "
                "scope.",
                "invoice_line_tax_jurisdiction_not_allowed",
            )
        if jurisdiction_id is not None:
            raise _tax_refusal(
                f"{where}: a VAT line cannot name a tax_jurisdiction_id "
                f"({jurisdiction_id}); jurisdiction-scoped rates are a "
                "sales_tax fact.",
                "invoice_line_tax_jurisdiction_not_allowed",
            )
        if not label:
            raise _tax_refusal(
                f"{where}: a VAT line must carry a rate label such as '20%', "
                "'5%' or 'exempt'.",
                "invoice_line_tax_rate_required",
            )
        bp = parse(label)
        if reverse_charge and bp != 0:
            raise _tax_refusal(
                f"{where}: reverse charge forces a 0 rate, but the line "
                f"carries {label!r}.",
                "invoice_line_reverse_charge_rated",
            )
        return LineTax(
            vat_rate_bp=bp,
            vat_rate=label,
            reverse_charge=reverse_charge,
        )

    @staticmethod
    def _line_amounts(unit_price: int, quantity: int, bp: int) -> tuple[int, int]:
        """(vat_amount, line_total) at a stored basis-point rate, floored."""
        from src.services.vat_math import vat_from_net_bp

        net = unit_price * quantity
        vat_amount = vat_from_net_bp(net, bp)
        return vat_amount, net + vat_amount

    @staticmethod
    async def _stock_line_costs(
        db: AsyncSession,
        lines: list[InvoiceLineCreate],
        entity_id: Optional[uuid.UUID],
        *,
        invoice_is_foreign: bool,
        invoice_id: object = None,
    ) -> list[tuple[Optional[uuid.UUID], Optional[int]]]:
        """Resolve each line's stocked item and its cost at DRAFT time.

        Returns one ``(inventory_item_id, cost_pence)`` pair per line, in
        order. Nothing moves: an abandoned draft must leave the shelf
        untouched, so this only reads the item's weighted average through
        :meth:`InventoryService.plan_sale_cost` (which also refuses a
        quantity the shelf cannot cover, by name).

        WHY A STOCKED LINE CANNOT BE FOREIGN
        ------------------------------------
        The cost is a base-currency stock fact: the shelf was received in the
        entity's base and the weighted average is base pence. A document in
        another currency would need a second translation of a number that
        never was in the document currency, so a stocked line on a foreign
        invoice is refused before any line is built.

        A cross-entity item is invisible here (``get_item`` is entity-scoped),
        so it is a 404 rather than a line that could never issue at approval.
        """
        if all(line.inventory_item_id is None for line in lines):
            return [(None, None) for _ in lines]
        if invoice_is_foreign:
            raise InvoiceServiceError(
                f"invoice {invoice_id or '(new draft)'} names a stocked item "
                "on a foreign-currency invoice — stock cost is a base-currency "
                "fact and cannot be translated from the document currency.",
                status_code=422,
                error_type="inventory_item_foreign_currency",
            )

        costs: list[tuple[Optional[uuid.UUID], Optional[int]]] = []
        for line_data in lines:
            if line_data.inventory_item_id is None:
                costs.append((None, None))
                continue
            try:
                item = await InventoryService.get_item(
                    db, line_data.inventory_item_id, entity_id=entity_id
                )
                cost = await InventoryService.plan_sale_cost(
                    db, item, line_data.quantity
                )
            except InventoryServiceError as exc:
                # The invoice route maps InvoiceServiceError only; the stock
                # refusal keeps its own name and status through the wrap.
                raise InvoiceServiceError(
                    exc.message,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                ) from None
            costs.append((item.id, cost))
        return costs

    # ------------------------------------------------------------------
    # Create invoice (Draft)
    # ------------------------------------------------------------------

    @staticmethod
    async def create_invoice(
        db: AsyncSession,
        data: InvoiceCreate,
    ) -> InvoiceResponse:
        """Create a new invoice in Draft status with calculated totals.

        F57: the entity scope is stored on the invoice — an explicit
        ``entity_id`` from the body/route, otherwise the single active
        entity (and the existing 409 when several are active and none was
        named). The scope is what approve/send/PDF/preview then use.

        Raises ContactNotFoundError if contact_id does not exist.
        """
        # Validate contact exists
        contact = await db.get(Contact, data.contact_id)
        if contact is None:
            raise ContactNotFoundError(data.contact_id)

        entity_id = await InvoiceService._entity_scope_for(db, data.entity_id)
        tax_system = await InvoiceService._entity_tax_system(db, entity_id)
        # One company, one set of books (owner decision): the invoice carries
        # F64-3: a document may be in another currency, but only with the
        # caller's rate. Same currency -> rate NULL (base == document, the
        # pre-FX behaviour); foreign -> the rate is required and the journal
        # posts in the entity's base currency.
        from src.models.entity import Entity
        from src.services import fx

        entity = await db.get(Entity, entity_id) if entity_id is not None else None
        # Only a real string is a currency (the F63-5 rule): a stubbed or
        # absent entity must not turn the base into a Mock.
        stored_currency = (
            getattr(entity, "currency", None) if entity is not None else None
        )
        entity_currency = (
            stored_currency.strip().upper()
            if isinstance(stored_currency, str) and stored_currency.strip()
            else None
        )
        requested = (data.currency or "").strip().upper() or None
        if entity_currency is None:
            invoice_currency = requested or "GBP"
            foreign = False
        else:
            invoice_currency = requested or entity_currency
            foreign = invoice_currency != entity_currency
        try:
            invoice_rate = fx.parse_rate_e8(
                getattr(data, "exchange_rate", None)
            )
        except fx.FxRateError as exc:
            raise InvoiceServiceError(
                f"exchange rate {getattr(data, 'exchange_rate', None)!r} is "
                f"not usable: {exc.message}",
                status_code=422,
                error_type=fx.FxRateError.code,
            ) from None
        if foreign:
            if invoice_rate is None:
                raise InvoiceServiceError(
                    f"invoice currency {invoice_currency} differs from "
                    f"{getattr(entity, 'name', None) or 'the entity'}'s "
                    f"currency {entity_currency}: supply 'exchange_rate' "
                    "(base minor units per document minor, e.g. 0.85 for "
                    "£0.85/€) — a foreign invoice is never translated at a "
                    "guessed rate.",
                    status_code=422,
                    error_type="fx_rate_required",
                )
        else:
            if invoice_rate is not None and invoice_rate != fx.RATE_SCALE:
                raise InvoiceServiceError(
                    f"invoice currency {invoice_currency} is already the "
                    f"entity's currency, so its rate is 1; the supplied rate "
                    f"{getattr(data, 'exchange_rate', None)!r} would restate "
                    "a same-currency document.",
                    status_code=422,
                    error_type="fx_rate_invalid",
                )
            invoice_rate = None  # NULL is the same-currency marker

        # Point 6 — the shelf's fact, read once: each stocked line's item and
        # the cost of the units it sells. Nothing moves here.
        stock_costs = await InvoiceService._stock_line_costs(
            db,
            data.lines,
            entity_id,
            invoice_is_foreign=foreign,
        )

        # Calculate line totals
        lines_orm: list[InvoiceLine] = []
        subtotal = 0
        vat_total = 0

        for i, line_data in enumerate(data.lines):
            line_tax = await InvoiceService._resolve_line_tax(
                db, tax_system, line_data, entity_id
            )
            vat_amount, line_total = InvoiceService._line_amounts(
                line_data.unit_price,
                line_data.quantity,
                line_tax.vat_rate_bp,
            )
            stock_item_id, stock_cost = stock_costs[i]
            line = InvoiceLine(
                description=line_data.description,
                quantity=line_data.quantity,
                unit_price=line_data.unit_price,
                vat_rate=line_tax.vat_rate,
                vat_rate_bp=line_tax.vat_rate_bp,
                tax_jurisdiction_id=line_tax.tax_jurisdiction_id,
                reverse_charge=line_tax.reverse_charge,
                vat_amount=vat_amount,
                line_total=line_total,
                sort_order=i,
                revenue_account_code=line_data.revenue_account_code or None,
                inventory_item_id=stock_item_id,
                cost_pence=stock_cost,
            )
            lines_orm.append(line)
            subtotal += line_data.unit_price * line_data.quantity
            vat_total += vat_amount

        total = subtotal + vat_total

        invoice = Invoice(
            contact_id=data.contact_id,
            entity_id=entity_id,
            status="draft",
            issue_date=data.issue_date,
            due_date=data.due_date,
            subtotal=subtotal,
            vat_total=vat_total,
            total=total,
            currency=invoice_currency,
            exchange_rate_e8=invoice_rate,
            notes=data.notes,
            buyer_reference=data.buyer_reference,
            payment_means_code=data.payment_means_code,
            vat_exemption_reason=data.vat_exemption_reason,
            lines=lines_orm,
        )
        db.add(invoice)
        await db.commit()
        await db.refresh(invoice)

        # Update contact AR balance
        await InvoiceService._update_contact_balance(db, data.contact_id)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Correct a draft in place (F58)
    # ------------------------------------------------------------------

    @staticmethod
    async def update_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
        data: InvoiceUpdate,
    ) -> InvoiceResponse:
        """Correct a DRAFT invoice in place: customer, dates, lines, notes.

        Editable means: still a draft AND no journal entry yet. The moment a
        journal exists the invoice is either awaiting an approval or holds
        one, and changing the amounts underneath it would change what a human
        approved — 422 ``invoice_not_editable`` says to reject and recreate
        it. A posted journal is append-only in every direction, so it is
        refused by the same rule; the status must be a draft as well, so a
        sent invoice (issued document) can never be rewritten.

        ``lines`` is replace-all: the list given becomes the invoice's lines,
        in order, each re-priced by the same ``_calculate_vat`` the create
        path uses, and subtotal/vat_total/total are recomputed from them. The
        per-line ``revenue_account_code`` is kept exactly as given (F57), so
        the DR/CR the preview shows changes only where the edit says it does.

        One commit: the invoice, its lines and its totals move together.
        """
        # Lock the row: the draft/journal guard must not be read one moment and
        # acted on the next, or an approval landing in between would leave a
        # posted invoice with rewritten lines.
        invoice = (
            await db.execute(
                select(Invoice)
                .where(Invoice.id == invoice_id)
                .options(selectinload(Invoice.lines))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "edited")

        if invoice.transaction_id is not None:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} cannot be edited: its journal entry "
                f"{invoice.transaction_id} already exists, so the invoice is "
                "awaiting or holding an approval. Reject the invoice and "
                "recreate it — a journal entry is append-only, so the entry "
                "that was reviewed must not change underneath it.",
                status_code=422,
                error_type="invoice_not_editable",
            )

        if data.contact_id is not None:
            contact = await db.get(Contact, data.contact_id)
            if contact is None:
                raise ContactNotFoundError(data.contact_id)

        issue_date = (
            data.issue_date if data.issue_date is not None else invoice.issue_date
        )
        due_date = data.due_date if data.due_date is not None else invoice.due_date
        if due_date < issue_date:
            # A 422 with a sentence, never an IntegrityError from the
            # ck_invoices_due_date constraint.
            raise InvoiceServiceError(
                f"Invoice {invoice_id} cannot be edited: its due date "
                f"{due_date.isoformat()} would be before its issue date "
                f"{issue_date.isoformat()}. Set the issue date first, or a "
                "due date on or after it.",
                status_code=422,
                error_type="invoice_due_date_before_issue",
            )

        # ── Replace-all lines, priced by the create path's own helper ──
        if data.lines is not None:
            entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
            tax_system = await InvoiceService._entity_tax_system(db, entity_id)
            # A stored rate is the same-currency marker's opposite (F64-3):
            # the draft cannot change currency, so this is the invoice's own
            # fact, not a guess.
            stock_costs = await InvoiceService._stock_line_costs(
                db,
                data.lines,
                entity_id,
                invoice_is_foreign=getattr(invoice, "exchange_rate_e8", None)
                is not None,
                invoice_id=invoice.id,
            )
            replacement: list[InvoiceLine] = []
            subtotal = 0
            vat_total = 0
            for i, line_data in enumerate(data.lines):
                line_tax = await InvoiceService._resolve_line_tax(
                    db, tax_system, line_data, entity_id
                )
                vat_amount, line_total = InvoiceService._line_amounts(
                    line_data.unit_price,
                    line_data.quantity,
                    line_tax.vat_rate_bp,
                )
                stock_item_id, stock_cost = stock_costs[i]
                replacement.append(
                    InvoiceLine(
                        description=line_data.description,
                        quantity=line_data.quantity,
                        unit_price=line_data.unit_price,
                        vat_rate=line_tax.vat_rate,
                        vat_rate_bp=line_tax.vat_rate_bp,
                        tax_jurisdiction_id=line_tax.tax_jurisdiction_id,
                        reverse_charge=line_tax.reverse_charge,
                        vat_amount=vat_amount,
                        line_total=line_total,
                        sort_order=i,
                        revenue_account_code=(
                            line_data.revenue_account_code or None
                        ),
                        inventory_item_id=stock_item_id,
                        cost_pence=stock_cost,
                    )
                )
                subtotal += line_data.unit_price * line_data.quantity
                vat_total += vat_amount
            invoice.lines = replacement
            invoice.subtotal = subtotal
            invoice.vat_total = vat_total
            invoice.total = subtotal + vat_total

        # ── The scalar fields ───────────────────────────────────────
        if data.contact_id is not None:
            invoice.contact_id = data.contact_id
        if data.issue_date is not None:
            invoice.issue_date = data.issue_date
        if data.due_date is not None:
            invoice.due_date = data.due_date
        if "notes" in data.model_fields_set:
            # Present-but-null clears the notes; absent leaves them alone.
            invoice.notes = data.notes
        for field in (
            "buyer_reference",
            "payment_means_code",
            "vat_exemption_reason",
        ):
            if field in data.model_fields_set:
                setattr(invoice, field, getattr(data, field))
        # F64-3: the rate is part of what approval will post, so it is
        # corrected here while the invoice is still a draft with no journal.
        if "exchange_rate" in data.model_fields_set:
            from src.models.entity import Entity
            from src.services import fx

            entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
            entity = (
                await db.get(Entity, entity_id)
                if entity_id is not None
                else None
            )
            entity_currency = getattr(entity, "currency", None)
            if not (
                isinstance(entity_currency, str) and entity_currency.strip()
            ):
                entity_currency = None
            else:
                entity_currency = entity_currency.strip().upper()
            invoice_currency = (invoice.currency or "").upper()
            try:
                parsed = fx.parse_rate_e8(data.exchange_rate)
            except fx.FxRateError as exc:
                raise InvoiceServiceError(
                    f"exchange rate {data.exchange_rate!r} is not usable: "
                    f"{exc.message}",
                    status_code=422,
                    error_type=fx.FxRateError.code,
                ) from None
            if entity_currency is None or (
                invoice_currency == entity_currency.upper()
            ):
                if parsed not in (None, fx.RATE_SCALE):
                    raise InvoiceServiceError(
                        f"invoice {invoice.id} is in "
                        f"{invoice_currency or 'the entity currency'}, so its "
                        "rate is 1; a different rate would restate a "
                        "same-currency document.",
                        status_code=422,
                        error_type="fx_rate_invalid",
                    )
                invoice.exchange_rate_e8 = None
            elif parsed is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} is in {invoice_currency} and the "
                    f"entity keeps its books in {entity_currency}: its rate "
                    "cannot be cleared — a foreign invoice needs one to post.",
                    status_code=422,
                    error_type="fx_rate_required",
                )
            else:
                invoice.exchange_rate_e8 = parsed
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        return _invoice_to_response(invoice)

    @staticmethod
    async def _entity_scope_for(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> Optional[uuid.UUID]:
        """The entity a NEW invoice is stamped with (F57).

        An explicit id must name an existing entity (404), otherwise the
        single-active-entity resolution applies — including its 409 when
        several are active and the caller named none.
        """
        if entity_id is None:
            return await InvoiceService._resolve_invoice_entity(db)

        from src.models.entity import Entity

        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise InvoiceServiceError(
                f"entity '{entity_id}' not found", status_code=404
            )
        return entity_id

    @staticmethod
    async def _invoice_entity_scope(
        db: AsyncSession,
        invoice: Invoice,
    ) -> Optional[uuid.UUID]:
        """The scope an EXISTING invoice posts and prints under (F57).

        The row's own ``entity_id`` wins; a legacy NULL row falls back to the
        single active entity (and refuses loudly with 409 when that is
        ambiguous). One resolution for the journal and the seller block, so
        an invoice and its posting can never name different companies.
        """
        if invoice.entity_id is not None:
            return invoice.entity_id
        return await InvoiceService._resolve_invoice_entity(db)

    @staticmethod
    async def _resolve_invoice_entity(db: AsyncSession) -> Optional[uuid.UUID]:
        """Entity scope for an invoice posting.

        Invoices are not entity-scoped yet, so the posting uses the only
        active entity when there is exactly one. With several entities the
        call fails loudly instead of writing to the shared ``main`` ledger
        (review finding 2).
        """
        from src.models.entity import Entity

        from sqlalchemy.exc import OperationalError, ProgrammingError

        try:
            result = await db.execute(
                select(Entity.id).where(Entity.is_active.is_(True))
            )
        except (ProgrammingError, OperationalError) as exc:
            # A pre-F11 schema has no entities table; anything else is a
            # real failure and must not silently become an unscoped posting.
            logger.warning(
                "invoice entity scope lookup found no entities table (%s); "
                "falling back to the legacy single-ledger scope",
                exc,
            )
            return None
        ids = list(result.scalars().all())
        if len(ids) == 1:
            return ids[0]
        if not ids:
            return None  # legacy single-ledger deployment
        raise InvoiceServiceError(
            "invoice posting needs an entity scope; "
            f"{len(ids)} active entities exist and invoices are not entity-scoped yet",
            status_code=409,
            error_type="ambiguous_invoice_entity",
        )

    @staticmethod
    async def _resolve_invoice_seller(db: AsyncSession, invoice: Invoice) -> "Entity":
        """The entity whose identity is printed on an invoice (F52).

        Deliberately the SAME resolution as the GL posting
        (:meth:`_invoice_entity_scope`): the invoice and its journal can
        never name different companies. F57: the invoice's own stored scope
        wins; a legacy NULL row falls back to the single active entity. No
        fallback literal — with no active entity, several active entities,
        or an incomplete identity the call refuses with 422
        ``seller_identity_incomplete`` naming the reason.
        """
        from src.models.entity import Entity

        try:
            entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        except InvoiceServiceError as exc:
            raise SellerIdentityError(
                f"seller identity cannot be determined: {exc.message}"
            ) from None

        if entity_id is None:
            raise SellerIdentityError(
                "seller identity cannot be determined: there is no active "
                "entity, so the invoice has no company to name. Create the "
                "entity (or reactivate it) first."
            )

        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise SellerIdentityError(
                f"seller identity cannot be determined: entity {entity_id} "
                "is no longer available"
            )

        missing = [
            field
            for field in SELLER_REQUIRED_FIELDS
            if not (getattr(entity, field) or "").strip()
        ]
        if entity.vat_registered and not (entity.vat_number or "").strip():
            # A UK VAT invoice must show the seller's VAT number.
            missing.append("vat_number")

        if missing:
            raise SellerIdentityError(
                "seller identity is incomplete: the business is missing "
                + ", ".join(missing)
                + ". Add them in Company details before sending or "
                "printing an invoice — an invoice names the seller, and "
                "printing the wrong company would make it a false document.",
                missing_fields=missing,
            )

        return entity

    @staticmethod
    async def build_invoice_postings(
        db: AsyncSession,
        invoice: Invoice,
    ) -> list[PostingCreate]:
        """The DR/CR of an invoice, as posting legs (F55, grouped per F57).

        Debits Accounts Receivable (1100) for the gross amount, credits the
        line's revenue account for each line's net — ONE credit leg per
        distinct account, the line's ``revenue_account_code`` or 4000 when it
        names none — and credits the tax liability account. That account is
        the ENTITY's, not a literal (F63-4): ``2210 Output VAT`` for a VAT
        entity, ``2200 Sales Tax Payable`` for a ``sales_tax`` one, so a US
        invoice stops failing on a chart that has no 2210. 2210, not 2100, is
        the UK code: 2100 is a long-term liability in every shipped COA
        (review finding 2).

        This is the ONE builder: the preview, the draft creation, the
        approval posting, the cancellation reversal and the credit-note
        reversal all call it, so what a human is shown cannot drift from
        what posts. Amounts come from the stored line nets and the stored
        ``vat_total`` — never a recomputed VAT, because the per-line
        arithmetic floors VAT and a recomputation would disagree by pennies
        with the invoice the customer was given.

        F57: every account is resolved with the INVOICE's entity; a code
        that is not in that entity's COA is a 422 naming the code and the
        invoice, never a silent posting to whatever else shares the code.
        """
        from src.validators.transaction import PostingCreate
        from src.services.coa_service import CoaService
        from src.services.tax_rate_service import tax_liability_code

        gross = invoice.subtotal + invoice.vat_total
        entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        tax_system = await InvoiceService._entity_tax_system(db, entity_id)
        liability_code = tax_liability_code(tax_system)

        # F64-3: the journal is base. A foreign invoice must carry its rate
        # (the create path refuses one without, but a row written outside
        # the service — or a currency switched under a draft — must not
        # post at a guess).
        from src.models.entity import Entity
        from src.services import fx

        rate_e8 = getattr(invoice, "exchange_rate_e8", None)
        entity = await db.get(Entity, entity_id) if entity_id is not None else None
        stored_currency = (
            getattr(entity, "currency", None) if entity is not None else None
        )
        entity_currency = (
            stored_currency.strip().upper()
            if isinstance(stored_currency, str) and stored_currency.strip()
            else None
        )
        invoice_currency = (getattr(invoice, "currency", None) or "").upper() or (
            entity_currency or "GBP"
        )
        foreign = (
            entity_currency is not None
            and invoice_currency != entity_currency
        )
        if foreign and not rate_e8:
            raise InvoiceServiceError(
                f"invoice {invoice.id} posting: it is in {invoice_currency} "
                f"and the entity keeps its books in {entity_currency}, but "
                "the invoice stores no exchange rate — supply one when "
                "creating or correcting it (F64-3); a foreign journal is "
                "never translated at a guess.",
                status_code=422,
                error_type="fx_rate_required",
            )
        if foreign and any(
            (getattr(line, "cost_pence", None) or 0) > 0
            for line in invoice.lines
        ):
            # A stock cost is base pence by construction; a foreign document
            # would need a second translation of a number that never was in
            # the document currency (point 6). Refuse rather than invent one.
            raise InvoiceServiceError(
                f"invoice {invoice.id} posting: it is in {invoice_currency} "
                f"but carries stock cost in {entity_currency or 'base'} — a "
                "stocked line is only legal on a same-currency invoice.",
                status_code=422,
                error_type="inventory_item_foreign_currency",
            )

        if tax_system == TAX_SYSTEM_NONE and invoice.vat_total > 0:
            # C refuses a rated line under 'none', so this is a row written
            # outside the service (or an entity switched to 'none' after the
            # fact). Posting it would invent a liability account that does
            # not exist; refuse by name.
            raise InvoiceServiceError(
                f"invoice {invoice.id} posting: its entity's tax system is "
                f"'none' but the invoice carries {invoice.vat_total} pence of "
                "tax — an untaxed entity cannot post a tax liability.",
                status_code=422,
                error_type="invoice_tax_system_conflict",
            )
        if invoice.vat_total > 0 and liability_code is None:
            raise InvoiceServiceError(
                f"invoice {invoice.id} posting: tax system {tax_system!r} has "
                "no tax liability account, so its tax cannot be posted.",
                status_code=422,
                error_type="invoice_tax_system_unknown",
            )

        # Net per revenue account, from the lines themselves. A legacy row
        # with no lines (only possible for rows written outside the service)
        # falls back to the stored subtotal on 4000, so it still balances.
        from src.services.vat_math import vat_from_net_bp

        net_by_code: dict[str, int] = {}
        line_net_total = 0
        for line in invoice.lines:
            line_net = line.unit_price * line.quantity
            # F63-4: the stored basis points are a consumer's fact, not a
            # decoration. A line whose stored vat_amount falls outside the
            # band the rate supports was edited outside the service; posting
            # it would credit a tax figure the rate does not support.
            if line.vat_rate_bp is not None:
                expected_vat = vat_from_net_bp(line_net, line.vat_rate_bp)
                stored_vat = getattr(line, "vat_amount", None)
                # ONE arithmetic now (floor), but two earlier ones rounded:
                # ``_calculate_vat`` used ``round()`` until commit 0258ecd
                # (2026-11-28) and the recurring path rounded until F63-4.
                # Either could leave a stored vat_amount exactly ONE penny
                # above floor(net × bp), never more. So the band
                # [expected, expected + 1] vouches for the row to within the
                # old convention; a stored value below the floor or 2+ above
                # it is an edit the rate does not support and is still a 422.
                if stored_vat is not None and not (
                    expected_vat <= stored_vat <= expected_vat + 1
                ):
                    raise InvoiceServiceError(
                        f"invoice {invoice.id} posting: line "
                        f"{line.description!r} stores {stored_vat} pence of "
                        f"tax, but its rate {line.vat_rate_bp} bp on net "
                        f"{line_net} pence is {expected_vat} pence — the "
                        "line is inconsistent and cannot be posted.",
                        status_code=422,
                        error_type="invoice_line_tax_inconsistent",
                    )
            line_net_total += line_net
            code = line.revenue_account_code or DEFAULT_REVENUE_ACCOUNT_CODE
            net_by_code[code] = net_by_code.get(code, 0) + line_net
        if not net_by_code and invoice.subtotal:
            net_by_code[DEFAULT_REVENUE_ACCOUNT_CODE] = invoice.subtotal
        elif net_by_code and line_net_total != invoice.subtotal:
            # The stored subtotal is computed from these lines at creation;
            # a disagreement means the row was edited outside the service or
            # written by hand. Posting it would produce an unbalanced journal
            # (or silently credit the wrong amount) — refuse by name.
            raise InvoiceServiceError(
                f"invoice {invoice.id} posting: its lines total "
                f"{line_net_total} pence but its stored subtotal is "
                f"{invoice.subtotal} pence — the invoice is inconsistent and "
                "cannot be posted.",
                status_code=422,
                error_type="invoice_lines_mismatch",
            )

        ar_acct = await CoaService.get_account_by_code(db, "1100", entity_id=entity_id)
        vat_acct = (
            await CoaService.get_account_by_code(
                db, liability_code, entity_id=entity_id
            )
            if liability_code is not None
            else None
        )

        missing: list[str] = []
        if ar_acct is None:
            missing.append("1100")
        if invoice.vat_total > 0 and liability_code is not None and vat_acct is None:
            missing.append(liability_code)

        revenue_accounts: dict[str, Any] = {}
        for code in net_by_code:
            acct = await CoaService.get_account_by_code(
                db, code, entity_id=entity_id
            )
            if acct is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: revenue account {code!r} "
                    "is not in the chart of accounts for this entity — add "
                    "the account or correct the invoice line.",
                    status_code=422,
                    error_type="invoice_account_missing",
                )
            if acct.category != "Revenue":
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: account {code!r} is "
                    f"{acct.category}, not Revenue, and cannot be credited as "
                    "a sales line.",
                    status_code=422,
                    error_type="invoice_account_not_revenue",
                )
            revenue_accounts[code] = acct

        if missing:
            raise InvoiceServiceError(
                f"invoice {invoice.id} posting: COA is missing "
                f"{', '.join(missing)}",
                status_code=422,
                error_type="invoice_account_missing",
            )

        ref = invoice.reference or "INV"

        # F64-3: translate the journal into base. The AR debit is the
        # translated gross; the credits are allocated across [line nets...,
        # VAT] to that SAME total (largest remainder), so the entry balances
        # exactly. Same-currency invoices keep their amounts untouched.
        ar_amount = gross
        revenue_amounts = net_by_code
        vat_amount = invoice.vat_total
        if foreign and rate_e8 and rate_e8 != fx.RATE_SCALE:
            doc_amounts = [*net_by_code.values()]
            if vat_amount > 0:
                doc_amounts.append(vat_amount)
            base_total = fx.translate(gross, rate_e8)
            bases = fx.allocate(doc_amounts, rate_e8, base_total)
            if base_total == 0 or any(
                base == 0 for base, doc in zip(bases, doc_amounts) if doc
            ):
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: a line translates to zero "
                    f"at rate {fx.format_rate_e8(rate_e8)} — the amount is "
                    "too small for the supplied rate to express.",
                    status_code=422,
                    error_type="fx_amount_too_small",
                )
            ar_amount = base_total
            revenue_amounts = dict(
                zip(net_by_code.keys(), bases[: len(net_by_code)])
            )
            vat_amount = bases[-1] if invoice.vat_total > 0 else 0

        postings = [
            PostingCreate(
                account_id=ar_acct.id, debit_amount=ar_amount, credit_amount=0,
                description=f"{ref} — Accounts Receivable",
            ),
        ]
        for code, net in revenue_amounts.items():
            postings.append(PostingCreate(
                account_id=revenue_accounts[code].id,
                debit_amount=0,
                credit_amount=net,
                description=f"{ref} — Revenue {code}",
            ))
        if invoice.vat_total > 0:
            tax_label = (
                "Sales tax"
                if tax_system == TAX_SYSTEM_SALES_TAX
                else "Output VAT"
            )
            postings.append(PostingCreate(
                account_id=vat_acct.id, debit_amount=0,
                credit_amount=vat_amount,
                description=f"{ref} — {tax_label}",
            ))

        # ── Point 6 — the cost of the goods this sale moves ────────────
        # Dr Cost of Sales / Cr Stock, from the STORED line cost only. This
        # builder never touches the shelf: the movement was made at approval
        # (once), and preview/cancellation/credit reversal must all see the
        # same cost legs without moving anything.
        postings.extend(
            await InvoiceService._cogs_postings(db, invoice, entity_id, ref)
        )
        return postings

    @staticmethod
    async def _cogs_postings(
        db: AsyncSession,
        invoice: Invoice,
        entity_id: Optional[uuid.UUID],
        ref: str,
    ) -> list[PostingCreate]:
        """The Dr COGS / Cr Inventory legs for one invoice's stocked lines.

        One leg per distinct account on each side, appended after the
        AR/revenue/VAT legs so the AR debit stays the first debit (the
        credit-note reversal identifies its AR leg that way).

        Both accounts are resolved against the invoice's entity and checked by
        CLASS: a stock credit must be Asset/CurrentAsset and a cost debit must
        be Expense/DirectCost. The codes are the ITEM's, defaulted to 1200 and
        5000 — never assumed from the code alone, because some charts use 1200
        for something else (Deposits Held in the landlord template).
        """
        from src.models.inventory import (
            DEFAULT_COGS_ACCOUNT_CODE,
            DEFAULT_INVENTORY_ACCOUNT_CODE,
            InventoryItem,
        )
        from src.services.coa_service import CoaService
        from src.validators.transaction import PostingCreate

        cogs_by_code: dict[str, int] = {}
        inventory_by_code: dict[str, int] = {}
        for line in invoice.lines:
            cost = getattr(line, "cost_pence", None)
            if not cost:
                continue
            item_id = getattr(line, "inventory_item_id", None)
            if item_id is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: line "
                    f"{line.description!r} carries a cost of {cost} pence but "
                    "names no inventory item — the cost cannot be posted to "
                    "an account nobody chose.",
                    status_code=422,
                    error_type="inventory_item_missing",
                )
            item = await db.get(InventoryItem, item_id)
            if item is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: line "
                    f"{line.description!r} names inventory item {item_id}, "
                    "which no longer exists.",
                    status_code=422,
                    error_type="inventory_item_missing",
                )
            cogs_code = (
                item.cogs_account_code or DEFAULT_COGS_ACCOUNT_CODE
            )
            inventory_code = (
                item.inventory_account_code or DEFAULT_INVENTORY_ACCOUNT_CODE
            )
            cogs_by_code[cogs_code] = cogs_by_code.get(cogs_code, 0) + cost
            inventory_by_code[inventory_code] = (
                inventory_by_code.get(inventory_code, 0) + cost
            )

        if not cogs_by_code:
            return []

        cogs_accounts: dict[str, Any] = {}
        inventory_accounts: dict[str, Any] = {}
        for code in cogs_by_code:
            acct = await CoaService.get_account_by_code(
                db, code, entity_id=entity_id
            )
            if acct is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: cost-of-sales account "
                    f"{code!r} is not in the chart of accounts for this "
                    "entity — add the account or correct the stock item.",
                    status_code=422,
                    error_type="invoice_account_missing",
                )
            if acct.category != "Expense" or acct.type != "DirectCost":
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: account {code!r} is "
                    f"{acct.category} ({acct.type}), not Expense (DirectCost), "
                    "and cannot be debited as cost of sales.",
                    status_code=422,
                    error_type="invoice_cogs_account_invalid",
                )
            cogs_accounts[code] = acct
        for code in inventory_by_code:
            acct = await CoaService.get_account_by_code(
                db, code, entity_id=entity_id
            )
            if acct is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: stock account {code!r} is "
                    "not in the chart of accounts for this entity — add the "
                    "account or correct the stock item.",
                    status_code=422,
                    error_type="invoice_account_missing",
                )
            if acct.category != "Asset" or acct.type != "CurrentAsset":
                raise InvoiceServiceError(
                    f"invoice {invoice.id} posting: account {code!r} is "
                    f"{acct.category} ({acct.type}), not Asset (CurrentAsset), "
                    "and cannot be credited as stock.",
                    status_code=422,
                    error_type="invoice_inventory_account_invalid",
                )
            inventory_accounts[code] = acct

        legs = [
            PostingCreate(
                account_id=account.id,
                debit_amount=amount,
                description=f"{ref}{COGS_LEG_TAG}{code}",
            )
            for code, amount in cogs_by_code.items()
            for account in (cogs_accounts[code],)
        ]
        legs.extend(
            PostingCreate(
                account_id=account.id,
                credit_amount=amount,
                description=f"{ref}{INVENTORY_LEG_TAG}{code}",
            )
            for code, amount in inventory_by_code.items()
            for account in (inventory_accounts[code],)
        )
        return legs

    @staticmethod
    async def post_invoice_gl(
        db: AsyncSession,
        invoice: Invoice,
    ) -> Transaction:
        """Create the invoice's journal entry as a DRAFT and link it (F55).

        Does NOT post. Posting is :meth:`approve_invoice`'s job, through the
        approval gate every other path uses. Storing ``transaction_id`` here
        is what makes a retry reuse the same draft instead of creating a
        second entry.
        """
        from src.models.transaction import Transaction
        from src.validators.transaction import TransactionCreate
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionService,
            TransactionServiceError,
        )

        entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        postings = await InvoiceService.build_invoice_postings(db, invoice)
        # Deterministic key: a double call for the same invoice cannot leave
        # two journal entries behind, even if the first call's response was
        # lost before ``transaction_id`` was stored.
        idempotency_key = uuid.uuid5(
            uuid.NAMESPACE_URL, f"invoice-posting:{invoice.id}"
        )
        data = TransactionCreate(
            idempotency_key=idempotency_key,
            description=f"Invoice {invoice.reference or 'INV'}",
            effective_date=invoice.issue_date,
            contact_id=invoice.contact_id,
            currency=invoice.currency,
            postings=postings,
        )
        try:
            created = await TransactionService.create_transaction(
                db,
                data,
                entity_id=entity_id,
                postings_in_base=getattr(invoice, "exchange_rate_e8", None)
                is not None,
                rate_e8=getattr(invoice, "exchange_rate_e8", None),
                document_total=getattr(invoice, "subtotal", 0)
                + getattr(invoice, "vat_total", 0),
            )
        except IdempotencyConflictError as exc:
            created = await db.get(Transaction, exc.existing_transaction_id)
            if created is None:
                raise
        except TransactionServiceError as exc:
            # The journal is refused by the transaction service (a currency
            # mismatch against the invoice's entity, say). That is a refusal
            # of the invoice, not an unhandled server error: the invoice
            # routes map InvoiceServiceError and nothing else. Point 6: the
            # stock issue staged by approval is in this same transaction, so
            # the rollback is what keeps a refused journal from moving stock.
            await db.rollback()
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type="invoice_journal_refused",
            ) from exc

        invoice.transaction_id = created.id
        invoice.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(invoice)
        return created

    @staticmethod
    async def preview_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> dict:
        """What approving this invoice would post (F55).

        Built by the SAME ``build_invoice_postings`` the posting path calls.
        ``balanced`` is computed from the legs, not asserted: a preview that
        needs a plug leg is a bug, and the caller must be able to see it.
        """
        from src.models.account import Account

        invoice = await db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        postings = await InvoiceService.build_invoice_postings(db, invoice)
        account_ids = {p.account_id for p in postings}
        accounts: dict[uuid.UUID, "Account"] = {}
        if account_ids:
            rows = await db.execute(
                select(Account).where(Account.id.in_(account_ids))
            )
            accounts = {a.id: a for a in rows.scalars().all()}

        legs = []
        for posting in postings:
            account = accounts.get(posting.account_id)
            legs.append(
                {
                    "account_code": account.code if account is not None else "",
                    "account_name": account.name if account is not None else "",
                    "account_class": account.category if account is not None else "",
                    "debit_pence": posting.debit_amount,
                    "credit_pence": posting.credit_amount,
                    "description": posting.description,
                }
            )

        total_debits = sum(leg["debit_pence"] for leg in legs)
        total_credits = sum(leg["credit_pence"] for leg in legs)
        # A draft with no reference yet is shown the number approval would
        # take. Computed, never stored — the number is not reserved.
        proposed_reference = None
        if invoice.reference is None and invoice.status == "draft":
            proposed_reference = await InvoiceService.peek_invoice_reference(
                db, invoice.issue_date
            )
        return {
            "reference": invoice.reference,
            "proposed_reference": proposed_reference,
            "legs": legs,
            "subtotal": invoice.subtotal,
            "vat_total": invoice.vat_total,
            "total": invoice.total,
            "balanced": total_debits == total_credits and total_debits > 0,
        }

    @staticmethod
    async def _issue_stock_for_lines(db: AsyncSession, invoice: Invoice) -> None:
        """Issue each stocked line's units, once, before the journal is built.

        A service-line invoice answers without touching the stock tables.
        A line whose sale movement already exists is skipped: approval is
        retried after a pending approval or a lost response, and re-issuing
        would double-count the sale. The UNIQUE ``invoice_line_id`` remains
        the database's own guarantee if two writers race.

        The issue is staged, not committed — the caller's transaction (the
        journal's) is what makes it durable, so a refused journal removes it.
        """
        if not any(
            getattr(line, "inventory_item_id", None) is not None
            for line in invoice.lines
        ):
            return
        issued = await InventoryService.issued_line_ids(
            db, [line.id for line in invoice.lines]
        )
        for line in invoice.lines:
            if getattr(line, "inventory_item_id", None) is None:
                continue
            if line.id in issued:
                continue
            try:
                await InventoryService.issue_for_sale(db, line)
            except InventoryServiceError as exc:
                raise InvoiceServiceError(
                    exc.message,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                ) from None

    @staticmethod
    async def approve_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
        user_id: Optional[uuid.UUID],
    ) -> dict:
        """Approve a draft invoice: number it, then post through the gate (F55).

        Returns ``{"status": "posted" | "pending_approval", "transaction_id",
        "reference", "approval_id"?}``. ``pending_approval`` is not a
        failure: the journal is a draft and the approval request has to be
        decided first, after which calling approve again posts it.

        Idempotent and retry-safe by construction:
        - a posted journal is returned as ``posted`` and posts nothing again;
        - a draft journal is reused, never recreated, so a retry while
          pending cannot leave a second transaction behind.

        Point 6: stocked lines issue their stock immediately before the draft
        journal is built, in the SAME database transaction — a refused journal
        rolls the movement back with it. A movement that already exists (a
        retry after the journal committed) is skipped, so approval never
        issues twice.
        """
        from src.models.transaction import Transaction
        from src.services.orchestrator import ApprovalRequiredError, ensure_approved
        from src.services.transaction_service import (
            TransactionService,
            TransactionServiceError,
        )

        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[
                selectinload(Invoice.lines),
                selectinload(Invoice.contact),
            ],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        # ── 1. A posted journal is the truth of "approved" ──────────
        tx = None
        if invoice.transaction_id is not None:
            tx = await db.get(Transaction, invoice.transaction_id)
            if tx is not None and tx.status == "posted":
                return {
                    "status": "posted",
                    "transaction_id": tx.id,
                    "reference": invoice.reference,
                }
            if tx is not None and tx.status != "draft":
                raise InvoiceServiceError(
                    f"Invoice {invoice_id} cannot be approved: its journal "
                    f"entry {tx.id} is {tx.status}, not draft.",
                    status_code=422,
                    error_type="invoice_not_approvable",
                )

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "approved")

        # ── 2. Numbering on approval ────────────────────────────────
        # Committed before the journal so a retry while the approval is
        # pending keeps the same number (and a rejected draft's gap is the
        # normal cost of numbering at this point, not a bug).
        reference = invoice.reference
        if reference is None:
            reference = await InvoiceService._generate_inv_reference(
                db, invoice.issue_date
            )
            invoice.reference = reference
            invoice.updated_at = datetime.now(timezone.utc)
            await db.commit()

        # ── 3. The draft journal, created once and kept across retries ─
        # The shelf moves in the same transaction as the journal: issue
        # first, build second, and roll the issue back if the build refuses.
        if tx is None:
            try:
                await InvoiceService._issue_stock_for_lines(db, invoice)
                tx = await InvoiceService.post_invoice_gl(db, invoice)
            except InvoiceServiceError:
                await db.rollback()
                raise

        # ── 4. The one gate every posting path uses ────────────────
        try:
            await ensure_approved(db, tx.id, user_id)
        except ApprovalRequiredError as exc:
            return {
                "status": "pending_approval",
                "transaction_id": tx.id,
                "reference": reference,
                "approval_id": exc.approval_id,
                # The caller words the message: a 1-level request is one
                # person's decision, not "a second approver" that may not
                # exist on the account.
                "levels": exc.levels,
                "solo_approver": exc.solo_approver,
            }

        # ── 5. Post, once ──────────────────────────────────────────
        try:
            posted = await TransactionService.post_transaction(db, tx.id)
        except TransactionServiceError as exc:
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type="invoice_journal_refused",
            ) from exc
        await db.refresh(invoice)
        return {
            "status": "posted",
            "transaction_id": posted.id,
            "reference": reference,
        }

    @staticmethod
    async def reject_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> None:
        """Discard a draft invoice and its journal draft (F55).

        Nothing posted, so there is nothing to reverse: the transaction draft
        is deleted (a posted journal is append-only and is refused here) and
        the invoice row goes with it. A rejected draft's reference is released
        with the row, so numbering is not consumed by a refusal.
        """
        from src.models.transaction import Transaction

        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "rejected")

        tx = None
        if invoice.transaction_id is not None:
            tx = await db.get(Transaction, invoice.transaction_id)
            if tx is not None and tx.status != "draft":
                raise InvoiceAlreadyPostedError(invoice_id, tx.id)

        # Point 6 — an approved-but-pending invoice may already have issued
        # its stock with the journal draft. Rejecting discards the document,
        # so the units must return first; the movement survives the line's
        # deletion (its line FK is ON DELETE SET NULL).
        await InvoiceService._restore_stock(db, invoice)

        # One transaction, invoice first: the FK is ON DELETE RESTRICT, so
        # the row that points at the journal must be gone before it goes.
        await db.delete(invoice)
        await db.flush()
        if tx is not None:
            await db.delete(tx)
        await db.commit()

    @staticmethod
    async def _restore_stock(db: AsyncSession, invoice: Invoice) -> int:
        """Return an invoice's remaining units to stock (whole reversal).

        A stock refusal keeps its own name and status through the wrap — the
        invoice routes map ``InvoiceServiceError`` only.
        """
        try:
            return await InventoryService.restore_for_invoice(db, invoice)
        except InventoryServiceError as exc:
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type=exc.error_type,
            ) from None

    @staticmethod
    async def _restore_stock_lines(
        db: AsyncSession,
        invoice: Invoice,
        quantities: dict[uuid.UUID, int],
    ) -> int:
        """Return a NAMED quantity per invoice line (point 7).

        The partial-credit half of the pair: a line-named note restores
        exactly what its lines say came back, and the service refuses more
        than ``issued - returned`` remains. Wrapped like
        :meth:`_restore_stock` so the routes see one error type.
        """
        try:
            return await InventoryService.restore_lines(db, invoice, quantities)
        except InventoryServiceError as exc:
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type=exc.error_type,
            ) from None

    @staticmethod
    async def _post_credit_note_to_gl(
        db: AsyncSession,
        invoice: Invoice,
        credit_total: int,
        *,
        credited_before_document: int = 0,
        closes_invoice: bool = False,
        credit_lines: Optional[list[CreditLineFact]] = None,
        closing_cost_lines: Optional[list[CreditLineFact]] = None,
    ) -> None:
        """Reverse the CREDITED PORTION of the invoice's ledger entry.

        Without this the AR, revenue and output VAT stay on the books after a
        credit note (review finding 28). F57: the mirror is built from the
        SAME posting builder as the approval, so a sale split across several
        revenue accounts is reversed on exactly those accounts — never all on
        4000. P3: a credit need not cover the whole invoice, so each credit
        leg gets its proportional share of the credited base and the AR leg is
        credited that same total. The largest leg takes the division's residue,
        which is what makes the reversal's debits and credits equal to the
        penny without a plug account.

        POINT 7 — A CREDIT NOTE WITH LINES POSTS ITS OWN ENTRY. When
        ``credit_lines`` is given there is no pro-rata: the note credits AR
        for its own gross, debits each revenue account for that line's net,
        debits the entity's tax liability account for its VAT, and reverses
        the EXACT stored cost of the returned stock (Dr Inventory / Cr Cost of
        Sales). Every figure is the document's own, so a total made of
        several rates cannot be scaled into the wrong accounts. A note with
        NO lines keeps the remaining-portion pro-rata path below, because
        money alone cannot name the accounts a line-level reversal needs.

        A foreign invoice's credited base is ``round_half_up(|credit_total| ×
        rate)`` — the document total on the credit note is not the ledger
        amount. The legs from the builder are already base, so the journal is
        created with ``postings_in_base`` and is never translated twice.

        Point 6 — the cost legs are reversed as their OWN balanced pair, never
        mixed into the revenue pro-rata. On a closing credit (``closes_invoice``
        and ``credited_before_document`` complete the picture) the whole
        remaining cost value is reversed, so the GL stock account returns to
        where it was when the invoice was approved and quantity and value move
        together (``restore_for_invoice`` returns the units). A PARTIAL credit
        reverses cost in proportion to the money credited but returns NO
        quantity: whole units cannot be attributed from a monetary partial
        credit, so guessing which units came back would invent a stock fact.
        (The closing note's "already reversed" figure applies the same
        pro-rata rule to the sum of earlier credits, so a credit sequence can
        differ from a single full reversal by at most a penny of rounding.)
        That is the NO-LINES path only; point 7's line-named credit reverses
        the exact unit cost and returns the units (see ``_credit_lines_postings``).
        When a LINE-NAMED credit CLOSES the invoice its cost legs come from
        ``closing_cost_lines`` instead — every remaining unit's cost, not
        just the named ones — so the two paths agree about a closing note.
        """
        from src.services import fx
        from src.validators.transaction import PostingCreate

        gross = invoice.subtotal + invoice.vat_total
        credited_document = abs(int(credit_total))
        if credited_document <= 0:
            raise InvoiceServiceError(
                f"Invoice {invoice.id} cannot be credited by a zero amount; "
                "a credit note must reverse something.",
                status_code=422,
                error_type="invoice_credit_amount_invalid",
            )
        if credited_document > gross:
            raise InvoiceServiceError(
                f"Invoice {invoice.id} has only {gross} document minor units "
                f"to credit; a credit note of {credited_document} would "
                "exceed it.",
                status_code=422,
                error_type="invoice_over_credited",
            )

        rate_e8 = getattr(invoice, "exchange_rate_e8", None)
        if credit_lines is not None:
            # Point 7 — the note names its lines, so the entry is the note's
            # own: no builder, no pro-rata. Shared tail with the no-lines path
            # so both post through the same creating/refusing discipline.
            postings = await InvoiceService._credit_lines_postings(
                db,
                invoice,
                credit_lines,
                rate_e8,
                cost_lines=closing_cost_lines,
            )
            await InvoiceService._write_credit_journal(
                db, invoice, postings, credited_document, rate_e8
            )
            return
        credited_base = fx.translate(credited_document, rate_e8)
        source = await InvoiceService.build_invoice_postings(db, invoice)
        # Point 6 — the COGS pair balances itself (Dr cost / Cr stock) and is
        # reversed separately, so it must not join the revenue pro-rata.
        cogs_leg_ids = {
            id(p)
            for p in source
            if COGS_LEG_TAG in (p.description or "")
            or INVENTORY_LEG_TAG in (p.description or "")
        }
        invoice_legs = [p for p in source if id(p) not in cogs_leg_ids]
        cogs_legs = [p for p in source if id(p) in cogs_leg_ids]
        credit_legs = [p for p in invoice_legs if p.credit_amount > 0]
        ar_leg = next((p for p in invoice_legs if p.debit_amount > 0), None)
        if not credit_legs or ar_leg is None:
            raise InvoiceServiceError(
                f"Invoice {invoice.id} journal has no revenue/AR legs to "
                "reverse; refusing to credit a malformed entry.",
                status_code=422,
                error_type="invoice_journal_malformed",
            )
        leg_total = sum(p.credit_amount for p in credit_legs)
        if credited_base > leg_total:
            raise InvoiceServiceError(
                f"Invoice {invoice.id} reverses to {credited_base} base but "
                f"its credited legs carry only {leg_total}; refusing to "
                "reverse more than the journal holds.",
                status_code=422,
                error_type="invoice_journal_malformed",
            )

        shares = [
            credited_base * p.credit_amount // leg_total
            for p in credit_legs
        ]
        largest = max(
            range(len(credit_legs)),
            key=lambda index: credit_legs[index].credit_amount,
        )
        shares[largest] += credited_base - sum(shares)

        postings = [
            PostingCreate(
                account_id=ar_leg.account_id,
                credit_amount=credited_base,
                description=(
                    f"Credit note reversal of {ar_leg.description}"
                ),
            )
        ]
        postings.extend(
            PostingCreate(
                account_id=leg.account_id,
                debit_amount=share,
                description=f"Credit note reversal of {leg.description}",
            )
            for leg, share in zip(credit_legs, shares)
            if share > 0
        )

        # ── Point 6 — reverse the cost value, as its own pair ──────────
        # The stock leg (a credit on the sale) becomes a debit, and the cost
        # leg (a debit) becomes a credit, for the same total. On a closing
        # credit that total is what remains of the full cost; on a partial it
        # is pro-rata to the money credited. Quantity is returned only for a
        # closing credit (restore_for_invoice), never for a partial.
        cogs_debit_legs = [p for p in cogs_legs if p.debit_amount > 0]
        stock_credit_legs = [p for p in cogs_legs if p.credit_amount > 0]
        cost_total = sum(p.debit_amount for p in cogs_debit_legs)
        if cost_total:
            if closes_invoice:
                already = round_half_up(
                    cost_total * credited_before_document, gross
                )
                cost_reversal = max(0, cost_total - already)
            else:
                cost_reversal = round_half_up(
                    cost_total * credited_document, gross
                )
            if cost_reversal:
                cost_shares = _allocate_pro_rata(
                    cost_reversal,
                    [p.debit_amount for p in cogs_debit_legs],
                )
                stock_shares = _allocate_pro_rata(
                    cost_reversal,
                    [p.credit_amount for p in stock_credit_legs],
                )
                postings.extend(
                    PostingCreate(
                        account_id=leg.account_id,
                        credit_amount=share,
                        description=(
                            f"Credit note reversal of {leg.description}"
                        ),
                    )
                    for leg, share in zip(cogs_debit_legs, cost_shares)
                    if share > 0
                )
                postings.extend(
                    PostingCreate(
                        account_id=leg.account_id,
                        debit_amount=share,
                        description=(
                            f"Credit note reversal of {leg.description}"
                        ),
                    )
                    for leg, share in zip(stock_credit_legs, stock_shares)
                    if share > 0
                )

        await InvoiceService._write_credit_journal(
            db, invoice, postings, credited_document, rate_e8
        )

    @staticmethod
    async def _write_credit_journal(
        db: AsyncSession,
        invoice: Invoice,
        postings: list["PostingCreate"],
        credited_document: int,
        rate_e8: Optional[int],
    ) -> None:
        """Create and post the credit note's journal, refusing by name.

        The shared tail of both reversal paths: the no-lines pro-rata and the
        point-7 line-named entry. A journal the transaction service refuses (a
        pre-fix GBP invoice on a USD entity, for instance) is a refusal of the
        credit note, not an unhandled 500; roll back first so a refused credit
        note leaves no row — and no stock movement — behind.
        """
        from src.services.transaction_service import (
            TransactionService,
            TransactionServiceError,
        )
        from src.validators.transaction import TransactionCreate

        entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        ref = invoice.reference or "INV"
        tx = TransactionCreate(
            idempotency_key=uuid.uuid4(),
            description=f"Credit note for {ref}",
            effective_date=datetime.now(timezone.utc).date(),
            currency=invoice.currency,
            # The reversal is a customer journal exactly like the invoice it
            # reverses; without the contact it cannot be matched to the
            # customer's refund (F64-1 settlement view). approve_invoice and
            # the cancellation reversal already set it.
            contact_id=invoice.contact_id,
            postings=postings,
        )
        try:
            created = await TransactionService.create_transaction(
                db,
                tx,
                entity_id=entity_id,
                # F64-3: the builder's legs are already base; the reversal
                # must not be translated a second time (or refused for a
                # missing rate on a foreign invoice).
                postings_in_base=rate_e8 is not None,
                rate_e8=rate_e8,
                document_total=credited_document,
            )
            await TransactionService.post_transaction(db, created.id)
        except TransactionServiceError as exc:
            await db.rollback()
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type="invoice_journal_refused",
            ) from exc

    @staticmethod
    async def _credit_lines_postings(
        db: AsyncSession,
        invoice: Invoice,
        credit_lines: list[CreditLineFact],
        rate_e8: Optional[int],
        cost_lines: Optional[list[CreditLineFact]] = None,
    ) -> list["PostingCreate"]:
        """The exact reversal a line-named credit note posts (point 7).

        Four facts, each from the note itself rather than from a fraction of
        the invoice:

        * Cr AR for the credited gross — what the customer no longer owes;
        * Dr each named revenue account for its credited net — a sale split
          across accounts is reversed on those accounts;
        * Dr the ENTITY's tax liability account for the credited VAT, resolved
          by tax system (2210 for VAT, 2200 for sales tax), never a literal;
        * for returned stocked units, Dr Inventory / Cr Cost of Sales at the
          EXACT stored cost — the value that left is the value that comes back.

        Debits equal credits by construction: net + VAT is the gross, and the
        cost pair balances itself. A foreign invoice translates the monetary
        legs to one base target (largest remainder) and leaves the cost pair
        alone — stock cost is a base fact and is never translated. When
        ``cost_lines`` is given (a closing note), those facts replace the
        named lines as the cost source: the note returns every remaining
        unit, so it reverses every remaining unit's cost.
        """
        from src.services import fx
        from src.services.coa_service import CoaService
        from src.services.tax_rate_service import tax_liability_code
        from src.validators.transaction import PostingCreate

        entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        tax_system = await InvoiceService._entity_tax_system(db, entity_id)
        liability_code = tax_liability_code(tax_system)
        ref = invoice.reference or "INV"

        net_by_code: dict[str, int] = {}
        vat_total = 0
        for fact in credit_lines:
            code = fact.revenue_account_code or DEFAULT_REVENUE_ACCOUNT_CODE
            net_by_code[code] = net_by_code.get(code, 0) + fact.net_pence
            vat_total += fact.vat_pence
        credited_gross = sum(fact.net_pence + fact.vat_pence for fact in credit_lines)

        if vat_total > 0 and liability_code is None:
            raise InvoiceServiceError(
                f"invoice {invoice.id} credit note: tax system {tax_system!r} "
                "has no tax liability account, so its tax cannot be reversed.",
                status_code=422,
                error_type="invoice_tax_system_unknown",
            )

        ar_acct = await CoaService.get_account_by_code(db, "1100", entity_id=entity_id)
        vat_acct = (
            await CoaService.get_account_by_code(
                db, liability_code, entity_id=entity_id
            )
            if vat_total > 0 and liability_code is not None
            else None
        )
        if ar_acct is None or (vat_total > 0 and vat_acct is None):
            missing = "1100" if ar_acct is None else str(liability_code)
            raise InvoiceServiceError(
                f"invoice {invoice.id} credit note: COA is missing {missing}",
                status_code=422,
                error_type="invoice_account_missing",
            )

        revenue_accounts: dict[str, Any] = {}
        for code in net_by_code:
            acct = await CoaService.get_account_by_code(
                db, code, entity_id=entity_id
            )
            if acct is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: revenue account "
                    f"{code!r} is not in the chart of accounts for this "
                    "entity — add the account or correct the credit line.",
                    status_code=422,
                    error_type="invoice_account_missing",
                )
            if acct.category != "Revenue":
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: account {code!r} is "
                    f"{acct.category}, not Revenue, and cannot be debited as "
                    "a sales reversal.",
                    status_code=422,
                    error_type="invoice_account_not_revenue",
                )
            revenue_accounts[code] = acct

        # ── Foreign: allocate the DOCUMENT legs onto one base total ────
        doc_amounts = [*net_by_code.values()]
        if vat_total > 0:
            doc_amounts.append(vat_total)
        base_total = fx.translate(credited_gross, rate_e8)
        if rate_e8 is not None and rate_e8 != fx.RATE_SCALE:
            bases = fx.allocate(doc_amounts, rate_e8, base_total)
            net_bases = dict(zip(net_by_code.keys(), bases[: len(net_by_code)]))
            vat_base = bases[-1] if vat_total > 0 else 0
        else:
            net_bases = dict(net_by_code)
            vat_base = vat_total

        postings = [
            PostingCreate(
                account_id=ar_acct.id,
                debit_amount=0,
                credit_amount=base_total,
                description=f"{ref} — Credit note Accounts Receivable",
            )
        ]
        for code, net in net_bases.items():
            postings.append(
                PostingCreate(
                    account_id=revenue_accounts[code].id,
                    debit_amount=net,
                    credit_amount=0,
                    description=f"{ref} — Credit note Revenue {code}",
                )
            )
        if vat_base > 0:
            postings.append(
                PostingCreate(
                    account_id=vat_acct.id,
                    debit_amount=vat_base,
                    credit_amount=0,
                    description=f"{ref} — Credit note {liability_code}",
                )
            )

        postings.extend(
            await InvoiceService._returned_cost_postings(
                db,
                invoice,
                cost_lines if cost_lines is not None else credit_lines,
                entity_id,
            )
        )
        return postings

    @staticmethod
    async def _returned_cost_postings(
        db: AsyncSession,
        invoice: Invoice,
        credit_lines: list[CreditLineFact],
        entity_id: Optional[uuid.UUID],
    ) -> list["PostingCreate"]:
        """Dr Inventory / Cr Cost of Sales for the returned units (point 7).

        The mirror of ``_cogs_postings``: the same item account codes, the
        same class checks, the same refusal names. The amount is the credit
        line's EXACT stored cost — never a pro-rata share of the invoice —
        so the stock account returns to where it was when the invoice was
        approved. A goodwill or service line carries no cost and adds nothing.
        """
        from src.models.inventory import (
            DEFAULT_COGS_ACCOUNT_CODE,
            DEFAULT_INVENTORY_ACCOUNT_CODE,
            InventoryItem,
        )
        from src.services.coa_service import CoaService
        from src.validators.transaction import PostingCreate

        cogs_by_code: dict[str, int] = {}
        inventory_by_code: dict[str, int] = {}
        for fact in credit_lines:
            if not fact.cost_pence:
                continue
            if fact.item_id is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: line "
                    f"{fact.description!r} returns {fact.cost_pence} pence of "
                    "cost but names no inventory item.",
                    status_code=422,
                    error_type="inventory_item_missing",
                )
            item = await db.get(InventoryItem, fact.item_id)
            if item is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: line "
                    f"{fact.description!r} names inventory item "
                    f"{fact.item_id}, which no longer exists.",
                    status_code=422,
                    error_type="inventory_item_missing",
                )
            cogs_code = item.cogs_account_code or DEFAULT_COGS_ACCOUNT_CODE
            inventory_code = (
                item.inventory_account_code or DEFAULT_INVENTORY_ACCOUNT_CODE
            )
            cogs_by_code[cogs_code] = (
                cogs_by_code.get(cogs_code, 0) + fact.cost_pence
            )
            inventory_by_code[inventory_code] = (
                inventory_by_code.get(inventory_code, 0) + fact.cost_pence
            )

        if not cogs_by_code:
            return []

        cogs_accounts: dict[str, Any] = {}
        for code in cogs_by_code:
            acct = await CoaService.get_account_by_code(
                db, code, entity_id=entity_id
            )
            if acct is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: cost-of-sales account "
                    f"{code!r} is not in the chart of accounts for this "
                    "entity — add the account or correct the stock item.",
                    status_code=422,
                    error_type="invoice_account_missing",
                )
            if acct.category != "Expense" or acct.type != "DirectCost":
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: account {code!r} is "
                    f"{acct.category} ({acct.type}), not Expense (DirectCost), "
                    "and cannot be credited as cost of sales.",
                    status_code=422,
                    error_type="invoice_cogs_account_invalid",
                )
            cogs_accounts[code] = acct
        inventory_accounts: dict[str, Any] = {}
        for code in inventory_by_code:
            acct = await CoaService.get_account_by_code(
                db, code, entity_id=entity_id
            )
            if acct is None:
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: stock account {code!r} "
                    "is not in the chart of accounts for this entity — add the "
                    "account or correct the stock item.",
                    status_code=422,
                    error_type="invoice_account_missing",
                )
            if acct.category != "Asset" or acct.type != "CurrentAsset":
                raise InvoiceServiceError(
                    f"invoice {invoice.id} credit note: account {code!r} is "
                    f"{acct.category} ({acct.type}), not Asset (CurrentAsset), "
                    "and cannot be debited as stock.",
                    status_code=422,
                    error_type="invoice_inventory_account_invalid",
                )
            inventory_accounts[code] = acct

        ref = invoice.reference or "INV"
        legs = [
            PostingCreate(
                account_id=acct.id,
                debit_amount=amount,
                description=f"Credit note {ref} — Inventory {code}",
            )
            for code, amount in inventory_by_code.items()
            for acct in (inventory_accounts[code],)
        ]
        legs.extend(
            PostingCreate(
                account_id=acct.id,
                credit_amount=amount,
                description=f"Credit note {ref} — COGS {code}",
            )
            for code, amount in cogs_by_code.items()
            for acct in (cogs_accounts[code],)
        )
        return legs

    # ------------------------------------------------------------------
    # Send invoice (Draft → Sent)
    # ------------------------------------------------------------------

    @staticmethod
    async def send_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Send (issue) an approved invoice: Draft → Sent, archive the PDF.

        F55: sending is issuing, not posting. The DR/CR is posted by
        :meth:`approve_invoice` through the approval gate; send requires that
        posted journal and otherwise refuses with 422 ``invoice_not_approved``.
        Nothing is numbered here either — the reference is assigned at
        approval, so the number the customer sees is the one already posted.

        F53: the PDF that is sent is stored once and linked to the invoice in
        the SAME transaction as the ``sent`` status, so "sent" implies "the
        copy exists" and a render failure sends nothing. The document store's
        own commit is disabled for this call — this method owns the single
        commit.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if not in Draft status.
            InvoiceNotApprovedError if the linked journal is not posted.
            SellerIdentityError if the seller cannot be named (F52).
        """
        from src.models.transaction import Transaction
        from src.services.document_service import DocumentService

        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[
                selectinload(Invoice.lines),
                selectinload(Invoice.contact),
            ],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "sent")

        # ── The invoice must have been approved (F55) ────────────────
        tx = None
        if invoice.transaction_id is not None:
            tx = await db.get(Transaction, invoice.transaction_id)
        if tx is None or tx.status != "posted":
            raise InvoiceNotApprovedError(
                invoice_id,
                transaction_id=invoice.transaction_id,
                transaction_status=tx.status if tx is not None else None,
            )

        # Approving numbers the invoice before it posts; a posted journal
        # without a reference is a corrupt state, not something to paper
        # over with a new number at send time.
        if invoice.reference is None:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} has a posted journal entry ({tx.id}) "
                "but no reference; the invoice was not approved through the "
                "approval flow and cannot be issued.",
                status_code=409,
                error_type="invoice_reference_missing",
            )

        now = datetime.now(timezone.utc)
        invoice.status = "sent"
        invoice.sent_at = now
        invoice.updated_at = now

        # ── Render and keep the copy that was sent (F53) ─────────────
        # Everything below commits once: status + document.
        try:
            pdf_bytes = await InvoiceService.generate_pdf(db, invoice)
            await DocumentService.store_document(
                db,
                pdf_bytes,
                f"invoice-{invoice.reference}.pdf",
                "application/pdf",
                invoice_id=invoice.id,
                commit=False,
            )
        except Exception:
            # An invoice is not "sent" unless its document exists.
            await db.rollback()
            raise

        await db.commit()
        await db.refresh(invoice)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Get invoice by ID
    # ------------------------------------------------------------------

    @staticmethod
    async def get_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> Optional[InvoiceResponse]:
        """Return a single invoice with its lines, or None if not found."""
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines).selectinload(InvoiceLine.tax_jurisdiction)],
        )
        if invoice is None:
            return None
        try:
            # An invoice may now have several settlements (P3); the invoice
            # read keeps exposing the FIRST, exactly like get_settlement, so
            # an old client still receives one allocation and no 500.
            settlement = (
                await db.execute(
                    select(InvoiceSettlement)
                    .where(InvoiceSettlement.invoice_id == invoice.id)
                    .order_by(
                        InvoiceSettlement.settled_on,
                        InvoiceSettlement.created_at,
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        except (OperationalError, ProgrammingError, StopAsyncIteration) as exc:
            if not _settlement_lookup_unavailable(exc):
                raise
            logger.warning(
                "invoice settlement unavailable for %s: %s", invoice.id, exc
            )
            settlement = None
        if not isinstance(settlement, InvoiceSettlement):
            settlement = None
        return _invoice_to_response(invoice, settlement)

    # ------------------------------------------------------------------
    # List invoices
    # ------------------------------------------------------------------

    @staticmethod
    async def list_invoices(
        db: AsyncSession,
        *,
        status: Optional[str] = None,
        contact_id: Optional[uuid.UUID] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        limit: int = 50,
        offset: int = 0,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[InvoiceResponse], int]:
        """List invoices with optional filters. Returns (items, total_count).

        ``entity_id`` is the company whose book is being read (issue #5):
        only invoices stamped with that company are returned, so a newly
        formed company starts with an empty Invoices panel and one company's
        invoices never appear under another.  ``None`` keeps the legacy
        unscoped listing (every row, including entity-owned ones) for a
        deployment or client that has no company scope — the UI always sends
        the selected company.
        """
        stmt = select(Invoice).options(selectinload(Invoice.lines).selectinload(InvoiceLine.tax_jurisdiction))

        if entity_id is not None:
            stmt = stmt.where(Invoice.entity_id == entity_id)
        if status:
            stmt = stmt.where(Invoice.status == status)
        if contact_id:
            stmt = stmt.where(Invoice.contact_id == contact_id)
        if date_from:
            stmt = stmt.where(Invoice.issue_date >= date_from)
        if date_to:
            stmt = stmt.where(Invoice.issue_date <= date_to)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(Invoice.created_at.desc()).offset(offset).limit(limit)
        result = await db.execute(stmt)
        invoices = list(result.scalars().all())

        # F64-3b — one extra query for the page's allocations, never a lazy
        # load per row.
        settlements: dict[uuid.UUID, InvoiceSettlement] = {}
        if invoices:
            try:
                rows = (
                    await db.execute(
                        select(InvoiceSettlement)
                        .where(
                            InvoiceSettlement.invoice_id.in_(
                                [invoice.id for invoice in invoices]
                            )
                        )
                        .order_by(
                            InvoiceSettlement.settled_on,
                            InvoiceSettlement.created_at,
                        )
                    )
                ).scalars().all()
                # The list response keeps its old single-settlement field:
                # the FIRST allocation wins, never the last one inserted.
                for row in rows:
                    if isinstance(row, InvoiceSettlement):
                        settlements.setdefault(row.invoice_id, row)
            except (OperationalError, ProgrammingError, StopAsyncIteration) as exc:
                if not _settlement_lookup_unavailable(exc):
                    raise
                logger.warning(
                    "invoice settlements unavailable for the page: %s", exc
                )
                settlements = {}
        return [
            _invoice_to_response(invoice, settlements.get(invoice.id))
            for invoice in invoices
        ], total

    # ------------------------------------------------------------------
    # Mark as viewed (Sent → Viewed)
    # ------------------------------------------------------------------

    @staticmethod
    async def mark_as_viewed(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Mark invoice as viewed by customer: Sent → Viewed.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if not in Sent status.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "sent":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "viewed")

        invoice.status = "viewed"
        invoice.viewed_at = datetime.now(timezone.utc)
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Mark as paid (Sent/Viewed/Overdue → Paid)
    # ------------------------------------------------------------------

    @staticmethod
    async def mark_as_paid(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Mark invoice as paid: Sent/Viewed/Overdue/Partially paid → Paid.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if status cannot transition to paid.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        # ``partially_paid`` is the same receivable with less cash against it;
        # declaring the balance paid by hand must not require a fake receipt
        # first (P3).
        allowed = {"sent", "viewed", "overdue", "partially_paid"}
        if invoice.status not in allowed:
            raise InvoiceLifecycleError(invoice_id, invoice.status, "paid")

        invoice.status = "paid"
        invoice.paid_at = datetime.now(timezone.utc)
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        # Update contact AR balance
        await InvoiceService._update_contact_balance(db, invoice.contact_id)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # F64-3b — settle a foreign invoice: the explicit allocation plus the
    # realised exchange difference.
    # ------------------------------------------------------------------

    @staticmethod
    async def get_settlement(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> Optional[InvoiceSettlementResponse]:
        """The FIRST stored allocation for an invoice, or None (F64-3b).

        An invoice may now carry several settlements; this single-settlement
        read keeps its old shape for clients that predate
        ``GET /{invoice_id}/settlements``. "First" is the settlement-date
        order the ledger actually happened in, not insertion order.
        """
        settlement = (
            await db.execute(
                select(InvoiceSettlement)
                .where(InvoiceSettlement.invoice_id == invoice_id)
                .order_by(
                    InvoiceSettlement.settled_on,
                    InvoiceSettlement.created_at,
                )
                .limit(1)
            )
        ).scalars().first()
        if not isinstance(settlement, InvoiceSettlement):
            return None
        return _settlement_to_response(settlement)

    @staticmethod
    async def list_settlements(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceSettlementsResponse:
        """Every allocation against an invoice, with the document's balance.

        The totals come from the SAME ordered rows the response carries, so a
        client summing the list and reading the header can never disagree.
        ``amount_document_outstanding`` is floored at zero: legacy data whose
        settlements predate ``amount_document`` (backfilled at the invoice
        total) can, at worst, read as fully settled, never as negative due.
        """
        invoice = await db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        rows = (
            await db.execute(
                select(InvoiceSettlement)
                .where(InvoiceSettlement.invoice_id == invoice_id)
                .order_by(
                    InvoiceSettlement.settled_on,
                    InvoiceSettlement.created_at,
                )
            )
        ).scalars().all()
        settlements = [
            row for row in rows if isinstance(row, InvoiceSettlement)
        ]
        settled_document = sum(row.amount_document for row in settlements)
        return InvoiceSettlementsResponse(
            invoice_id=invoice.id,
            status=invoice.status,
            amount_document_settled=settled_document,
            amount_document_outstanding=max(
                0, invoice.total - settled_document
            ),
            amount_base_settled=sum(row.amount_base for row in settlements),
            settlements=[
                _settlement_to_response(row) for row in settlements
            ],
        )

    @staticmethod
    async def settle_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
        data: InvoiceSettle,
    ) -> InvoiceSettlementResponse:
        """Allocate one receipt to an invoice and post its clearings.

        The invoice journal carried AR at the invoice-date rate (F64-3a) in
        base; the bank credits base cash. Each settlement posts DR bank
        ``amount_base``; CR AR ``ar_base``; the signed difference to Exchange
        Gain (4900) or Exchange Loss (5900). ``amount_document`` is the
        portion of the INVOICE's own total this receipt settles, so the sum
        over an invoice's settlements can never pass its total — the journal
        AR is only ever cleared once.

        A foreign invoice allocates ``ar_base`` at its stored rate; the
        settlement that closes the invoice takes ``journal AR − Σ existing
        ar_base`` instead, so the allocations sum to the journal's AR leg
        EXACTLY and no rounding residue is left behind. A same-currency
        invoice has rate 1: ``ar_base == amount_document`` and the realised
        difference is zero, which is why the cash must equal the document
        portion — a discount is not an exchange difference.

        A retry reuses the deterministic receipt for its position in the
        sequence and returns the stored allocation instead of posting twice.

        The receipt posts directly, like mark-as-paid: it records a base cash
        fact the bank already made. The DOCUMENT passed the approval gate when
        it was approved; this entry only clears the receivable it created.
        """
        from src.models.entity import Entity
        from src.models.transaction import Transaction
        from src.services import fx
        from src.services.coa_service import CoaService
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionService,
            TransactionServiceError,
        )
        from src.validators.transaction import PostingCreate, TransactionCreate

        from sqlalchemy.exc import IntegrityError

        invoice = (
            await db.execute(
                select(Invoice)
                .where(Invoice.id == invoice_id)
                .options(selectinload(Invoice.lines))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status == "cancelled":
            raise InvoiceServiceError(
                f"Invoice {invoice_id} is cancelled; a cancelled invoice "
                "cannot be settled.",
                status_code=422,
                error_type="invoice_cancelled",
            )

        settlement_rows = (
            await db.execute(
                select(InvoiceSettlement)
                .where(InvoiceSettlement.invoice_id == invoice.id)
                .order_by(
                    InvoiceSettlement.settled_on,
                    InvoiceSettlement.created_at,
                )
            )
        ).scalars().all()
        settlements = [
            row for row in settlement_rows
            if isinstance(row, InvoiceSettlement)
        ]
        settled_document = sum(row.amount_document for row in settlements)

        # A credited invoice has already had its receivable reversed by the
        # credit note's journal; settling it would clear the same AR twice.
        credit_rows = (
            await db.execute(
                select(CreditNote).where(CreditNote.invoice_id == invoice.id)
            )
        ).scalars().all()
        if any(isinstance(row, CreditNote) for row in credit_rows):
            raise InvoiceServiceError(
                f"Invoice {invoice_id} has a credit note; its receivable was "
                "already reversed, so there is nothing to settle.",
                status_code=422,
                error_type="invoice_credited",
            )

        # The invoice's own total is the cap: a settlement allocates document
        # minor units, and the ledger can only clear what the invoice states.
        outstanding_document = invoice.total - settled_document
        amount_document = int(data.amount_document)
        if amount_document > outstanding_document:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} has {outstanding_document} document "
                f"minor units outstanding; a settlement of {amount_document} "
                "would exceed it.",
                status_code=422,
                error_type="invoice_over_settled",
            )

        if invoice.transaction_id is None:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} has no journal entry; approve it before "
                "settling it.",
                status_code=422,
                error_type="invoice_not_approved",
            )

        entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        # Same-currency is a rate of 1, not a missing rate: the invoice's
        # currency is compared with the entity's, exactly as the posting
        # builder does, so a legacy NULL entity reads as the request's base.
        entity = await db.get(Entity, entity_id) if entity_id is not None else None
        stored_currency = (
            getattr(entity, "currency", None) if entity is not None else None
        )
        entity_currency = (
            stored_currency.strip().upper()
            if isinstance(stored_currency, str) and stored_currency.strip()
            else None
        )
        invoice_currency = (invoice.currency or "").upper() or (
            entity_currency or "GBP"
        )
        rate_e8 = getattr(invoice, "exchange_rate_e8", None)
        foreign = (
            entity_currency is not None
            and invoice_currency != entity_currency
        )
        if foreign and rate_e8 is None:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} is in {invoice_currency} and the entity "
                f"keeps its books in {entity_currency}, but the invoice stores "
                "no exchange rate — a foreign settlement is never translated "
                "at a guess.",
                status_code=422,
                error_type="fx_rate_required",
            )
        journal = await db.get(
            Transaction,
            invoice.transaction_id,
            options=[selectinload(Transaction.postings)],
        )
        if journal is None or journal.status != "posted":
            raise InvoiceServiceError(
                f"Invoice {invoice_id} has no posted journal entry (approve "
                "it first); a settlement clears a receivable that exists.",
                status_code=422,
                error_type=(
                    "invoice_journal_not_posted"
                    if journal is not None
                    else "invoice_not_approved"
                ),
            )

        # ``paid`` stays reachable for a legacy one-shot row whose stored
        # ``amount_document`` (backfilled at the invoice total) still leaves
        # document outstanding; the over-settlement cap above is what stops a
        # paid invoice being settled again.
        if invoice.status not in {
            "sent", "viewed", "overdue", "partially_paid", "paid"
        }:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} is {invoice.status!r}; settle it only "
                "after it has been issued (send it first).",
                status_code=422,
                error_type="invoice_not_issued",
            )

        # F64-3c — a revaluation at a period end on/after this cash date
        # means the period's postings were not final; settling inside it
        # would double-count against the reversal.
        from src.models.fx_revaluation import FxRevaluation

        revalued_rows = (
            await db.execute(
                select(FxRevaluation).where(
                    FxRevaluation.invoice_id == invoice.id,
                    FxRevaluation.period_end >= data.settled_on,
                )
            )
        ).scalars().all()
        revalued = next(
            (row for row in revalued_rows if isinstance(row, FxRevaluation)),
            None,
        )
        if revalued is not None:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} was revalued at "
                f"{revalued.period_end.isoformat()}; settling on "
                f"{data.settled_on.isoformat()} would double-count against "
                "the revaluation reversal. Settle on or after "
                f"{(revalued.period_end + timedelta(days=1)).isoformat()}.",
                status_code=409,
                error_type="fx_settlement_after_revaluation",
            )

        bank = await CoaService.get_account_by_code(
            db, data.bank_account_code.strip(), entity_id=entity_id
        )
        if bank is None or bank.category != "Asset" or bank.type != "Bank":
            raise InvoiceServiceError(
                f"bank account {data.bank_account_code!r} is not a Bank "
                "account in this entity's chart of accounts — add it or "
                "correct the code.",
                status_code=422,
                error_type="invoice_bank_account_missing",
            )

        ar_account = await CoaService.get_account_by_code(
            db, "1100", entity_id=entity_id
        )
        journal_ar_total = 0
        if ar_account is not None:
            journal_ar_total = sum(
                p.debit_amount - p.credit_amount
                for p in journal.postings
                if p.account_id == ar_account.id
            )
        if ar_account is None or journal_ar_total <= 0:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} journal has no receivable to clear "
                "(no 1100 debit); refusing to settle a malformed entry.",
                status_code=422,
                error_type="invoice_journal_malformed",
            )

        amount_base = int(data.amount_base)
        allocated_ar = (
            fx.translate(amount_document, rate_e8)
            if foreign
            else amount_document
        )
        # Same currency is rate 1 and no realised difference: the cash and
        # the document portion are the same fact, so a mismatch is a client
        # error (a discount belongs in a credit note, not an FX gain/loss).
        if not foreign and amount_base != amount_document:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} is in the entity's own currency; the "
                f"receipt of {amount_base} must equal the document portion "
                f"{amount_document} settled (there is no exchange difference "
                "to realise).",
                status_code=422,
                error_type="invoice_settlement_amount_mismatch",
            )

        # The journal's AR leg is the source of truth: the closing settlement
        # takes the residue, so Σ ar_base == journal AR to the penny even when
        # the rate rounds every earlier share up.
        ar_remaining = journal_ar_total - sum(
            row.ar_base for row in settlements
        )
        closes_invoice = settled_document + amount_document == invoice.total
        if closes_invoice:
            ar_base = ar_remaining
        else:
            ar_base = min(allocated_ar, ar_remaining)
        if ar_base <= 0:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} journal's receivable is already fully "
                "allocated by existing settlements; refusing to allocate "
                "more than remains.",
                status_code=422,
                error_type="invoice_journal_malformed",
            )

        difference = amount_base - ar_base
        fx_account = None
        if difference > 0:
            fx_account = await CoaService.get_account_by_code(
                db, "4900", entity_id=entity_id
            )
            if fx_account is None:
                raise InvoiceServiceError(
                    "the chart of accounts has no '4900 Exchange Gain "
                    "(realised)' account, so the realised gain cannot be "
                    "posted. Add it as a Revenue account and settle again.",
                    status_code=422,
                    error_type="invoice_fx_account_missing",
                )
            if (fx_account.category, fx_account.type) != ("Revenue", "Revenue"):
                raise InvoiceServiceError(
                    f"account 4900 is {fx_account.category}/{fx_account.type}, "
                    "not Revenue/Revenue: a realised gain cannot be credited "
                    "there. Correct the account or add the right one.",
                    status_code=422,
                    error_type="invoice_fx_account_missing",
                )
        elif difference < 0:
            fx_account = await CoaService.get_account_by_code(
                db, "5900", entity_id=entity_id
            )
            if fx_account is None:
                raise InvoiceServiceError(
                    "the chart of accounts has no '5900 Exchange Loss "
                    "(realised)' account, so the realised loss cannot be "
                    "posted. Add it as an Expense account and settle again.",
                    status_code=422,
                    error_type="invoice_fx_account_missing",
                )
            if (fx_account.category, fx_account.type) != ("Expense", "Expense"):
                raise InvoiceServiceError(
                    f"account 5900 is {fx_account.category}/{fx_account.type}, "
                    "not Expense/Expense: a realised loss cannot be debited "
                    "there. Correct the account or add the right one.",
                    status_code=422,
                    error_type="invoice_fx_account_missing",
                )

        reference = invoice.reference or str(invoice.id)
        postings = [
            PostingCreate(
                account_id=bank.id,
                debit_amount=amount_base,
                description=f"Settlement of {reference} — bank",
            ),
            PostingCreate(
                account_id=ar_account.id,
                credit_amount=ar_base,
                description=f"Settlement of {reference} — Accounts Receivable",
            ),
        ]
        if difference > 0 and fx_account is not None:
            postings.append(
                PostingCreate(
                    account_id=fx_account.id,
                    credit_amount=difference,
                    description=f"Settlement of {reference} — Exchange Gain",
                )
            )
        elif difference < 0 and fx_account is not None:
            postings.append(
                PostingCreate(
                    account_id=fx_account.id,
                    debit_amount=-difference,
                    description=f"Settlement of {reference} — Exchange Loss",
                )
            )

        base_currency = journal.base_currency or entity_currency or "GBP"
        # One deterministic key per POSITION in the sequence, not per invoice:
        # a retried partial reuses its own receipt, and the next partial can
        # post a new one without colliding.
        idempotency_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"invoice-settlement:{invoice.id}:{len(settlements)}",
        )
        try:
            receipt = await TransactionService.create_transaction(
                db,
                TransactionCreate(
                    description=f"Settlement of {reference}",
                    contact_id=invoice.contact_id,
                    currency=base_currency,
                    effective_date=data.settled_on,
                    postings=postings,
                    idempotency_key=idempotency_key,
                ),
                entity_id=entity_id,
                document_total=amount_base,
            )
        except IdempotencyConflictError as exc:
            # A previous attempt got as far as posting the receipt but never
            # wrote the allocation. Reuse it ONLY if it encodes this same
            # settlement; a retry with a corrected amount must not create a
            # row that contradicts the posted journal.
            receipt = (
                await db.execute(
                    select(Transaction)
                    .where(Transaction.id == exc.existing_transaction_id)
                    .options(selectinload(Transaction.postings))
                )
            ).scalar_one_or_none()
            if receipt is None:
                raise
            bank_debit = sum(
                p.debit_amount
                for p in receipt.postings
                if p.account_id == bank.id
            )
            if (
                receipt.effective_date != data.settled_on
                or bank_debit != amount_base
            ):
                raise InvoiceServiceError(
                    f"Invoice {invoice_id} already has a settlement receipt "
                    f"for {bank_debit} on "
                    f"{receipt.effective_date}; this request asks for "
                    f"{amount_base} on {data.settled_on}. Reverse the "
                    "existing receipt before recording a different one.",
                    status_code=409,
                    error_type="invoice_settlement_conflict",
                ) from exc
        except IntegrityError:
            # Two callers raced the deterministic key. The loser re-reads
            # the winner's receipt and follows the same validation path.
            await db.rollback()
            receipt = (
                await db.execute(
                    select(Transaction)
                    .where(Transaction.idempotency_key == idempotency_key)
                    .options(selectinload(Transaction.postings))
                )
            ).scalar_one_or_none()
            if receipt is None:
                raise
        except TransactionServiceError as exc:
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type="invoice_settlement_refused",
            ) from exc

        if receipt.status == "draft":
            from src.services.transaction_service import (
                TransactionNotDraftError,
            )

            try:
                await TransactionService.post_transaction(
                    db, receipt.id, entity_id=entity_id
                )
            except TransactionNotDraftError:
                # The concurrent caller posted it first; that is the state
                # this call wanted.
                receipt = await db.get(Transaction, receipt.id)

        settlement = InvoiceSettlement(
            invoice_id=invoice.id,
            transaction_id=receipt.id,
            entity_id=entity_id,
            amount_document=amount_document,
            amount_base=amount_base,
            ar_base=ar_base,
            fx_difference=difference,
            settled_on=data.settled_on,
        )
        db.add(settlement)
        # The status is a fact about the DOCUMENT, derived from the cumulative
        # allocation: a receipt that leaves any of it unsettled is partial.
        # ``paid_at`` is the closing receipt's date, not the moment the row
        # was keyed in (a backdated receipt must not move revenue into
        # today's period through the declared-paid path).
        if settled_document + amount_document == invoice.total:
            invoice.status = "paid"
            invoice.paid_at = datetime.combine(
                data.settled_on, datetime.min.time(), tzinfo=timezone.utc
            )
        else:
            invoice.status = "partially_paid"
            invoice.paid_at = None
        invoice.updated_at = datetime.now(timezone.utc)
        try:
            await db.commit()
        except IntegrityError:
            # Two callers raced the same receipt: the unique transaction_id
            # won for the other one. Return what was stored — never a 500
            # after the receipt it may share was already posted.
            await db.rollback()
            existing = (
                await db.execute(
                    select(InvoiceSettlement).where(
                        InvoiceSettlement.transaction_id == receipt.id
                    )
                )
            ).scalar_one_or_none()
            if isinstance(existing, InvoiceSettlement):
                return _settlement_to_response(existing)
            raise
        await db.refresh(settlement)

        await InvoiceService._update_contact_balance(db, invoice.contact_id)
        return _settlement_to_response(settlement)

    @staticmethod
    async def _post_invoice_reversal(db: AsyncSession, invoice: Invoice) -> None:
        """Post the compensating entry for a cancelled invoice (F55 fix).

        After F55 an approved-but-unsent invoice is still ``draft`` while its
        linked journal is ``posted``; cancelling it must not orphan those
        postings. The original journal is append-only and keeps its
        ``posted`` status (the invoice's link still points at it); a NEW
        journal with the same legs, debit and credit swapped, is posted for
        today. Reusing :meth:`build_invoice_postings` is what makes the
        reversal the exact mirror of what approval posted — the legs are
        never reimplemented here.
        """
        from src.models.transaction import Transaction
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionService,
            TransactionServiceError,
        )
        from src.validators.transaction import PostingCreate, TransactionCreate

        postings = await InvoiceService.build_invoice_postings(db, invoice)
        reversed_postings = [
            PostingCreate(
                account_id=p.account_id,
                debit_amount=p.credit_amount,  # swapped
                credit_amount=p.debit_amount,  # swapped
                description=f"Reversal of {p.description}",
            )
            for p in postings
        ]
        reference = invoice.reference or "INV"
        entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
        data = TransactionCreate(
            # Deterministic: a retried cancel cannot post the mirror twice.
            idempotency_key=uuid.uuid5(
                uuid.NAMESPACE_URL, f"invoice-cancellation:{invoice.id}"
            ),
            description=f"Reversal of {reference} (invoice cancelled)",
            effective_date=date.today(),
            contact_id=invoice.contact_id,
            currency=invoice.currency,
            postings=reversed_postings,
        )
        try:
            reversal = await TransactionService.create_transaction(
                db,
                data,
                entity_id=entity_id,
                # F64-3: base legs from the builder, translated once.
                postings_in_base=getattr(invoice, "exchange_rate_e8", None)
                is not None,
                rate_e8=getattr(invoice, "exchange_rate_e8", None),
                document_total=getattr(invoice, "subtotal", 0)
                + getattr(invoice, "vat_total", 0),
            )
        except IdempotencyConflictError as exc:
            reversal = await db.get(Transaction, exc.existing_transaction_id)
            if reversal is None:
                raise InvoiceServiceError(
                    exc.message,
                    status_code=exc.status_code,
                    error_type="invoice_journal_refused",
                ) from exc
        except TransactionServiceError as exc:
            # Same translation as the credit note and approve_invoice: a
            # refused reversal journal (a pre-fix GBP invoice on a USD
            # entity) is a typed 422 on the cancel route, not a 500.
            await db.rollback()
            raise InvoiceServiceError(
                exc.message,
                status_code=exc.status_code,
                error_type="invoice_journal_refused",
            ) from exc
        # A previous attempt may have posted the mirror and then failed
        # before the invoice was marked cancelled; posting again would double
        # it, so only a still-draft reversal is posted.
        if reversal.status == "draft":
            try:
                await TransactionService.post_transaction(db, reversal.id)
            except TransactionServiceError as exc:
                await db.rollback()
                raise InvoiceServiceError(
                    exc.message,
                    status_code=exc.status_code,
                    error_type="invoice_journal_refused",
                ) from exc

    @staticmethod
    async def cancel_invoice(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> InvoiceResponse:
        """Cancel a draft invoice: Draft → Cancelled.

        Only draft invoices can be cancelled directly; sent invoices require
        a credit note instead.

        F55: "draft" is not the same as "nothing posted". An approved-but-
        unsent invoice is still ``draft`` while its linked journal is
        ``posted``, and a pending one has a ``draft`` journal. Cancelling
        therefore handles the linked journal:
        - posted → post a reversing journal (the same builder's legs, debit
          and credit swapped, dated today) and keep the original posted;
        - draft → unlink and discard it (nothing reached the ledger);
        - none → nothing to do.
        Without this the invoice was cancelled while its postings stayed live,
        and both a credit note and a reject then refused: a dead end.

        Point 6: cancellation is a whole reversal, so any stock approval
        issued comes back — including the approval-pending case, where the
        journal draft is discarded and the shelf would otherwise stay short.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if not in Draft status.
        """
        from src.models.transaction import Transaction

        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status != "draft":
            raise InvoiceLifecycleError(invoice_id, invoice.status, "cancelled")

        tx = None
        if invoice.transaction_id is not None:
            tx = await db.get(Transaction, invoice.transaction_id)

        if tx is not None and tx.status == "posted":
            await InvoiceService._post_invoice_reversal(db, invoice)
        elif tx is not None and tx.status == "draft":
            # Approval pending: nothing posted, so there is nothing to
            # reverse. Unlink first — the FK is ON DELETE RESTRICT — then
            # discard the journal draft.
            invoice.transaction_id = None
            await db.flush()
            await db.delete(tx)

        # Point 6 — the units go back with the reversal (a no-op when the
        # invoice never issued stock, which is the ordinary case).
        await InvoiceService._restore_stock(db, invoice)

        invoice.status = "cancelled"
        invoice.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(invoice)

        return _invoice_to_response(invoice)

    # ------------------------------------------------------------------
    # Check overdue
    # ------------------------------------------------------------------

    @staticmethod
    async def check_overdue(
        db: AsyncSession,
    ) -> list[InvoiceResponse]:
        """Auto-detect and mark overdue invoices.

        Finds invoices where due_date < today and status is sent/viewed
        (not yet paid or cancelled), and transitions them to 'overdue'.
        Returns the list of newly overdue invoices.
        """
        today = date.today()

        stmt = (
            select(Invoice)
            .options(selectinload(Invoice.lines))
            .where(
                Invoice.due_date < today,
                Invoice.status.in_(["sent", "viewed"]),
            )
        )
        result = await db.execute(stmt)
        overdue = list(result.scalars().all())

        now = datetime.now(timezone.utc)
        for invoice in overdue:
            invoice.status = "overdue"
            invoice.updated_at = now

        if overdue:
            await db.commit()

        return [_invoice_to_response(i) for i in overdue]

    # ------------------------------------------------------------------
    # Create credit note
    # ------------------------------------------------------------------

    @staticmethod
    async def create_credit_note(
        db: AsyncSession,
        invoice_id: uuid.UUID,
        reason: Optional[str] = None,
        lines: Optional[list[CreditNoteLineCreate]] = None,
    ) -> CreditNoteResponse:
        """Credit an invoice, in full or in part, naming what came back.

        WITHOUT lines the note credits the REMAINING uncredited gross
        (``gross - already credited``), which is what "credit the rest" means
        in instalments; a second "full" credit can no longer over-credit by
        construction, and the monetary cap still refuses one that would. The
        note closes the invoice, so every remaining unit of stock comes back
        (``restore_for_invoice``). Value alone cannot say which units came
        back, so a no-lines credit never returns a partial quantity.

        WITH lines each line names an invoice line and a quantity (point 7).
        The line's description, unit price, rate label, revenue account, tax
        treatment and stocked item are inherited from that invoice line; only
        an explicit override replaces one. The credited revenue and VAT are
        exactly those lines, valued by the same per-tax-system resolution the
        invoice uses, and the reversed cost is exactly the stored cost of the
        returned units (``returned_cost``: pro-rata, with the closing units
        taking the remainder so it reverses to the penny). Two ceilings hold:
        the monetary cap above, and a CUMULATIVE QUANTITY cap per invoice line
        across every credit note on the invoice — asking for more units than
        the line sold is a 422 that names the line and what is left.

        Point 8: a credit that CLOSES the invoice (its cumulative credits
        equal the gross) restores every remaining unit; one that does not
        restores exactly the quantities its lines name, and nothing for a
        service or goodwill line. A closing note's cost reversal therefore
        covers EVERY remaining unit too, not only the units its lines name
        (``_closing_cost_facts``): the shelf and the ledger return the same
        value even when a zero-priced stocked line is unnamed. Cancellation
        and rejection keep restoring everything through the same arithmetic.

        Raises:
            InvoiceNotFoundError if invoice does not exist.
            InvoiceLifecycleError if invoice cannot be credited.
            InvoiceServiceError (422 ``invoice_over_credited``) when the
            cumulative credit would exceed the invoice gross;
            (422 ``invoice_over_credited_quantity``) when a named line would
            return more units than it sold.
        """
        invoice = await db.get(
            Invoice,
            invoice_id,
            options=[selectinload(Invoice.lines)],
        )
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        if invoice.status in ("draft", "cancelled"):
            raise InvoiceLifecycleError(
                invoice_id, invoice.status, "credit-credited"
            )

        gross = invoice.subtotal + invoice.vat_total

        # Credit notes may be issued in instalments, so the cap is their sum,
        # not "has this invoice been credited at all" (P3). ONE query, read
        # before anything is written: an over-credit must leave no row.
        existing_rows = (
            await db.execute(
                select(CreditNote).where(CreditNote.invoice_id == invoice_id)
            )
        ).scalars().all()
        credited_before = sum(
            abs(row.total)
            for row in existing_rows
            if isinstance(row, CreditNote)
        )

        facts: list[CreditLineFact] = []
        if lines:
            # The same per-tax-system rule the create/re-price paths use: a
            # credit note cannot be priced by a looser one.
            entity_id = await InvoiceService._invoice_entity_scope(db, invoice)
            tax_system = await InvoiceService._entity_tax_system(db, entity_id)
            facts = await InvoiceService._resolve_credit_lines(
                db, invoice, lines, entity_id, tax_system
            )
            cn_total = -sum(fact.net_pence + fact.vat_pence for fact in facts)
        else:
            # Default: everything still uncredited, so a second "full" credit
            # is the remainder rather than a second invoice total.
            cn_total = -(gross - credited_before)

        if cn_total >= 0:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} would be credited by nothing: the note "
                "prices no value (or the invoice is already fully credited).",
                status_code=422,
                error_type="invoice_credit_amount_invalid",
            )

        credited_after = credited_before + abs(cn_total)
        if credited_after > gross:
            raise InvoiceServiceError(
                f"Invoice {invoice_id} has only "
                f"{max(0, gross - credited_before)} document minor units "
                f"left to credit; this note of {abs(cn_total)} would exceed "
                "the invoice gross.",
                status_code=422,
                error_type="invoice_over_credited",
            )

        # Only a credit that closes the invoice cancels it; a partial credit
        # leaves the lifecycle where it was (a paid invoice stays paid).
        closes_invoice = credited_after == gross

        # Point 8 meets point 6 — a CLOSING credit restores EVERY remaining
        # unit (``restore_for_invoice``), so its cost reversal must cover
        # every remaining unit too, not only the units its lines name. A
        # zero-priced stocked line adds nothing to the invoice gross, so a
        # note can name only the paid line, close the invoice, and still
        # bring that stock back — its cost must be reversed or the shelf
        # returns value the ledger never books. The remainder is derived from
        # the ACCOUNTING record (``line.cost_pence`` less what earlier notes
        # reversed), not from the movements, so it cannot double-count a
        # batch a prior credit note already returned. Computed BEFORE the
        # note is added, so its own lines are not part of "already".
        closing_cost_lines = (
            await InvoiceService._closing_cost_facts(db, invoice)
            if closes_invoice and facts
            else None
        )

        reference = await InvoiceService._generate_cn_reference(db)

        # The lines are built first and attached through the relationship, so
        # their FK is filled by the flush regardless of how the database
        # returns server defaults.
        stored_lines = [
            CreditNoteLine(
                invoice_line_id=fact.invoice_line_id,
                item_id=fact.item_id,
                description=fact.description,
                quantity=fact.quantity,
                unit_price=fact.unit_price,
                vat_rate=fact.vat_rate,
                net_pence=fact.net_pence,
                vat_pence=fact.vat_pence,
                cost_pence=fact.cost_pence,
            )
            for fact in facts
        ]
        credit_note = CreditNote(
            invoice_id=invoice_id,
            reference=reference,
            contact_id=invoice.contact_id,
            total=cn_total,
            reason=reason,
            lines=stored_lines,
        )
        db.add(credit_note)

        if closes_invoice:
            invoice.status = "cancelled"
            invoice.updated_at = datetime.now(timezone.utc)

        # The rows, the stock movements and the journal commit together.
        # ``flush`` gives the note its id without committing it; the stock is
        # staged BEFORE the journal so a refused journal rolls the movements
        # back with it (approve_invoice's own discipline), and a refusal here
        # rolls the rows back too.
        await db.flush()
        try:
            if closes_invoice:
                # Point 8 — a closing credit is a WHOLE reversal: everything
                # still out comes back, whatever earlier partials returned.
                await InvoiceService._restore_stock(db, invoice)
            elif facts:
                quantities: dict[uuid.UUID, int] = {}
                for fact in facts:
                    if fact.invoice_line_id is None or fact.item_id is None:
                        continue
                    quantities[fact.invoice_line_id] = (
                        quantities.get(fact.invoice_line_id, 0) + fact.quantity
                    )
                await InvoiceService._restore_stock_lines(
                    db, invoice, quantities
                )
            await InvoiceService._post_credit_note_to_gl(
                db,
                invoice,
                cn_total,
                credited_before_document=credited_before,
                closes_invoice=closes_invoice,
                credit_lines=facts if lines else None,
                closing_cost_lines=closing_cost_lines,
            )
        except InvoiceServiceError:
            await db.rollback()
            raise

        await db.commit()
        # Only the server-default timestamp needs reloading: a plain refresh()
        # would also EXPIRE the lines, and an expired row cannot be read
        # synchronously in the async response mapper.
        await db.refresh(credit_note, attribute_names=["created_at"])

        # Update contact AR balance
        await InvoiceService._update_contact_balance(db, invoice.contact_id)

        return _credit_note_to_response(credit_note, stored_lines)

    @staticmethod
    async def _credit_line_history(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """What every credit note on this invoice already returned per line.

        ``{invoice_line_id: (quantity, cost_pence)}`` across ALL the
        invoice's credit notes — the quantity analogue of the monetary cap,
        and the cost already reversed on that line. ONE grouped query, so the
        guard cannot drift between the lines it checks.
        """
        rows = await db.execute(
            select(
                CreditNoteLine.invoice_line_id,
                func.sum(CreditNoteLine.quantity),
                func.sum(CreditNoteLine.cost_pence),
            )
            .join(CreditNote, CreditNote.id == CreditNoteLine.credit_note_id)
            .where(
                CreditNote.invoice_id == invoice_id,
                CreditNoteLine.invoice_line_id.is_not(None),
            )
            .group_by(CreditNoteLine.invoice_line_id)
        )
        return {
            line_id: (int(quantity or 0), int(cost or 0))
            for line_id, quantity, cost in rows.all()
        }

    @staticmethod
    async def _closing_cost_facts(
        db: AsyncSession,
        invoice: Invoice,
    ) -> list[CreditLineFact]:
        """The cost of EVERY unit still out, for a credit that closes (point 6/8).

        A closing credit restores every remaining unit through
        ``restore_for_invoice``, so the journal must reverse every remaining
        unit's cost — otherwise the shelf returns value the ledger never
        books. That is not the same as the units the note NAMES: a
        zero-priced stocked line contributes no gross, so a note can name
        only the paid line and still close the invoice while that stock comes
        back.

        Per invoice line the remaining cost is ``line.cost_pence`` less what
        earlier credit notes already reversed (``CreditNoteLine.cost_pence``,
        the accounting record — never the movements, which is what keeps the
        journal from double-counting a batch a prior note returned). It is
        the same closing-remainder rule ``returned_cost`` applies, so the
        cumulative reversal is the line's cost to the penny. A service line,
        a goodwill line or a line whose cost is already fully reversed
        contributes nothing.
        """
        history = await InvoiceService._credit_line_history(db, invoice.id)
        facts: list[CreditLineFact] = []
        for line in getattr(invoice, "lines", None) or []:
            if getattr(line, "inventory_item_id", None) is None:
                continue
            total_cost = int(getattr(line, "cost_pence", 0) or 0)
            if total_cost <= 0:
                continue
            already_quantity, already_cost = history.get(line.id, (0, 0))
            remaining_cost = max(0, total_cost - already_cost)
            if remaining_cost <= 0:
                continue
            facts.append(
                CreditLineFact(
                    invoice_line_id=line.id,
                    item_id=line.inventory_item_id,
                    description=line.description,
                    quantity=max(0, line.quantity - already_quantity),
                    unit_price=0,
                    vat_rate="",
                    net_pence=0,
                    vat_pence=0,
                    cost_pence=remaining_cost,
                    revenue_account_code=(
                        line.revenue_account_code
                        or DEFAULT_REVENUE_ACCOUNT_CODE
                    ),
                )
            )
        return facts

    @staticmethod
    async def _resolve_credit_lines(
        db: AsyncSession,
        invoice: Invoice,
        lines: list[CreditNoteLineCreate],
        entity_id: Optional[uuid.UUID],
        tax_system: str,
    ) -> list[CreditLineFact]:
        """Turn the request's lines into priced, guarded credit facts.

        A line naming an invoice line inherits everything the sale said —
        description, price, rate, revenue account, jurisdiction and stocked
        item — and only the fields it states override them: the caller must
        not have to restate the invoice to return one unit. A line with no
        invoice line is a goodwill line: it must carry its own price, debits
        revenue and credits nothing back to stock.

        The QUANTITY guard is cumulative and per invoice line: the units this
        request names, added to everything already credited on that line,
        may not exceed what the line sold. The refusal names the line and
        what is left, because "returned too many" without the line is a
        puzzle, and it is checked before any row is written.
        """
        by_id = {
            line.id: line
            for line in (invoice.lines or [])
            if getattr(line, "id", None) is not None
        }
        # Only a line that NAMES an invoice line needs the history: a
        # goodwill-only note never touches the credit-note lines table.
        history = (
            await InvoiceService._credit_line_history(db, invoice.id)
            if any(
                getattr(line_data, "invoice_line_id", None) is not None
                for line_data in lines
            )
            else {}
        )
        requested: dict[uuid.UUID, int] = {}
        facts: list[CreditLineFact] = []

        for line_data in lines:
            invoice_line_id = getattr(line_data, "invoice_line_id", None)
            source = None
            if invoice_line_id is not None:
                source = by_id.get(invoice_line_id)
                if source is None:
                    raise InvoiceServiceError(
                        f"Invoice {invoice.id} has no line {invoice_line_id} "
                        "to credit; a credit note can only return a line it "
                        "invoiced.",
                        status_code=422,
                        error_type="invoice_credit_line_unknown",
                    )

            if source is not None:
                already_quantity, already_cost = history.get(source.id, (0, 0))
                remaining = source.quantity - already_quantity
                this_note = requested.get(source.id, 0) + line_data.quantity
                if this_note > remaining:
                    raise InvoiceServiceError(
                        f"Invoice line {source.description!r} has only "
                        f"{max(0, remaining)} of {source.quantity} unit(s) "
                        f"left to credit; this note names {this_note}.",
                        status_code=422,
                        error_type="invoice_over_credited_quantity",
                    )
                requested[source.id] = this_note

                description = line_data.description or source.description
                unit_price = (
                    line_data.unit_price
                    if line_data.unit_price is not None
                    else source.unit_price
                )
                vat_rate = (
                    line_data.vat_rate
                    if line_data.vat_rate is not None
                    else source.vat_rate
                )
                revenue_code = (
                    line_data.revenue_account_code
                    or source.revenue_account_code
                    or DEFAULT_REVENUE_ACCOUNT_CODE
                )
                item_id = source.inventory_item_id
                if item_id is not None:
                    cost = returned_cost(
                        source.cost_pence or 0,
                        source.quantity,
                        already_quantity,
                        line_data.quantity,
                        already_cost,
                    )
                else:
                    cost = 0
                # Keep the running history honest for a second entry on the
                # same line inside one note.
                history[source.id] = (
                    already_quantity + line_data.quantity,
                    already_cost + cost,
                )
                jurisdiction_id = source.tax_jurisdiction_id
                reverse_charge = source.reverse_charge
            else:
                if line_data.unit_price is None:
                    raise InvoiceServiceError(
                        f"Credit line {line_data.description!r} names no "
                        "invoice line, so it must carry its own unit_price.",
                        status_code=422,
                        error_type="invoice_credit_line_unpriced",
                    )
                description = line_data.description or "Credit"
                unit_price = line_data.unit_price
                vat_rate = line_data.vat_rate
                revenue_code = (
                    line_data.revenue_account_code
                    or DEFAULT_REVENUE_ACCOUNT_CODE
                )
                item_id = None
                cost = 0
                jurisdiction_id = None
                reverse_charge = False

            # ONE tax table: the inherited (or overridden) label, jurisdiction
            # and reverse-charge flag go through the same resolver the sale
            # did, so a credit cannot be taxed by a looser rule.
            line_tax = await InvoiceService._resolve_line_tax(
                db,
                tax_system,
                SimpleNamespace(
                    description=description,
                    vat_rate=vat_rate,
                    tax_jurisdiction_id=jurisdiction_id,
                    tax_state=None,
                    reverse_charge=reverse_charge,
                ),
                entity_id,
            )
            net_pence = unit_price * line_data.quantity
            vat_pence, _ = InvoiceService._line_amounts(
                unit_price, line_data.quantity, line_tax.vat_rate_bp
            )
            facts.append(
                CreditLineFact(
                    invoice_line_id=invoice_line_id,
                    item_id=item_id,
                    description=description,
                    quantity=line_data.quantity,
                    unit_price=unit_price,
                    vat_rate=line_tax.vat_rate,
                    net_pence=net_pence,
                    vat_pence=vat_pence,
                    cost_pence=cost,
                    revenue_account_code=revenue_code,
                )
            )
        return facts

    # ------------------------------------------------------------------
    # Render the invoice document
    # ------------------------------------------------------------------

    @staticmethod
    async def render_invoice_html(db: AsyncSession, invoice: Invoice) -> str:
        """Render the invoice template to HTML, naming the real seller (F52).

        Split from :meth:`generate_pdf` so the printed document is testable
        without WeasyPrint. The seller block is resolved from the entity —
        the same entity the GL posting uses. There is no fallback: a missing
        seller identity raises :class:`SellerIdentityError` (422).

        The seller's registration lines print in the SELLER's jurisdiction's
        words (F63-6): ``Company No`` / ``VAT``, ``EIN`` / ``Sales tax
        permit``, or ``Registration No`` / ``VAT ID``. Only the labels vary —
        the numbers stay in ``company_number`` and ``vat_number``, and a line
        still prints only when its value exists.
        """
        from pathlib import Path

        from jinja2 import Environment, FileSystemLoader

        seller = await InvoiceService._resolve_invoice_seller(db, invoice)

        templates_dir = Path(__file__).resolve().parent.parent / "templates"
        env = Environment(loader=FileSystemLoader(str(templates_dir)))
        template = env.get_template("invoice_template.html")

        # Convert monetary amounts for display. The thousands separator is
        # not decoration: an invoice that reads "£12500.00" is the kind of
        # thing a customer misreads, and every accounting system prints the
        # comma. The SYMBOL is the invoice's own currency (F63-5): the code
        # row stays a fact, the symbol is presentation.
        def pence_to_pounds(pence: int) -> str:
            return f"{pence / 100:,.2f}"

        # A plain view of the seller: the template prints these attributes
        # directly, with no ``| default(...)`` literals anywhere.
        seller_view = SimpleNamespace(
            name=seller.name,
            address_line1=seller.address_line1,
            address_line2=seller.address_line2,
            city=seller.city,
            postcode=seller.postcode,
            # Issue #15 — with no postal country named, the seller's own
            # jurisdiction names it; the UK literal used to print on a US
            # company's invoices too.
            country=postal_country_for(
                getattr(seller, "jurisdiction", None), seller.country
            ),
            company_number=seller.company_number,
            vat_registered=seller.vat_registered,
            vat_number=seller.vat_number,
            email=seller.email,
            phone=seller.phone,
        )

        return template.render(
            invoice=invoice,
            seller=seller_view,
            pence_to_pounds=pence_to_pounds,
            # F63-5 — the symbol the amounts print with. The CODE still prints
            # in the currency row: presentation follows the entity, the fact
            # does not.
            currency_symbol=symbol_for(invoice.currency),
            # F63-6 C — what this jurisdiction calls the seller's registration
            # numbers. A US invoice says EIN, not Company No; the fields the
            # numbers live in do not change.
            identity_labels=identity_labels_for(
                getattr(seller, "jurisdiction", None),
                getattr(seller, "tax_system", None),
            ),
            # Issue #17 — what this jurisdiction calls the tax itself: a US
            # invoice prints "Sales tax" in the rate column, the line total
            # and the totals row, never the UK word the template used to
            # hardcode. Same table as the identity words above, so the
            # seller's "Sales tax permit" line and the tax columns agree.
            tax_labels=tax_labels_for(
                getattr(seller, "jurisdiction", None),
                getattr(seller, "tax_system", None),
            ),
            now=datetime.now(timezone.utc),
            # F63-4 E: a reverse-charged invoice must SAY so — the note is
            # the legal reason the flag exists.
            has_reverse_charge=any(
                getattr(line, "reverse_charge", False) for line in invoice.lines
            ),
        )

    @staticmethod
    async def generate_pdf(db: AsyncSession, invoice: Invoice) -> bytes:
        """Render the invoice as PDF bytes (template → WeasyPrint).

        Raises :class:`SellerIdentityError` (422) when the seller identity
        cannot be printed — never a hardcoded company block.
        """
        html = await InvoiceService.render_invoice_html(db, invoice)
        return render_pdf_bytes(html)

    @staticmethod
    async def get_invoice_pdf(
        db: AsyncSession,
        invoice_id: uuid.UUID,
    ) -> tuple[bytes, str]:
        """Return ``(bytes, source)`` for the invoice's PDF (F53).

        ``source`` is ``"archived"`` when the stored copy of the document that
        was actually sent exists — that copy always wins, so an edited address
        cannot change a sent invoice. Only a draft that has never been sent is
        rendered on demand (``"rendered"``). A sent invoice with no archived
        copy is refused rather than silently re-rendered into a document that
        is not the one that went out.
        """
        from src.models.document import Document

        invoice = await db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        result = await db.execute(
            select(Document)
            .where(
                Document.invoice_id == invoice_id,
                Document.content.isnot(None),
            )
            .order_by(Document.created_at)
            .limit(1)
        )
        archived = result.scalar_one_or_none()
        if archived is not None and archived.content:
            return archived.content, "archived"

        if invoice.status == "draft":
            return await InvoiceService.generate_pdf(db, invoice), "rendered"

        raise InvoiceServiceError(
            f"invoice {invoice_id} has no archived PDF: it was sent before "
            "the sent copy was kept, so the document that went out cannot be "
            "reproduced. Its archived copy cannot be created retroactively.",
            status_code=409,
            error_type="invoice_pdf_not_archived",
        )

    # ------------------------------------------------------------------
    # Contact balance helper
    # ------------------------------------------------------------------

    @staticmethod
    async def _update_contact_balance(
        db: AsyncSession, contact_id: uuid.UUID
    ) -> None:
        """Recalculate contact AR/AP balances from invoices and credit notes.

        A credited invoice is counted in ``total_invoiced`` (because its
        credit note is subtracted) while a cancelled draft is not — counting
        one and not the other double-subtracted the credit (review finding 28).
        """
        contact = await db.get(Contact, contact_id)
        if contact is None:
            return

        invoices = [
            inv
            for inv in (
                await db.execute(
                    select(Invoice).where(
                        Invoice.contact_id == contact_id,
                        Invoice.status != "draft",
                    )
                )
            ).scalars().all()
            if inv is not None
        ]
        credited_ids = {
            row
            for row in (
                await db.execute(
                    select(CreditNote.invoice_id).where(
                        CreditNote.contact_id == contact_id
                    )
                )
            ).scalars().all()
            if row is not None
        }
        cn_rows = [
            cn
            for cn in (
                await db.execute(
                    select(CreditNote).where(CreditNote.contact_id == contact_id)
                )
            ).scalars().all()
            if cn is not None
        ]

        total_invoiced = sum(
            inv.total
            for inv in invoices
            if inv.status != "cancelled" or inv.id in credited_ids
        )
        total_paid = sum(inv.total for inv in invoices if inv.status == "paid")
        cn_total = sum(cn.total for cn in cn_rows)  # negative or 0

        contact.total_invoiced = total_invoiced + cn_total
        contact.total_paid = total_paid
        contact.total_owing = total_invoiced - total_paid + cn_total

        contact.updated_at = datetime.now(timezone.utc)
        await db.commit()
