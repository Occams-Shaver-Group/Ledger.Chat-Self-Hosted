"""Tax returns read what the ledger booked — Contract F63-4b.

This module REPORTS; it does not tax. The rate engine (F63-4) decides what a
line carries and books it; the returns here add the booked lines up. Two
reads and one write:

* :meth:`TaxReturnService.sales_tax_return` — collected tax by jurisdiction,
  for a ``sales_tax`` entity.
* :meth:`TaxReturnService.vat_summary` — output tax by rate and recoverable
  input tax, for a ``vat`` entity.
* :meth:`TaxReturnService.create_remittance` — a DRAFT entry settling the US
  return. Nothing here posts; approving is the existing transaction flow.

The one counting rule (section A), used by every path *and* mirrored in the
SQL so a draft invoice is never even fetched::

    posted  ⇔ invoices.transaction_id IS NOT NULL   (F55: posted ⇔ approved)
    never      invoices.status = 'cancelled'
    inside     invoices.issue_date BETWEEN period_start AND period_end

Tax per line is the STORED ``invoice_lines.vat_amount`` — never recomputed
from a rate. The invoice the customer holds is the fact.

A credit note subtracts in the period its ``created_at`` falls in, by
``abs(credit_note.total) / invoice.total``, applied to the invoice's line
taxes **per jurisdiction** and floored once per (credit note, jurisdiction).
A full credit nets the full tax; a partial credit nets its share.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.invoice import CreditNote, Invoice, InvoiceLine
from src.models.tax import EntityTaxRegistration, TaxJurisdiction
from src.models.transaction import Posting, Transaction
from src.services.bank_service import BankService
from src.services.coa_service import CoaService
from src.services.tax_rate_service import (
    UnknownTaxRateError,
    input_tax_code,
    parse_rate_label,
    tax_liability_code,
)
from src.services.transaction_service import TransactionService
from src.validators.tax_return import (
    RemittancePosting,
    SalesTaxRemitResponse,
    SalesTaxReturnResponse,
    SalesTaxReturnRow,
    VatSummaryResponse,
    VatSummaryRow,
)

#: The code every chart's bank account has (F63-3 hard rule). ``bank_accounts``
#: rows carry no link to ``accounts``, so the bank leg of a remittance is the
#: chart's bank account.
BANK_ACCOUNT_CODE = "1000"

#: The nil row that carries lines with no jurisdiction at all (an exempt sale).
EXEMPT_LABEL = "Exempt / no jurisdiction"


class TaxReturnServiceError(Exception):
    """A refusal the caller must see; ``status_code`` is the HTTP status."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


# ---------------------------------------------------------------------------
# The shared rules
# ---------------------------------------------------------------------------


#: The longest span one return may cover (Kolega M25). A UK VAT quarter is
#: ~92 days and a year-plus-a-day is the widest legal reporting period
#: (366 covers a leap year); anything larger is a caller mistake, and the
#: queries behind these endpoints would scan every invoice and posting in
#: the span. Policy constant: change it here, not per caller.
MAX_RETURN_PERIOD_DAYS = 366


