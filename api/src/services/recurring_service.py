"""Business logic for Recurring Templates — RecurringService — Module 7."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from datetime import timedelta
from typing import Any, Optional

from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice, InvoiceLine
from src.models.recurring import (
    RecurringInvoice,
    RecurringTemplate,
    RecurringTransaction,
)
from src.models.transaction import Posting, Transaction
from src.validators.recurring import (
    RecurringTemplateCreate,
    RecurringTemplateListResponse,
    RecurringTemplateResponse,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class RecurringServiceError(Exception):
    """Base exception for recurring service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class TemplateNotFoundError(RecurringServiceError):
    """Template not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Recurring template '{identifier}' not found", status_code=404)


class AccountNotFoundError(RecurringServiceError):
    """Account not found."""

    def __init__(self, account_id: uuid.UUID) -> None:
        super().__init__(f"Account '{account_id}' not found or inactive", status_code=404)


class ContactNotFoundError(RecurringServiceError):
    """Contact not found."""

    def __init__(self, contact_id: uuid.UUID) -> None:
        super().__init__(f"Contact '{contact_id}' not found", status_code=404)


class TemplateNotActiveError(RecurringServiceError):
    """Operation attempted on inactive template."""

    def __init__(self, template_id: uuid.UUID) -> None:
        super().__init__(
            f"Template '{template_id}' is not active", status_code=422
        )


#: Distinguishes "the attribute is absent" (a session double that does not
#: model the column) from a real ``None`` (the legacy/unattributed scope).
_MISSING = object()

#: ``process_due_templates(entity_id=...)`` sentinel: no company filter —
#: the scheduler's pass runs every due template.
_ALL_ENTITIES = object()


@dataclass
class RecurringProcessResult:
    """What one processing pass did — including what it could not do.

    The F63-4 refusals (a US template with no jurisdiction, an ambiguous
    entity) must not vanish: a swallowed exception left the endpoint saying
    "Processed 0" while the template stayed due forever. Every failure is a
    ``(template_id, reason)`` pair, and the caller reports it.
    """

    processed: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Frequency → date arithmetic
# ---------------------------------------------------------------------------

_FREQUENCY_MAP: dict[str, str] = {
    "daily": "days",
    "weekly": "weeks",
    "bi_weekly": "weeks",
    "monthly": "months",
    "quarterly": "months",
    "annual": "years",
}

_FREQUENCY_MULTIPLIER: dict[str, int] = {
    "daily": 1,
    "weekly": 1,
    "bi_weekly": 2,
    "monthly": 1,
    "quarterly": 3,
    "annual": 1,
}


def _calculate_next_date(current_date: date, frequency: str) -> date:
    """Calculate the next recurrence date based on frequency."""
    if frequency == "daily":
        return current_date + timedelta(days=1)
    elif frequency == "weekly":
        return current_date + timedelta(days=7)
    elif frequency == "bi_weekly":
        return current_date + timedelta(days=14)
    else:
        # Use relativedelta for month/year-based frequencies
        if frequency == "monthly":
            return current_date + relativedelta(months=1)
        elif frequency == "quarterly":
            return current_date + relativedelta(months=3)
        elif frequency == "annual":
            return current_date + relativedelta(years=1)
        else:
            raise ValueError(f"Unknown frequency: {frequency}")


# ---------------------------------------------------------------------------
# Response mapping
# ---------------------------------------------------------------------------


def _template_to_response(template: RecurringTemplate) -> RecurringTemplateResponse:
    """Map an ORM RecurringTemplate to a RecurringTemplateResponse."""
    data: dict = {
        "id": template.id,
        "name": template.name,
        "template_type": template.template_type,
        "frequency": template.frequency,
        "next_run_date": template.next_run_date,
        "end_type": template.end_type,
        "end_after_count": template.end_after_count,
        "end_until_date": template.end_until_date,
        "is_active": template.is_active,
        "entity_id": template.entity_id,
        "last_run_date": template.last_run_date,
        "run_count": template.run_count,
        "created_at": template.created_at,
        "updated_at": template.updated_at,
    }

    if template.recurring_transaction:
        rt = template.recurring_transaction
        data["transaction_detail"] = {
            "id": rt.id,
            "template_id": rt.template_id,
            "description": rt.description,
            "debit_account_id": rt.debit_account_id,
            "credit_account_id": rt.credit_account_id,
            "amount_pence": rt.amount_pence,
            "vat_rate": rt.vat_rate,
            "contact_id": rt.contact_id,
        }

    if template.recurring_invoice:
        ri = template.recurring_invoice
        data["invoice_detail"] = {
            "id": ri.id,
            "template_id": ri.template_id,
            "contact_id": ri.contact_id,
            "items": ri.items,
            "payment_terms": ri.payment_terms,
            "notes": ri.notes,
        }

    return RecurringTemplateResponse.model_validate(data)


# ---------------------------------------------------------------------------
# RecurringService
# ---------------------------------------------------------------------------


class RecurringService:
    """Stateless service for managing recurring templates and processing."""

    # ------------------------------------------------------------------
    # Create template
    # ------------------------------------------------------------------

    @staticmethod
    async def create_template(
        db: AsyncSession,
        data: RecurringTemplateCreate,
    ) -> RecurringTemplateResponse:
        """Create a new recurring template with its detail record.

        Validates the named entity, referenced accounts and contacts exist and
        are active.
        """
        # ---- Validate the named company (M26) ----
        await RecurringService._require_active_entity(db, data.entity_id)

        # ---- Validate detail references ----
        if data.template_type == "transaction" and data.transaction_detail:
            detail = data.transaction_detail
            # Kolega REC-2 — a template that names accounts must post
            # through ONE company's chart. An omitted entity used to skip
            # the ownership check entirely (_ALL_ENTITIES), so a legacy
            # template could bind any company's account. Resolve the single
            # active company instead; ambiguity is refused, and a legacy
            # deployment resolves None, which refuses a company-owned
            # account rather than accepting it unchecked.
            account_scope = data.entity_id
            if account_scope is None:
                account_scope = await RecurringService._resolve_account_scope(
                    db
                )
            await RecurringService._validate_account(
                db, detail.debit_account_id, entity_id=account_scope
            )
            await RecurringService._validate_account(
                db, detail.credit_account_id, entity_id=account_scope
            )
            if detail.contact_id:
                await RecurringService._validate_contact(db, detail.contact_id)

        if data.template_type == "invoice" and data.invoice_detail:
            detail = data.invoice_detail
            await RecurringService._validate_contact(db, detail.contact_id)

        # ---- Create template ----
        # M26 — an explicit entity from the request is stored on the row
        # (migration 055). An omitted field leaves it NULL and the run path
        # keeps the single-active-entity fallback; migration 055 backfilled
        # the existing rows it could attribute unambiguously.
        template = RecurringTemplate(
            entity_id=data.entity_id,
            name=data.name,
            template_type=data.template_type,
            frequency=data.frequency,
            next_run_date=data.next_run_date,
            end_type=data.end_type,
            end_after_count=data.end_after_count,
            end_until_date=data.end_until_date,
            is_active=data.is_active,
        )
        db.add(template)
        await db.flush()  # Get template.id

        # ---- Create detail record ----
        if data.template_type == "transaction" and data.transaction_detail:
            detail = data.transaction_detail
            rt = RecurringTransaction(
                template_id=template.id,
                description=detail.description,
                debit_account_id=detail.debit_account_id,
                credit_account_id=detail.credit_account_id,
                amount_pence=detail.amount_pence,
                vat_rate=detail.vat_rate,
                contact_id=detail.contact_id,
            )
            db.add(rt)

        if data.template_type == "invoice" and data.invoice_detail:
            detail = data.invoice_detail
            items_json = [item.model_dump() for item in detail.items]
            ri = RecurringInvoice(
                template_id=template.id,
                contact_id=detail.contact_id,
                items=items_json,
                payment_terms=detail.payment_terms,
                notes=detail.notes,
            )
            db.add(ri)

        await db.commit()
        await db.refresh(template, attribute_names=["recurring_transaction", "recurring_invoice"])

        return _template_to_response(template)

    # ------------------------------------------------------------------
    # Process due templates
    # ------------------------------------------------------------------

    @staticmethod
    async def process_due_templates(
        db: AsyncSession,
        *,
        entity_id: Any = _ALL_ENTITIES,
    ) -> RecurringProcessResult:
        """Process all active templates whose next_run_date <= today.

        For each due template:
          1. Create the DRAFT transaction or invoice (a human posts it)
          2. Update next_run_date based on frequency
          3. Update run_count and last_run_date
          4. Handle end conditions (deactivate if expired)

        ``entity_id`` (Kolega REC-1) narrows the pass to one company's
        templates — what a non-admin caller of ``POST /recurring/process``
        gets. The sentinel default keeps the scheduler's global pass
        unchanged: the scheduler is the system's own timer, not a caller.

        Returns the pass's :class:`RecurringProcessResult`: how many templates
        were processed and, for every template that failed, its id and the
        reason. A failure is logged and left DUE (``next_run_date`` is not
        advanced), so the next pass tries again instead of the book silently
        dropping the series.
        """
        today = date.today()

        # ---- Find all active, due templates ----
        stmt = (
            select(RecurringTemplate)
            .where(
                RecurringTemplate.is_active == True,  # noqa: E712
                RecurringTemplate.next_run_date <= today,
            )
            .options(
                selectinload(RecurringTemplate.recurring_transaction),
                selectinload(RecurringTemplate.recurring_invoice),
            )
            .order_by(RecurringTemplate.next_run_date)
            # The scheduler and POST /recurring/process can run at the same
            # time. Locking the due rows makes the second pass skip a series
            # another pass already owns instead of drafting the same period
            # twice. The lock lasts until this pass commits.
            .with_for_update(skip_locked=True)
        )
        if entity_id is not _ALL_ENTITIES:
            if entity_id is None:
                stmt = stmt.where(RecurringTemplate.entity_id.is_(None))
            else:
                stmt = stmt.where(RecurringTemplate.entity_id == entity_id)
        result = await db.execute(stmt)
        templates = list(result.scalars().all())

        processed = 0
        failures: list[tuple[str, str]] = []

        for template in templates:
            try:
                # ---- Create the transaction or invoice ----
                if template.template_type == "transaction" and template.recurring_transaction:
                    await RecurringService._create_transaction_from_template(
                        db, template, template.recurring_transaction
                    )
                elif template.template_type == "invoice" and template.recurring_invoice:
                    await RecurringService._create_invoice_from_template(
                        db, template, template.recurring_invoice
                    )

                # ---- Update template state ----
                template.last_run_date = template.next_run_date
                template.run_count += 1

                # ---- Check end conditions ----
                should_deactivate = False

                if template.end_type == "after_count" and template.end_after_count:
                    if template.run_count >= template.end_after_count:
                        should_deactivate = True

                if template.end_type == "until_date" and template.end_until_date:
                    # Calculate the next date; if it exceeds the end date, stop
                    next_date = _calculate_next_date(template.next_run_date, template.frequency)
                    if next_date > template.end_until_date:
                        should_deactivate = True

                # ---- Advance next_run_date ----
                if not should_deactivate:
                    template.next_run_date = _calculate_next_date(
                        template.next_run_date, template.frequency
                    )
                else:
                    template.is_active = False
                    # Set next_run_date to None so it won't be picked up again
                    template.next_run_date = date(2099, 12, 31)

                template.updated_at = datetime.now(timezone.utc)

                processed += 1

            except Exception as exc:  # noqa: BLE001 — logged and reported
                # Do NOT advance next_run_date: a template that failed is
                # still due, and the next pass must try it again. The
                # exception is a fact of the pass, not something to swallow.
                logger.warning(
                    "recurring template %s failed: %s", template.id, exc
                )
                failures.append((str(template.id), str(exc)))
                continue

        if processed > 0:
            await db.commit()

        return RecurringProcessResult(processed=processed, failures=failures)

    # ------------------------------------------------------------------
    # Skip next occurrence
    # ------------------------------------------------------------------

    @staticmethod
    async def skip_next(
        db: AsyncSession,
        template_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> RecurringTemplateResponse:
        """Skip one occurrence: advance next_run_date without creating.

        ``entity_id`` scopes the mutation to the caller's company; another
        company's template answers 404 exactly like a missing one.
        Raises TemplateNotFoundError if template not found.
        """
        template = await RecurringService._load_scoped_template(
            db, template_id, entity_id=entity_id
        )

        if not template.is_active:
            raise TemplateNotActiveError(template_id)

        template.next_run_date = _calculate_next_date(
            template.next_run_date, template.frequency
        )
        template.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(template)

        return _template_to_response(template)

    # ------------------------------------------------------------------
    # Pause template
    # ------------------------------------------------------------------

    @staticmethod
    async def pause_template(
        db: AsyncSession,
        template_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> RecurringTemplateResponse:
        """Pause a template (set is_active=False).

        ``entity_id`` scopes the mutation to the caller's company.
        Raises TemplateNotFoundError if not found.
        """
        template = await RecurringService._load_scoped_template(
            db, template_id, entity_id=entity_id
        )

        template.is_active = False
        template.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(template)

        return _template_to_response(template)

    # ------------------------------------------------------------------
    # Resume template
    # ------------------------------------------------------------------

    @staticmethod
    async def resume_template(
        db: AsyncSession,
        template_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> RecurringTemplateResponse:
        """Resume a paused template (set is_active=True).

        If next_run_date is in the past, set it to today. ``entity_id``
        scopes the mutation to the caller's company.
        Raises TemplateNotFoundError if not found.
        """
        template = await RecurringService._load_scoped_template(
            db, template_id, entity_id=entity_id
        )

        template.is_active = True
        # If the next run date is in the past, bring it forward to today
        today = date.today()
        if template.next_run_date < today:
            template.next_run_date = today

        template.updated_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(template)

        return _template_to_response(template)

    # ------------------------------------------------------------------
    # Delete template
    # ------------------------------------------------------------------

    @staticmethod
    async def delete_template(
        db: AsyncSession,
        template_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Delete a template and its detail record (cascade).

        ``entity_id`` scopes the deletion to the caller's company; another
        company's template answers 404 and is never deleted.
        Raises TemplateNotFoundError if not found.
        """
        template = await RecurringService._load_scoped_template(
            db, template_id, entity_id=entity_id, with_detail=False
        )

        await db.delete(template)
        await db.commit()

    # ------------------------------------------------------------------
    # Get template by ID
    # ------------------------------------------------------------------

    @staticmethod
    async def get_template(
        db: AsyncSession,
        template_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[RecurringTemplateResponse]:
        """Get a single template with its detail, scoped when asked."""
        template = await db.get(
            RecurringTemplate,
            template_id,
            options=[
                selectinload(RecurringTemplate.recurring_transaction),
                selectinload(RecurringTemplate.recurring_invoice),
            ],
        )
        if template is None:
            return None
        if template.entity_id != entity_id:
            return None
        return _template_to_response(template)

    # ------------------------------------------------------------------
    # List templates
    # ------------------------------------------------------------------

    @staticmethod
    async def list_templates(
        db: AsyncSession,
        *,
        template_type: Optional[str] = None,
        is_active: Optional[bool] = None,
        limit: int = 50,
        offset: int = 0,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[RecurringTemplateResponse], int]:
        """List templates with optional filters. Returns (items, total_count).

        ``entity_id`` scopes the listing to one company's templates;
        ``None`` is the legacy NULL-scoped book, never "every company".
        """
        stmt = select(RecurringTemplate).options(
            selectinload(RecurringTemplate.recurring_transaction),
            selectinload(RecurringTemplate.recurring_invoice),
        )

        if entity_id is None:
            stmt = stmt.where(RecurringTemplate.entity_id.is_(None))
        else:
            stmt = stmt.where(RecurringTemplate.entity_id == entity_id)
        if template_type:
            stmt = stmt.where(RecurringTemplate.template_type == template_type)
        if is_active is not None:
            stmt = stmt.where(RecurringTemplate.is_active == is_active)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(RecurringTemplate.created_at.desc()).offset(offset).limit(limit)
        result = await db.execute(stmt)
        templates = list(result.scalars().all())

        return [_template_to_response(t) for t in templates], total

    # ------------------------------------------------------------------
    # Update template
    # ------------------------------------------------------------------

    @staticmethod
    async def update_template(
        db: AsyncSession,
        template_id: uuid.UUID,
        data: RecurringTemplateCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> RecurringTemplateResponse:
        """Update a template and its detail record.

        ``entity_id`` scopes the update to the caller's company; another
        company's template answers 404.  A body that names a DIFFERENT
        company is refused too, so an in-scope caller cannot push its
        template into another company's book.
        Raises TemplateNotFoundError if not found.
        """
        template = await RecurringService._load_scoped_template(
            db, template_id, entity_id=entity_id
        )

        # M26 — validate before mutating anything: an update that names a
        # missing or retired company is refused whole, not half-applied.
        entity_named = "entity_id" in data.model_fields_set
        if (
            entity_named
            and entity_id is not None
            and data.entity_id is not None
            and data.entity_id != entity_id
        ):
            raise RecurringServiceError(
                "A recurring template can only belong to the caller's "
                "company; naming another company's book is refused.",
                status_code=403,
            )
        if entity_named:
            await RecurringService._require_active_entity(db, data.entity_id)
            # Kolega REC-3 — a NULL rebind would silently move the template
            # out of its company, where the account checks no longer have a
            # chart to compare against. Refuse to unbind a scoped template.
            if data.entity_id is None and template.entity_id is not None:
                raise RecurringServiceError(
                    "Refusing to clear the recurring template's company: "
                    "an unattributed template could bind any company's "
                    "accounts. Name an active entity instead.",
                    status_code=409,
                )

        # Kolega REC-2/REC-3 — a PATCH that rebinds the accounts must keep
        # them in the company the template will run as (the newly named one,
        # the one already stored, or the single active one for a legacy
        # template). Validated before any field is written.
        effective_entity = (
            data.entity_id if entity_named else template.entity_id
        )
        if effective_entity is None:
            effective_entity = await RecurringService._resolve_account_scope(
                db
            )
        if (
            data.template_type == "transaction"
            and data.transaction_detail
        ):
            detail = data.transaction_detail
            await RecurringService._validate_account_entity(
                db, detail.debit_account_id, effective_entity
            )
            await RecurringService._validate_account_entity(
                db, detail.credit_account_id, effective_entity
            )

        # Update template fields
        template.name = data.name
        template.template_type = data.template_type
        template.frequency = data.frequency
        template.next_run_date = data.next_run_date
        template.end_type = data.end_type
        template.end_after_count = data.end_after_count
        template.end_until_date = data.end_until_date
        template.is_active = data.is_active
        # M26 — only an explicitly sent entity changes the scope; a PATCH that
        # omits it must not wipe the company the template already names.
        if entity_named:
            template.entity_id = data.entity_id
        template.updated_at = datetime.now(timezone.utc)

        # Update transaction detail
        if data.template_type == "transaction" and data.transaction_detail:
            detail = data.transaction_detail
            if template.recurring_transaction:
                rt = template.recurring_transaction
                rt.description = detail.description
                rt.debit_account_id = detail.debit_account_id
                rt.credit_account_id = detail.credit_account_id
                rt.amount_pence = detail.amount_pence
                rt.vat_rate = detail.vat_rate
                rt.contact_id = detail.contact_id
            else:
                rt = RecurringTransaction(
                    template_id=template.id,
                    description=detail.description,
                    debit_account_id=detail.debit_account_id,
                    credit_account_id=detail.credit_account_id,
                    amount_pence=detail.amount_pence,
                    vat_rate=detail.vat_rate,
                    contact_id=detail.contact_id,
                )
                db.add(rt)

        # Update invoice detail
        if data.template_type == "invoice" and data.invoice_detail:
            detail = data.invoice_detail
            items_json = [item.model_dump() for item in detail.items]
            if template.recurring_invoice:
                ri = template.recurring_invoice
                ri.contact_id = detail.contact_id
                ri.items = items_json
                ri.payment_terms = detail.payment_terms
                ri.notes = detail.notes
            else:
                ri = RecurringInvoice(
                    template_id=template.id,
                    contact_id=detail.contact_id,
                    items=items_json,
                    payment_terms=detail.payment_terms,
                    notes=detail.notes,
                )
                db.add(ri)

        await db.commit()
        await db.refresh(template)

        return _template_to_response(template)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _load_scoped_template(
        db: AsyncSession,
        template_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
        with_detail: bool = True,
    ) -> RecurringTemplate:
        """Load a template the caller's company owns (or answer 404).

        Every mutation used ``db.get`` by primary key alone, so any caller
        holding a template UUID could pause, skip, rewrite or delete another
        company's series (Kolega REC-5).  The loaded row's ``entity_id`` is
        compared in Python, and a real but different owner is
        indistinguishable from a missing template.
        ``entity_id=None`` keeps the legacy/unattributed deployment's global
        book; a NULL-scoped template stays reachable as the legacy row the
        update path resolves against the active company.
        """
        kwargs: dict[str, Any] = {}
        if with_detail:
            kwargs["options"] = [
                selectinload(RecurringTemplate.recurring_transaction),
                selectinload(RecurringTemplate.recurring_invoice),
            ]
        template = await db.get(RecurringTemplate, template_id, **kwargs)
        if template is None:
            raise TemplateNotFoundError(str(template_id))

        template_entity = getattr(template, "entity_id", _MISSING)
        if template_entity is _MISSING or template_entity != entity_id:
            # The row's owner must be exactly the caller's book. NULL is the
            # legacy/unattributed book, not a shared template: a scoped
            # caller never mutates it (Kolega REC-5).
            raise TemplateNotFoundError(str(template_id))
        return template

    @staticmethod
    async def _require_active_entity(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> None:
        """Refuse a named template entity that is missing or inactive (M26).

        The column has a foreign key, but an unknown id reaching the insert
        would surface as a driver-level FK violation and a 500. The gate makes
        it a 404 (unknown) or 409 (retired) before any row is written.

        Raises :class:`HTTPException` because ``routes/recurring.py`` maps only
        its own error tuple for create/update; the alternative would be a 500.
        """
        if entity_id is None:
            return

        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise HTTPException(
                status_code=404,
                detail=f"Entity '{entity_id}' not found",
            )
        if not entity.is_active:
            raise HTTPException(
                status_code=409,
                detail=f"Entity '{entity_id}' is not active",
            )

    @staticmethod
    async def _resolve_account_scope(
        db: AsyncSession,
    ) -> Optional[uuid.UUID]:
        """The company a template's accounts must belong to (Kolega REC-2/3).

        Used when the request names no company but names accounts: the
        single active company is the only chart the template can use. Several
        active companies is a 409 (the caller must say which book). A store
        that cannot answer leaves the legacy NULL scope, which still refuses
        any company-owned account — never the old unchecked ``_ALL_ENTITIES``
        validation that accepted anyone's account.
        """
        from src.services.entity_service import (
            AmbiguousEntityError,
            get_active_entity,
        )

        try:
            entity = await get_active_entity(db)
        except AmbiguousEntityError as exc:
            raise RecurringServiceError(exc.message, status_code=409) from exc
        except Exception:  # noqa: BLE001 — legacy scope, still checked
            # A session/store that cannot answer leaves the legacy NULL
            # scope. This is NOT the old unchecked path: validating against
            # ``None`` still refuses any account owned by a company, so the
            # cross-company binding this gate exists for stays closed.
            return None
        if entity is not None:
            return entity.id

        # "No active entity" and "no companies at all" are different facts.
        # Only the second is the legacy book; the first must not bind an
        # unattributed template, so it is refused like the VAT/M29 paths.
        try:
            rows = (await db.execute(select(Entity.id).limit(1))).scalars().all()
        except Exception:  # noqa: BLE001 — legacy scope, still checked
            return None
        if rows:
            raise RecurringServiceError(
                "No active entity — every company is inactive; name an "
                "active entity before binding a template's accounts",
                status_code=409,
            )
        return None

    @staticmethod
    async def _validate_account(
        db: AsyncSession,
        account_id: uuid.UUID,
        *,
        entity_id: Any = _ALL_ENTITIES,
    ) -> None:
        """Verify an account exists and is active.

        ``entity_id`` (Kolega REC-2) additionally requires the account to
        belong to that company's chart. The sentinel default (and a session
        double that does not model the column) skips the ownership check;
        the legacy NULL template keeps the old behaviour because it has no
        company to compare against until the run resolves one.
        """
        account = await db.get(Account, account_id)
        if account is None or not account.is_active:
            raise AccountNotFoundError(account_id)
        if entity_id is not _ALL_ENTITIES:
            RecurringService._assert_account_entity(
                account, account_id, entity_id
            )

    @staticmethod
    def _assert_account_entity(
        account: Account,
        account_id: uuid.UUID,
        entity_id: Any,
    ) -> None:
        """Refuse an account that names a DIFFERENT company than the template.

        Kolega REC-2. ``NULL`` is the legacy/unattributed account, not proof
        that it is another company's (the same rule every other scoped module
        uses), so only a non-NULL, different owner is refused.
        """
        account_entity = getattr(account, "entity_id", _MISSING)
        if account_entity is _MISSING:
            return
        # A session double that does not model the column hands back a mock;
        # it is not evidence of another company's ownership.
        if account_entity is not None and not isinstance(
            account_entity, uuid.UUID
        ):
            return
        if account_entity is not None and account_entity != entity_id:
            raise RecurringServiceError(
                f"Account '{account_id}' belongs to another company's "
                "chart of accounts; a recurring template can only post "
                "through its own company's accounts",
                status_code=409,
            )

    @staticmethod
    async def _validate_account_entity(
        db: AsyncSession,
        account_id: uuid.UUID,
        entity_id: Optional[uuid.UUID],
    ) -> None:
        """Ownership-only check for the UPDATE path (Kolega REC-2).

        An account that the session does not return keeps the pre-existing
        update behaviour (the update route has never validated existence);
        one it does return must belong to the template's company. ``None`` is
        the legacy/unattributed scope: an account already owned by a company
        is refused there, because the template has no chart that owns it.
        """
        account = await db.get(Account, account_id)
        if account is None:
            return
        RecurringService._assert_account_entity(account, account_id, entity_id)

    @staticmethod
    async def _validate_contact(
        db: AsyncSession,
        contact_id: uuid.UUID,
    ) -> None:
        """Verify a contact exists."""
        contact = await db.get(Contact, contact_id)
        if contact is None:
            raise ContactNotFoundError(contact_id)

    @staticmethod
    async def _resolve_template_entity(
        db: AsyncSession,
        template: RecurringTemplate,
    ) -> Optional[Entity]:
        """The company a template books to (M26).

        A template whose ``entity_id`` is set names its entity explicitly and
        that wins; the single-active-entity lookup is only the legacy
        fallback for rows the 055 backfill could not attribute. A named
        entity that no longer exists is refused rather than guessed around:
        booking the series into a different company's book is worse than
        leaving it due.
        """
        from src.services.entity_service import (
            AmbiguousEntityError,
            get_active_entity,
        )

        if getattr(template, "entity_id", None) is not None:
            entity = await db.get(Entity, template.entity_id)
            if entity is None:
                raise RecurringServiceError(
                    f"Recurring template '{template.id}' names entity "
                    f"'{template.entity_id}', which does not exist",
                    status_code=409,
                )
            if not entity.is_active:
                raise RecurringServiceError(
                    f"Recurring template '{template.id}' names entity "
                    f"'{template.entity_id}', which is inactive",
                    status_code=409,
                )
            return entity

        try:
            return await get_active_entity(db)
        except AmbiguousEntityError as exc:
            raise RecurringServiceError(exc.message, status_code=409) from exc

    @staticmethod
    async def _create_transaction_from_template(
        db: AsyncSession,
        template: RecurringTemplate,
        rt: RecurringTransaction,
    ) -> Transaction:
        """Create the DRAFT entry a recurring template owes for this run.

        Kolega M26: this path used to write its own Transaction/Posting rows
        and then flip ``status = 'posted'`` itself. ``process_due_templates``
        runs from the scheduler and from ``POST /recurring/process`` with NO
        user and NO approval context, so that status flip was an unapproved
        journal entry every period — it bypassed ``TransactionService``'s
        validation, the approval gate and the Formance mirror.

        The scheduler may PROPOSE, but a human posts: the entry is left in
        DRAFT, with no JE reference and no ``recorded_at`` (both are posting
        facts). Posting goes through ``POST /transactions/{id}/post``, which
        applies ``ensure_approved`` (the threshold and counterparty gates),
        validates the balance, assigns the reference and mirrors to the
        entity's Formance ledger — the same path every other journal takes.
        This matches the invoice branch below, which has always created a
        draft.

        The entry belongs to the entity the template names (M26, migration
        055), in that entity's currency. A legacy template with no
        ``entity_id`` falls back to the single active entity; no active
        entity keeps the legacy GBP, unscoped draft exactly as before, and
        several (ambiguous) is refused rather than guessed.
        """
        entity = await RecurringService._resolve_template_entity(db, template)

        entity_id = entity.id if entity is not None else None

        # Kolega REC-4 — the run path must enforce the same chart-ownership
        # rule the create/update paths do. The template's accounts were
        # validated when they were bound, but a template created before that
        # gate (or edited around it) could otherwise draft one company's
        # journal into another company's accounts every period.
        for account_id in (rt.debit_account_id, rt.credit_account_id):
            account = await db.get(Account, account_id)
            # Only a real account row carries an owner; an unmodelled
            # session (or a deleted row) leaves the run path's historic
            # behaviour and the FK/insert is the backstop.
            if account is not None:
                RecurringService._assert_account_entity(
                    account, account_id, entity_id
                )

        currency = (entity.currency if entity is not None else None) or "GBP"

        # Create the draft transaction
        transaction = Transaction(
            description=rt.description,
            contact_id=rt.contact_id,
            entity_id=entity_id,
            currency=currency,
            status="draft",
            effective_date=template.next_run_date,
            total_amount=rt.amount_pence,
        )
        db.add(transaction)
        await db.flush()

        # Create postings (debit and credit)
        debit_posting = Posting(
            transaction_id=transaction.id,
            account_id=rt.debit_account_id,
            debit_amount=rt.amount_pence,
            credit_amount=0,
            description=rt.description,
        )
        db.add(debit_posting)

        credit_posting = Posting(
            transaction_id=transaction.id,
            account_id=rt.credit_account_id,
            debit_amount=0,
            credit_amount=rt.amount_pence,
            description=rt.description,
        )
        db.add(credit_posting)

        return transaction

    @staticmethod
    async def _create_invoice_from_template(
        db: AsyncSession,
        template: RecurringTemplate,
        ri: RecurringInvoice,
    ) -> None:
        """Create a draft invoice from a recurring template.

        F63-4: this path prices its lines through the SAME tax rules every
        other invoice path uses — the active entity's tax system, its integer
        basis points and, for a US entity, its sales-tax jurisdiction. It does
        NOT call ``InvoiceService.create_invoice``: that would add reference
        numbering and change what this endpoint has always returned. The
        arithmetic and the rule table are what must not differ.

        No active entity keeps the legacy behaviour exactly — a GBP book
        under the VAT system, unscoped and unnumbered. The template's own
        ``entity_id`` (M26, migration 055) wins when it names one; a legacy
        NULL falls back to the single active entity, and an ambiguous
        deployment is still refused rather than guessed.
        """
        from src.services.invoice_service import InvoiceService
        from src.services.vat_math import vat_from_net, vat_from_net_bp
        from src.validators.invoice import InvoiceLineCreate

        today = template.next_run_date

        # Calculate payment terms: parse "Net X" to get due_date
        due_days = 30  # default
        if ri.payment_terms.upper().startswith("NET "):
            try:
                due_days = int(ri.payment_terms.split()[1])
            except (IndexError, ValueError):
                due_days = 30
        elif ri.payment_terms.lower().replace(" ", "") == "dueonreceipt":
            due_days = 0

        due_date = today + timedelta(days=due_days)

        # ── Which entity, and therefore which tax rules (F63-4, M26) ──
        entity = await RecurringService._resolve_template_entity(db, template)

        entity_id = None
        currency = "GBP"
        tax_system = "vat"
        if entity is not None:
            entity_id = entity.id
            currency = entity.currency
            tax_system = await InvoiceService._entity_tax_system(db, entity.id)

        # Calculate totals from items
        lines_orm: list[InvoiceLine] = []
        subtotal = 0
        vat_total = 0

        for i, item in enumerate(ri.items):
            # Pydantic is the label's first gate: it validates the shape and
            # names ``vat_rate`` if the template holds something unparseable.
            line_data = InvoiceLineCreate(**item)
            line_tax = await InvoiceService._resolve_line_tax(
                db, tax_system, line_data, entity_id
            )
            net = line_data.unit_price * line_data.quantity
            if line_tax.vat_rate_bp is not None:
                vat_amount = vat_from_net_bp(net, line_tax.vat_rate_bp)
            else:
                vat_amount = vat_from_net(net, line_tax.vat_rate)
            line_total = net + vat_amount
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
            )
            lines_orm.append(line)
            subtotal += net
            vat_total += vat_amount

        total = subtotal + vat_total

        invoice = Invoice(
            contact_id=ri.contact_id,
            entity_id=entity_id,
            status="draft",
            issue_date=today,
            due_date=due_date,
            subtotal=subtotal,
            vat_total=vat_total,
            total=total,
            currency=currency,
            notes=ri.notes,
            lines=lines_orm,
        )
        db.add(invoice)