def validate_period(
    period_start: Optional[date],
    period_end: Optional[date],
    *,
    entity: Any = None,
) -> None:
    """Both dates are required, ordered, bounded and inside the entity's life.

    Kolega M25: this used to check only presence and order, so a
    ``0001-01-01..9999-12-31`` request was accepted and every invoice and
    posting in that span was scanned. The rules, all 422:

    * both dates present and ``start <= end`` (unchanged);
    * the span is at most :data:`MAX_RETURN_PERIOD_DAYS` days, inclusive;
    * when ``entity`` carries a real ``created_at``, the period must not END
      before the entity existed. A period that straddles the creation date
      is allowed — a company formed mid-quarter files that quarter — but a
      return entirely before the company existed cannot be right.

    Registrations carry no effective dates (only ``created_at``, the
    data-entry timestamp), so the entity's own ``created_at`` is the only
    life boundary the schema can prove; a missing/unreadable value (an
    older row, a test double) skips the life check rather than guessing.
    """
    if period_start is None or period_end is None:
        raise TaxReturnServiceError(
            "period_start and period_end are required", status_code=422
        )
    if period_start > period_end:
        raise TaxReturnServiceError(
            "period_start must be on or before period_end", status_code=422
        )

    span_days = (period_end - period_start).days + 1
    if span_days > MAX_RETURN_PERIOD_DAYS:
        raise TaxReturnServiceError(
            f"period spans {span_days} days; a return may cover at most "
            f"{MAX_RETURN_PERIOD_DAYS} days",
            status_code=422,
        )

    created_at = getattr(entity, "created_at", None) if entity is not None else None
    if isinstance(created_at, datetime) and period_end < created_at.date():
        name = getattr(entity, "name", None) or str(getattr(entity, "id", ""))
        raise TaxReturnServiceError(
            f"period {period_start.isoformat()}..{period_end.isoformat()} ends "
            f"before {name} existed ({created_at.date().isoformat()})",
            status_code=422,
        )


def require_tax_system(entity: Any, tax_system: str) -> None:
    """The entity must be taxed under ``tax_system``; anything else is a 409.

    The message names the entity and the system it actually has, because a
    caller who picked the wrong report needs to know which one to call.
    """
    actual = (getattr(entity, "tax_system", None) or "").strip().lower()
    if actual == tax_system:
        return
    noun = "Sales-tax returns" if tax_system == "sales_tax" else "VAT summaries"
    name = getattr(entity, "name", None) or str(getattr(entity, "id", ""))
    raise TaxReturnServiceError(
        f"{noun} are for a {tax_system} entity; {name} is {actual or 'none'}",
        status_code=409,
    )


def invoice_counts_as_collected(
    invoice: Any,
    period_start: date,
    period_end: date,
    *,
    has_credit_note: bool = False,
) -> bool:
    """The counting rule in Python — the SINGLE statement of it.

    ``transaction_id`` is non-null exactly when the invoice is approved and
    posted (F55), so it is the same truth the ledger holds. A draft is a
    proposal and a cancelled invoice was never collected: neither counts.

    EXCEPT an invoice carrying a credit note. ``create_credit_note`` marks the
    original ``cancelled`` — but a refund is not a void: the tax WAS collected
    and the credit note is the refund of it, netted below by its ratio. Excluding
    the invoice as well would drop the sale and never apply the subtraction, so
    a PARTIAL credit would report zero (a full credit reports zero by luck).
    ``has_credit_note`` is the fact that distinguishes the two cancellations.

    The SQL filter below mirrors this; this function is also applied to every
    row the query returns, so the rule cannot drift away from the answer.
    """
    status = getattr(invoice, "status", None) or ""
    return (
        getattr(invoice, "transaction_id", None) is not None
        and (status != "cancelled" or has_credit_note)
        and period_start <= invoice.issue_date <= period_end
    )


def _has_credit_note_clause() -> Any:
    """SQL: this invoice carries at least one credit note."""
    return (
        select(CreditNote.id)
        .where(CreditNote.invoice_id == Invoice.id)
        .exists()
    )


def counted_invoice_conditions(
    entity_id: uuid.UUID,
    period_start: date,
    period_end: date,
) -> tuple[Any, ...]:
    """The SQL mirror of :func:`invoice_counts_as_collected`.

    Kept next to the Python rule and asserted condition-by-condition in the
    tests, so a draft or a cancelled invoice is never fetched at all.
    """
    return (
        Invoice.entity_id == entity_id,
        Invoice.transaction_id.is_not(None),
        or_(Invoice.status != "cancelled", _has_credit_note_clause()),
        Invoice.issue_date >= period_start,
        Invoice.issue_date <= period_end,
    )


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


async def _load_invoice_lines(
    db: AsyncSession,
    entity_id: uuid.UUID,
    period_start: date,
    period_end: date,
) -> list[tuple[Any, Any, Optional[Any]]]:
    """Counted invoices and their lines, with each line's jurisdiction row."""
    stmt = (
        select(Invoice, InvoiceLine, TaxJurisdiction)
        .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
        .outerjoin(
            TaxJurisdiction,
            TaxJurisdiction.id == InvoiceLine.tax_jurisdiction_id,
        )
        .where(*counted_invoice_conditions(entity_id, period_start, period_end))
    )
    result = await db.execute(stmt)
    return [tuple(row) for row in result.all()]


async def _load_credited_invoice_ids(
    db: AsyncSession,
    entity_id: uuid.UUID,
) -> set[uuid.UUID]:
    """Every invoice of this entity that carries a credit note — NO date filter.

    ``has_credit_note`` is a property of the INVOICE, not of the period. An
    invoice issued in October and credited in November must still count in
    October (the sale was collected then); the subtraction lands in November,
    where :func:`_load_credit_note_lines` puts it by ``created_at``. Scoping
    this set to the period made October drop the sale and November subtract
    tax October never reported: −725 twice instead of +725 / −725.
    """
    stmt = (
        select(CreditNote.invoice_id)
        .join(Invoice, Invoice.id == CreditNote.invoice_id)
        .where(Invoice.entity_id == entity_id)
    )
    result = await db.execute(stmt)
    return {row[0] for row in result.all()}


async def _load_credit_note_lines(
    db: AsyncSession,
    entity_id: uuid.UUID,
    period_start: date,
    period_end: date,
) -> list[tuple[Any, Any, Any, Optional[Any]]]:
    """Credit notes created in the period — the SUBTRACTION set only.

    The ``created_at`` window here decides WHICH PERIOD a credit lands in;
    it must not decide whether the invoice it credits counts at all (that is
    :func:`_load_credited_invoice_ids`, which has no date filter).

    The invoice must itself be posted: a credit against a proposal is not a
    refund of tax that was ever collected.
    """
    start = datetime.combine(period_start, time.min, tzinfo=timezone.utc)
    end = datetime.combine(period_end + timedelta(days=1), time.min, tzinfo=timezone.utc)
    stmt = (
        select(CreditNote, Invoice, InvoiceLine, TaxJurisdiction)
        .join(Invoice, Invoice.id == CreditNote.invoice_id)
        .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
        .outerjoin(
            TaxJurisdiction,
            TaxJurisdiction.id == InvoiceLine.tax_jurisdiction_id,
        )
        .where(
            Invoice.entity_id == entity_id,
            Invoice.transaction_id.is_not(None),
            # NOT `status != cancelled`: the service that creates a credit note
            # cancels the invoice, so that filter would drop every credit.
            CreditNote.created_at >= start,
            CreditNote.created_at < end,
        )
    )
    result = await db.execute(stmt)
    return [tuple(row) for row in result.all()]


async def _load_active_registrations(
    db: AsyncSession,
    entity_id: uuid.UUID,
) -> list[tuple[Any, Any]]:
    """The entity's ACTIVE registrations, joined to their jurisdiction."""
    stmt = (
        select(EntityTaxRegistration, TaxJurisdiction)
        .join(
            TaxJurisdiction,
            EntityTaxRegistration.tax_jurisdiction_id == TaxJurisdiction.id,
        )
        .where(
            EntityTaxRegistration.entity_id == entity_id,
            EntityTaxRegistration.is_active.is_(True),
        )
        .order_by(TaxJurisdiction.country, TaxJurisdiction.state)
    )
    result = await db.execute(stmt)
    return [tuple(row) for row in result.all()]


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


@dataclass
class _Bucket:
    """What was collected under one key (a jurisdiction, or a rate)."""

    net: int = 0
    tax: int = 0
    invoice_ids: set = field(default_factory=set)
    credit_note_ids: set = field(default_factory=set)


def _credit_note_tax_by_key(
    credit_note_lines: Sequence[tuple[Any, Any, Any, Optional[Any]]],
    key_of,
) -> tuple[dict[tuple, int], dict[uuid.UUID, Any]]:
    """Sum each credit note's line tax per key, and index the notes.

    Grouping BEFORE the ratio is what makes the floor per jurisdiction (or
    per rate) rather than per line: ``floor(sum)`` is not ``sum(floor)``.
    """
    sums: dict[tuple, int] = {}
    notes: dict[uuid.UUID, tuple[Any, Any]] = {}
    for credit_note, invoice, line, _jurisdiction in credit_note_lines:
        key = (credit_note.id, key_of(line))
        sums[key] = sums.get(key, 0) + (line.vat_amount or 0)
        notes[credit_note.id] = (credit_note, invoice)
    return sums, notes


def _apply_credit_notes(
    buckets: dict[Any, _Bucket],
    sums: dict[tuple, int],
    notes: dict[uuid.UUID, tuple[Any, Any]],
) -> None:
    """Subtract each credit note's share, floored, in its own period.

    A zero invoice total is skipped rather than divided by: there is no ratio
    to apply, and inventing one would invent tax.
    """
    for (credit_note_id, key), tax_sum in sums.items():
        credit_note, invoice = notes[credit_note_id]
        total = getattr(invoice, "total", 0) or 0
        if total <= 0:
            continue
        bucket = buckets.setdefault(key, _Bucket())
        bucket.tax -= tax_sum * abs(credit_note.total) // total
        bucket.credit_note_ids.add(credit_note_id)


def _sales_tax_rows(
    registrations: Sequence[tuple[Any, Any]],
    jurisdictions: dict[uuid.UUID, Any],
    buckets: dict[Optional[uuid.UUID], _Bucket],
) -> list[SalesTaxReturnRow]:
    """One row per ACTIVE registration (including zeros), then extras, then nil.

    A jurisdiction with activity but no active registration still gets a row:
    the tax WAS collected, and rows must reconcile with the lines. The row
    with ``tax_jurisdiction_id: None`` is the exempt bucket and appears only
    when an exempt line or credit exists.
    """
    rows: list[SalesTaxReturnRow] = []
    seen: set[uuid.UUID] = set()

    def row_for(jurisdiction: Any, bucket: Optional[_Bucket]) -> SalesTaxReturnRow:
        return SalesTaxReturnRow(
            tax_jurisdiction_id=jurisdiction.id,
            country=jurisdiction.country,
            state=jurisdiction.state,
            label=jurisdiction.label,
            rate_bp=jurisdiction.rate_bp,
            taxable_net=bucket.net if bucket else 0,
            tax_collected=bucket.tax if bucket else 0,
            invoice_count=len(bucket.invoice_ids) if bucket else 0,
            credit_note_count=len(bucket.credit_note_ids) if bucket else 0,
        )

    for _registration, jurisdiction in registrations:
        rows.append(row_for(jurisdiction, buckets.get(jurisdiction.id)))
        seen.add(jurisdiction.id)

    extras = [jid for jid in buckets if jid is not None and jid not in seen]
    extras.sort(
        key=lambda jid: (
            (getattr(jurisdictions.get(jid), "country", "") or ""),
            (getattr(jurisdictions.get(jid), "state", "") or ""),
        )
    )
    for jurisdiction_id in extras:
        jurisdiction = jurisdictions.get(jurisdiction_id)
        if jurisdiction is None:  # an FK guarantees this cannot happen
            continue
        rows.append(row_for(jurisdiction, buckets[jurisdiction_id]))

    if None in buckets:
        nil = buckets[None]
        rows.append(
            SalesTaxReturnRow(
                tax_jurisdiction_id=None,
                country=None,
                state=None,
                label=EXEMPT_LABEL,
                rate_bp=0,
                taxable_net=nil.net,
                tax_collected=nil.tax,
                invoice_count=len(nil.invoice_ids),
                credit_note_count=len(nil.credit_note_ids),
            )
        )
    return rows


def _line_rate_bp(line: Any) -> int:
    """The line's stored basis points, or its parsed label, or a 422."""
    if getattr(line, "vat_rate_bp", None) is not None:
        return int(line.vat_rate_bp)
    label = (getattr(line, "vat_rate", None) or "").strip()
    if not label:
        raise TaxReturnServiceError(
            f"Invoice line {getattr(line, 'id', '?')} has neither a stored "
            "rate nor a rate label",
            status_code=422,
        )
    try:
        return parse_rate_label(label)
    except UnknownTaxRateError as exc:
        raise TaxReturnServiceError(
            f"Invoice line {getattr(line, 'id', '?')} has an unreadable rate "
            f"label {label!r}",
            status_code=422,
        ) from exc


def _vat_buckets(
    invoice_lines: Sequence[tuple[Any, Any, Optional[Any]]],
    credit_note_lines: Sequence[tuple[Any, Any, Any, Optional[Any]]],
    credited: set[uuid.UUID],
    period_start: date,
    period_end: date,
) -> dict[int, _Bucket]:
    buckets: dict[int, _Bucket] = {}
    for invoice, line, _jurisdiction in invoice_lines:
        if not invoice_counts_as_collected(
            invoice, period_start, period_end,
            has_credit_note=invoice.id in credited,
        ):
            continue
        bucket = buckets.setdefault(_line_rate_bp(line), _Bucket())
        bucket.net += line.quantity * line.unit_price
        bucket.tax += line.vat_amount or 0
        bucket.invoice_ids.add(invoice.id)
    sums, notes = _credit_note_tax_by_key(
        credit_note_lines, key_of=lambda line: _line_rate_bp(line)
    )
    _apply_credit_notes(buckets, sums, notes)
    return buckets


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class TaxReturnService:
    """The three return operations. Stateless; every refusal carries a status."""

    # ----------------------------------------------------------------
    # B — GET /tax/sales-tax-return
    # ----------------------------------------------------------------
    @staticmethod
    async def sales_tax_return(
        db: AsyncSession,
        *,
        entity: Any,
        period_start: date,
        period_end: date,
    ) -> SalesTaxReturnResponse:
        """What this ``sales_tax`` entity collected, by jurisdiction."""
        validate_period(period_start, period_end, entity=entity)
        require_tax_system(entity, "sales_tax")

        lines = await _load_invoice_lines(db, entity.id, period_start, period_end)
        registrations = await _load_active_registrations(db, entity.id)
        credit_note_lines = await _load_credit_note_lines(
            db, entity.id, period_start, period_end
        )
        # NO date filter: the credit-note fact belongs to the invoice, so an
        # invoice credited in a later period still counts where it was issued.
        credited = await _load_credited_invoice_ids(db, entity.id)

        jurisdictions: dict[uuid.UUID, Any] = {
            jurisdiction.id: jurisdiction for _registration, jurisdiction in registrations
        }
        buckets: dict[Optional[uuid.UUID], _Bucket] = {}
        for invoice, line, jurisdiction in lines:
            if not invoice_counts_as_collected(
                invoice, period_start, period_end,
                has_credit_note=invoice.id in credited,
            ):
                continue
            key = line.tax_jurisdiction_id
            bucket = buckets.setdefault(key, _Bucket())
            bucket.net += line.quantity * line.unit_price
            # The STORED amount is the fact; never recompute from the rate.
            bucket.tax += line.vat_amount or 0
            bucket.invoice_ids.add(invoice.id)
            if jurisdiction is not None:
                jurisdictions.setdefault(jurisdiction.id, jurisdiction)

        sums, notes = _credit_note_tax_by_key(
            credit_note_lines, key_of=lambda line: line.tax_jurisdiction_id
        )
        _apply_credit_notes(buckets, sums, notes)
        # A credit against an earlier period's invoice still needs a row when
        # its jurisdiction is not (or no longer) registered.
        for _credit_note, _invoice, _line, jurisdiction in credit_note_lines:
            if jurisdiction is not None:
                jurisdictions.setdefault(jurisdiction.id, jurisdiction)

        rows = _sales_tax_rows(registrations, jurisdictions, buckets)
        return SalesTaxReturnResponse(
            entity_id=entity.id,
            period_start=period_start,
            period_end=period_end,
            rows=rows,
            total_tax_collected=sum(row.tax_collected for row in rows),
            total_taxable_net=sum(row.taxable_net for row in rows),
        )

    # ----------------------------------------------------------------
    # D — GET /tax/vat-summary
    # ----------------------------------------------------------------
    @staticmethod
    async def vat_summary(
        db: AsyncSession,
        *,
        entity: Any,
        period_start: date,
        period_end: date,
    ) -> VatSummaryResponse:
        """Output tax by rate and recoverable input tax, for a ``vat`` entity."""
        validate_period(period_start, period_end, entity=entity)
        require_tax_system(entity, "vat")

        lines = await _load_invoice_lines(db, entity.id, period_start, period_end)
        credit_note_lines = await _load_credit_note_lines(
            db, entity.id, period_start, period_end
        )
        credited = await _load_credited_invoice_ids(db, entity.id)
        buckets = _vat_buckets(
            lines, credit_note_lines, credited, period_start, period_end
        )

        output_rows = [
            VatSummaryRow(
                rate_bp=bp,
                net=buckets[bp].net,
                tax=buckets[bp].tax,
                invoice_count=len(buckets[bp].invoice_ids),
            )
            for bp in sorted(buckets)
        ]
        total_output_tax = sum(row.tax for row in output_rows)
        total_input_tax = await TaxReturnService._input_tax(
            db, entity.id, period_start, period_end
        )
        return VatSummaryResponse(
            entity_id=entity.id,
            period_start=period_start,
            period_end=period_end,
            output_rows=output_rows,
            total_output_tax=total_output_tax,
            total_input_tax=total_input_tax,
            net_payable=total_output_tax - total_input_tax,
        )

    @staticmethod
    async def _input_tax(
        db: AsyncSession,
        entity_id: uuid.UUID,
        period_start: date,
        period_end: date,
    ) -> int:
        """Debit − credit on the entity's 2220 in the period's in-scope entries.

        Every purchase path in this codebase puts recoverable VAT there
        (F63-4 D); a chart without 2220 answers zero because the join finds
        no row — never an error.

        ``reversed`` is IN scope, the same rule as ``vat_service`` (review
        finding 3) and ``ledger_parity.IN_SCOPE_STATUSES``: a reversal leaves
        BOTH the original and its compensating entry in the ledger, so the
        pair nets to zero. Filtering to ``posted`` alone drops the original
        and keeps the compensation, turning a reversed purchase into −X.
        """
        code = input_tax_code("vat") or "2220"
        stmt = (
            select(
                func.coalesce(
                    func.sum(Posting.debit_amount - Posting.credit_amount), 0
                )
            )
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                Transaction.effective_date >= period_start,
                Transaction.effective_date <= period_end,
                Account.entity_id == entity_id,
                Account.code == code,
            )
        )
        result = await db.execute(stmt)
        return int(result.scalar_one() or 0)

    # ----------------------------------------------------------------
    # C — POST /tax/sales-tax-return/remit
    # ----------------------------------------------------------------
    @staticmethod
    async def create_remittance(
        db: AsyncSession,
        *,
        entity: Any,
        period_start: date,
        period_end: date,
        bank_account_id: Optional[uuid.UUID] = None,
    ) -> SalesTaxRemitResponse:
        """Draft DR <liability> / CR <bank> for the return's collected tax.

        The return is recomputed here — a client-supplied total is never
        trusted. Nothing is posted: the draft is the proposal.
        """
        validate_period(period_start, period_end, entity=entity)
        require_tax_system(entity, "sales_tax")

        sales_return = await TaxReturnService.sales_tax_return(
            db,
            entity=entity,
            period_start=period_start,
            period_end=period_end,
        )
        total = sales_return.total_tax_collected
        if total <= 0:
            raise TaxReturnServiceError(
                f"Nothing to remit for {period_start.isoformat()}.."
                f"{period_end.isoformat()}: tax collected is {total}",
                status_code=422,
            )

        # Resolves (and authorises) WHICH bank account pays; the chart leg is
        # 1000 because a bank_accounts row carries no link to an accounts row.
        _bank_account = await TaxReturnService._resolve_bank_account(
            db, entity, bank_account_id
        )

        liability_code = tax_liability_code("sales_tax")
        liability = await CoaService.get_account_by_code(
            db, liability_code, entity_id=entity.id
        )
        if liability is None:
            raise TaxReturnServiceError(
                f"COA is missing {liability_code} (sales-tax liability) for "
                f"{getattr(entity, 'name', entity.id)}",
                status_code=422,
            )
        bank_gl = await CoaService.get_account_by_code(
            db, BANK_ACCOUNT_CODE, entity_id=entity.id
        )
        if bank_gl is None:
            raise TaxReturnServiceError(
                f"COA is missing {BANK_ACCOUNT_CODE} (Bank) for "
                f"{getattr(entity, 'name', entity.id)}",
                status_code=422,
            )

        effective = period_end
        description = (
            f"Sales tax remittance {period_start.isoformat()}.."
            f"{period_end.isoformat()}"
        )
        reference = await TransactionService._generate_je_reference(db, effective)
        transaction = Transaction(
            entity_id=entity.id,
            reference=reference,
            description=description,
            currency=getattr(entity, "currency", None) or "USD",
            status="draft",
            effective_date=effective,
            total_amount=total,
        )
        db.add(transaction)
        await db.flush()  # the id the postings need

        postings = [
            Posting(
                transaction_id=transaction.id,
                account_id=liability.id,
                debit_amount=total,
                credit_amount=0,
                description=description,
            ),
            Posting(
                transaction_id=transaction.id,
                account_id=bank_gl.id,
                debit_amount=0,
                credit_amount=total,
                description=description,
            ),
        ]
        for posting in postings:
            db.add(posting)
        await db.commit()

        return SalesTaxRemitResponse(
            transaction_id=transaction.id,
            total_pence=total,
            effective_date=effective,
            postings=[
                RemittancePosting(
                    account_id=liability.id,
                    account_code=liability.code,
                    debit_amount=total,
                    credit_amount=0,
                ),
                RemittancePosting(
                    account_id=bank_gl.id,
                    account_code=bank_gl.code,
                    debit_amount=0,
                    credit_amount=total,
                ),
            ],
        )

    @staticmethod
    async def _resolve_bank_account(
        db: AsyncSession,
        entity: Any,
        bank_account_id: Optional[uuid.UUID],
    ) -> Any:
        """The named bank account, or the single one; never a guess.

        ``bank_accounts`` is the entity's statement container — the same
        single-answer rule the tax jurisdiction uses: with none named and two
        accounts there is no honest choice, so the caller must name one.
        """
        if bank_account_id is not None:
            # ``BankService.get_account`` answers a ``BankAccountResponse``,
            # which carries no ``entity_id`` — reading one off it raised
            # AttributeError (a 500) for every named account. Ownership is
            # proven by LISTING this entity's own accounts (inactive
            # included, so an inactive one gets the right refusal) and
            # matching the id; a foreign or unknown id simply is not there.
            owned = await BankService.list_accounts(
                db, include_inactive=True, entity_id=entity.id
            )
            account = next((a for a in owned if a.id == bank_account_id), None)
            if account is None:
                raise TaxReturnServiceError(
                    f"Bank account '{bank_account_id}' is not one of "
                    f"{getattr(entity, 'name', entity.id)}'s bank accounts",
                    status_code=422,
                )
            if not getattr(account, "is_active", True):
                raise TaxReturnServiceError(
                    f"Bank account '{bank_account_id}' is not active",
                    status_code=422,
                )
            return account

        accounts = await BankService.list_accounts(db, entity_id=entity.id)
        if not accounts:
            raise TaxReturnServiceError(
                f"{getattr(entity, 'name', entity.id)} has no bank account; "
                f"create one or pass bank_account_id",
                status_code=422,
            )
        if len(accounts) > 1:
            raise TaxReturnServiceError(
                f"{getattr(entity, 'name', entity.id)} has {len(accounts)} "
                f"bank accounts; pass bank_account_id",
                status_code=422,
            )
        return accounts[0]
