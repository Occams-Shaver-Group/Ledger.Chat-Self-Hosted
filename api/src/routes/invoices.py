"""FastAPI router for Invoice Management endpoints — Module 6."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.e_invoice import EInvoiceError, EInvoiceService
from src.services.e_invoice_import import (
    MAX_BYTES as EINVOICE_IMPORT_MAX_BYTES,
    EInvoiceImportError,
    EInvoiceImportService,
)
from src.routes._entity_scope import entity_scope
from src.services.entity_service import (
    AmbiguousEntityError,
    NoActiveEntityError,
    resolve_required_entity_scope,
)
from src.services.invoice_service import (
    ContactNotFoundError,
    InvoiceLifecycleError,
    InvoiceNotFoundError,
    InvoiceService,
    InvoiceServiceError,
    SellerIdentityError,
)
from src.validators.invoice import (
    CreditNoteResponse,
    InvoiceApprovalResponse,
    InvoiceCreate,
    InvoiceListResponse,
    InvoicePreviewResponse,
    InvoiceResponse,
    InvoiceSettle,
    InvoiceSettlementResponse,
    InvoiceUpdate,
)

router = APIRouter(prefix="/api/v1/invoices", tags=["Invoices"])


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The company an invoice request acts on (Contract F19).

    An explicit ``entity_id`` wins; an omitted one resolves the single active
    company, and several active companies is a 409 — the caller must say
    which book. A request that omitted the scope must never fall through to
    another company's invoice.
    """
    try:
        return await resolve_required_entity_scope(db, entity_id)
    except (AmbiguousEntityError, NoActiveEntityError) as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc


async def _require_scoped_invoice(
    db: AsyncSession,
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID],
) -> None:
    """Refuse an operation addressed to another company's invoice as a 404.

    The invoice service's per-operation lookups are by id; this pre-read
    applies the request's resolved book first, so a cross-entity id answers
    404 exactly like a missing one (never a 403 that confirms it exists).
    Only a resolved (non-NULL) scope needs the read: the legacy book has no
    other company's rows to disclose.
    """
    if entity_id is None:
        return
    invoice = await InvoiceService.get_invoice(
        db, invoice_id, entity_id=entity_id
    )
    if invoice is None:
        raise HTTPException(
            status_code=404,
            detail=f"Invoice '{invoice_id}' not found",
        )


async def _check_overdue_scoped(
    db: AsyncSession,
    entity_id: uuid.UUID,
) -> list[InvoiceResponse]:
    """Mark only this company's past-due invoices overdue.

    ``InvoiceService.check_overdue`` sweeps the whole invoice table; with a
    resolved company the sweep must be that company's book only. The
    transition and its response shape are the service's (a status write,
    committed once), applied to the scoped rows.
    """
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from src.models.invoice import Invoice
    from src.services.invoice_service import _invoice_to_response

    today = date.today()
    result = await db.execute(
        select(Invoice)
        .options(selectinload(Invoice.lines))
        .where(
            Invoice.entity_id == entity_id,
            Invoice.due_date < today,
            Invoice.status.in_(["sent", "viewed"]),
        )
    )
    overdue = list(result.scalars().all())
    now = datetime.now(timezone.utc)
    for invoice in overdue:
        invoice.status = "overdue"
        invoice.updated_at = now
    if overdue:
        await db.commit()
    return [_invoice_to_response(invoice) for invoice in overdue]


def _invoice_error(exc: InvoiceServiceError) -> HTTPException:
    """Translate a service error into an HTTPException.

    Seller-identity refusals (F52) carry their reason as a code plus the
    missing field names, so a client can show what to fill in instead of a
    bare 422. Any other refusal with a code (F55: ``invoice_not_approved``,
    ``invoice_already_posted``) carries it too — a client that has to decide
    what to offer next needs to branch on the code, not the prose.
    """
    if isinstance(exc, SellerIdentityError):
        return HTTPException(
            status_code=exc.status_code,
            detail={
                "type": exc.error_type,
                "message": exc.message,
                "missing_fields": exc.missing_fields,
            },
        )
    if exc.error_type:
        return HTTPException(
            status_code=exc.status_code,
            detail={"type": exc.error_type, "message": exc.message},
        )
    return HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST / — Create invoice (Draft)
# ---------------------------------------------------------------------------


@router.post(
    "/",
    response_model=InvoiceResponse,
    summary="Create a new draft invoice",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Contact not found"},
        422: {"description": "Validation error"},
    },
)
async def create_invoice(
    data: InvoiceCreate,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Create a new draft invoice with line items.

    VAT and totals are calculated automatically. F57: an optional
    ``entity_id`` in the body scopes the invoice (and its posting); omitted,
    the single active entity is used and several active entities are a 409.
    """
    # The resolved scope is authoritative and is also stamped on the body,
    # so a caller reading the request back cannot think the invoice was
    # created unscoped (Kolega INV-2).
    data = data.model_copy(update={"entity_id": scope})
    try:
        return await InvoiceService.create_invoice(db, data, entity_id=scope)
    except ContactNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc


# ---------------------------------------------------------------------------
# POST /{invoice_id}/send — Send invoice
# ---------------------------------------------------------------------------


@router.post(
    "/{invoice_id}/send",
    response_model=InvoiceResponse,
    summary="Send a draft invoice to the customer",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Invoice cannot be sent"},
    },
)
async def send_invoice(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is sent. Another company's invoice "
            "answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Send an approved invoice: Draft → Sent.

    F55: the DR/CR was posted at approval; send requires that posted journal
    (422 ``invoice_not_approved``), archives the PDF that is issued, and
    enforces immutability. Refused when the seller cannot be named (422).
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.send_invoice(db, invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc


# ---------------------------------------------------------------------------
# GET /{invoice_id}/preview — What approving would post (F55)
# ---------------------------------------------------------------------------


@router.get(
    "/{invoice_id}/preview",
    response_model=InvoicePreviewResponse,
    summary="Preview the DR/CR an invoice would post",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Chart of accounts incomplete"},
    },
)
async def preview_invoice(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is previewed. Another company's "
            "invoice answers 404."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InvoicePreviewResponse:
    """The legs approving this invoice would post, from the same builder.

    ``balanced`` is computed from the legs and must be true — a preview that
    needs a plug leg is a bug, not a warning.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.preview_invoice(db, invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc


# ---------------------------------------------------------------------------
# POST /{invoice_id}/approve — Number, gate and post (F55)
# ---------------------------------------------------------------------------


@router.post(
    "/{invoice_id}/approve",
    response_model=InvoiceApprovalResponse,
    summary="Approve a draft invoice (posts its DR/CR through the approval gate)",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Invoice cannot be approved"},
    },
)
async def approve_invoice(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is approved. Another company's "
            "invoice answers 404."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InvoiceApprovalResponse:
    """Approve a draft invoice: number it, create its journal, then post.

    ``status`` is ``posted`` when the entry reached the ledger, or
    ``pending_approval`` with an ``approval_id`` when the amount needs a
    decision first. Calling approve again after that decision is granted
    posts it — exactly once, because the journal draft is reused.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.approve_invoice(db, invoice_id, current_user.id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc


# ---------------------------------------------------------------------------
# POST /{invoice_id}/reject — Discard a draft and its journal draft (F55)
# ---------------------------------------------------------------------------


@router.post(
    "/{invoice_id}/reject",
    summary="Reject a draft invoice (discards it and its journal draft)",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Draft invoice and its journal draft deleted"},
        404: {"description": "Invoice not found"},
        422: {"description": "Invoice is posted or not a draft"},
    },
)
async def reject_invoice(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose draft is rejected. Another company's invoice "
            "answers 404."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Reject a draft: discard its transaction draft, then delete the row.

    A posted journal is append-only: rejecting a posted invoice is refused
    with 422 ``invoice_already_posted`` and nothing is deleted.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        await InvoiceService.reject_invoice(db, invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# GET / — List invoices (must be before /{invoice_id})
# ---------------------------------------------------------------------------


@router.get(
    "/",
    response_model=InvoiceListResponse,
    summary="List invoices with optional filters",
    status_code=status.HTTP_200_OK,
)
async def list_invoices(
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by invoice status",
    ),
    contact_id: Optional[uuid.UUID] = Query(
        None,
        description="Filter by contact ID",
    ),
    date_from: Optional[date] = Query(
        None,
        description="Filter from issue date (inclusive)",
    ),
    date_to: Optional[date] = Query(
        None,
        description="Filter to issue date (inclusive)",
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice book is read (issue #5). The Invoices "
            "panel always sends the selected company, so a newly formed "
            "company starts with zero invoices."
        ),
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> InvoiceListResponse:
    """List invoices with optional status, contact, date and company filters."""
    scope = await _resolve_scope(db, entity_id)
    items, total = await InvoiceService.list_invoices(
        db,
        status=status_filter,
        contact_id=contact_id,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
        entity_id=scope,
    )
    return InvoiceListResponse(invoices=items, total=total)


# ---------------------------------------------------------------------------
# GET /overdue — Check for overdue invoices (must be before /{invoice_id})
# ---------------------------------------------------------------------------


@router.get(
    "/overdue",
    response_model=list[InvoiceResponse],
    summary="Check and mark overdue invoices",
    status_code=status.HTTP_200_OK,
)
async def check_overdue(
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose past-due invoices are marked. Omitted "
            "resolves the single active company; another company's invoices "
            "are never touched."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> list[InvoiceResponse]:
    """Auto-detect and mark invoices past their due date as overdue.

    Returns the list of newly overdue invoices.
    """
    scope = await _resolve_scope(db, entity_id)
    if scope is None:
        return await InvoiceService.check_overdue(db)
    return await _check_overdue_scoped(db, scope)


# ---------------------------------------------------------------------------
# GET /{invoice_id} — Get invoice by ID
# ---------------------------------------------------------------------------


@router.get(
    "/{invoice_id}",
    response_model=InvoiceResponse,
    summary="Get invoice by ID with line items",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Invoice not found"}},
)
async def get_invoice(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice book is read. An invoice belonging to "
            "another company answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Return a single invoice with its line items."""
    scope = await _resolve_scope(db, entity_id)
    invoice = await InvoiceService.get_invoice(
        db, invoice_id, entity_id=scope
    )
    if invoice is None:
        raise HTTPException(
            status_code=404,
            detail=f"Invoice '{invoice_id}' not found",
        )
    return invoice


# ---------------------------------------------------------------------------
# PATCH /{invoice_id} — Correct a draft in place (F58)
# ---------------------------------------------------------------------------


@router.patch(
    "/{invoice_id}",
    response_model=InvoiceResponse,
    summary="Edit a draft invoice (customer, dates, lines, notes)",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice or contact not found"},
        422: {"description": "Invoice is not an unposted draft, or bad dates"},
    },
)
async def update_invoice(
    invoice_id: uuid.UUID,
    data: InvoiceUpdate,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose draft is edited. Another company's invoice "
            "answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Correct a draft invoice in place instead of rejecting and re-running.

    Only a draft with no journal entry may be edited. Once a journal exists
    the invoice is awaiting or holding an approval and the entry that was
    reviewed must not change — 422 ``invoice_not_editable`` says to reject
    and recreate it. ``lines`` is replace-all and the totals are recomputed;
    the response carries ``contact_name`` so a caller that only knows the
    contact id can name the customer.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.update_invoice(db, invoice_id, data)
    except (InvoiceNotFoundError, ContactNotFoundError) as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc
    except InvoiceLifecycleError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc


# ---------------------------------------------------------------------------
# PATCH /{invoice_id}/viewed — Mark invoice as viewed
# ---------------------------------------------------------------------------


@router.patch(
    "/{invoice_id}/viewed",
    response_model=InvoiceResponse,
    summary="Mark an invoice as viewed by the customer",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Invalid status transition"},
    },
)
async def mark_as_viewed(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is marked viewed. Another company's "
            "invoice answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Mark invoice as viewed: Sent → Viewed."""
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.mark_as_viewed(db, invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{invoice_id}/mark-paid — Mark invoice as paid
# ---------------------------------------------------------------------------


@router.post(
    "/{invoice_id}/mark-paid",
    response_model=InvoiceResponse,
    summary="Mark an invoice as paid",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Invalid status transition"},
    },
)
async def mark_as_paid(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is marked paid. Another company's "
            "invoice answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Mark invoice as paid: Sent/Viewed/Overdue → Paid."""
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.mark_as_paid(db, invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post(
    "/{invoice_id}/settle",
    response_model=InvoiceSettlementResponse,
    summary="Settle a foreign invoice and post its realised exchange difference",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Invoice not found"},
        409: {"description": "The invoice is already settled"},
        422: {"description": (
            "Not issued/approved, same-currency, or a missing COA account"
        )},
    },
)
async def settle_invoice(
    invoice_id: uuid.UUID,
    data: InvoiceSettle,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is settled. Another company's "
            "invoice answers 404."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InvoiceSettlementResponse:
    """F64-3b: full settlement at the cash the bank actually received."""
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        # The service carries the same scope: the pre-read above is the
        # route's 404, this is the write path's own refusal (a direct
        # service/tool caller cannot settle another company's invoice).
        # Omitted (not passed as None) for the legacy book, whose call shape
        # stays exactly what it was.
        kwargs = {} if scope is None else {"entity_id": scope}
        return await InvoiceService.settle_invoice(
            db, invoice_id, data, **kwargs
        )
    except (InvoiceNotFoundError, InvoiceServiceError) as exc:
        raise _invoice_error(exc) from exc


@router.get(
    "/{invoice_id}/settlement",
    response_model=InvoiceSettlementResponse,
    summary="Read the stored settlement and realised difference",
    responses={404: {"description": "Invoice has no settlement"}},
)
async def get_settlement(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose settlement is read. Another company's "
            "settlement answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceSettlementResponse:
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    # Omitted (not passed as None) for the legacy book, whose call shape
    # stays exactly what it was.
    settle_kwargs = {} if scope is None else {"entity_id": scope}
    settlement = await InvoiceService.get_settlement(
        db, invoice_id, **settle_kwargs
    )
    if settlement is None:
        raise HTTPException(
            status_code=404, detail="This invoice has no settlement."
        )
    return settlement


# ---------------------------------------------------------------------------
# POST /{invoice_id}/cancel — Cancel invoice
# ---------------------------------------------------------------------------


@router.post(
    "/{invoice_id}/cancel",
    response_model=InvoiceResponse,
    summary="Cancel a draft invoice",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Cannot cancel non-draft invoice"},
    },
)
async def cancel_invoice(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose draft is cancelled. Another company's "
            "invoice answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> InvoiceResponse:
    """Cancel a draft invoice. Sent invoices require a credit note instead.

    An approved-but-unsent invoice is still draft while its journal is
    posted; the service posts the reversing journal, so a COA problem is a
    typed 422 here rather than a 500.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.cancel_invoice(db, invoice_id)
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc)


# ---------------------------------------------------------------------------
# POST /{invoice_id}/credit-note — Create credit note
# ---------------------------------------------------------------------------


@router.post(
    "/{invoice_id}/credit-note",
    response_model=CreditNoteResponse,
    summary="Create a credit note for an invoice",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Invoice not found"},
        422: {"description": "Invoice cannot be credited"},
    },
)
async def create_credit_note(
    invoice_id: uuid.UUID,
    reason: Optional[str] = Query(
        None,
        description="Reason for issuing credit note",
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is credited. Another company's "
            "invoice answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> CreditNoteResponse:
    """Create a credit note for a sent/viewed/paid/overdue invoice.

    Marks the original invoice as cancelled.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_scoped_invoice(db, invoice_id, scope)
    try:
        return await InvoiceService.create_credit_note(
            db,
            invoice_id,
            reason=reason,
        )
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceLifecycleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        # A journal the transaction service refuses is a typed 422 here
        # (``invoice_journal_refused``), never a 500 — the same mapping the
        # cancel and approve routes make.
        raise _invoice_error(exc) from exc


# ---------------------------------------------------------------------------
# GET /{invoice_id}/pdf — Download the invoice PDF
# ---------------------------------------------------------------------------


@router.get(
    "/{invoice_id}/pdf",
    summary="Download invoice as PDF",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "content": {"application/pdf": {}},
            "description": "Invoice PDF (the archived sent copy when one exists)",
        },
        404: {"description": "Invoice not found"},
        409: {"description": "Sent invoice has no archived copy"},
        422: {"description": "Seller identity incomplete"},
    },
)
async def generate_pdf(
    invoice_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice book is read. An invoice belonging to "
            "another company answers 404 — no document bytes are served."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Download the invoice PDF.

    F53: the archived copy of the document that was actually sent is served
    when it exists (``X-Invoice-PDF-Source: archived``); only a draft that has
    never been sent is rendered on demand (``rendered``).

    The request's entity scope is applied before anything is read: a PDF is
    the customer-facing document, and another company's copy must answer 404
    like a missing id, not leak its bytes.
    """
    try:
        scope = await _resolve_scope(db, entity_id)
        pdf_bytes, source = await InvoiceService.get_invoice_pdf(
            db, invoice_id, entity_id=scope
        )
    except InvoiceNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvoiceServiceError as exc:
        raise _invoice_error(exc) from exc

    # Get invoice for filename
    invoice = await InvoiceService.get_invoice(
        db, invoice_id, entity_id=scope
    )
    raw_ref = invoice.reference if invoice and invoice.reference else str(invoice_id)
    ref = "".join(
        c for c in raw_ref if c.isascii() and (c.isalnum() or c in "-_")
    )

    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="invoice-{ref}.pdf"',
            "X-Invoice-PDF-Source": source,
        },
    )


# ---------------------------------------------------------------------------
# GET /{invoice_id}/e-invoice — EN 16931 output (F64-2a)
# ---------------------------------------------------------------------------


def _einvoice_error(exc: EInvoiceError) -> HTTPException:
    """A refusal that names the rule and the business term it breaks.

    ``type`` is the house-style key (routes/reports.py uses it); ``code`` is
    the contract's name for the same value, so a client written to either
    dispatch works.
    """
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "type": exc.code,
            "code": exc.code,
            "message": exc.message,
            "violations": exc.violations,
        },
    )


@router.get(
    "/{invoice_id}/e-invoice",
    summary="Download the invoice as an EN 16931 e-invoice (UBL or CII)",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "content": {"application/xml": {}, "application/json": {}},
            "description": (
                "The e-invoice XML, or the validation report when dry_run=true"
            ),
        },
        404: {"description": "Invoice not found"},
        409: {"description": "Invoice is not issued (draft/cancelled, or no number)"},
        422: {"description": "The invoice is not a valid EN 16931 document"},
    },
)
async def generate_e_invoice(
    invoice_id: uuid.UUID,
    format: str = Query("ubl", pattern="^(ubl|cii)$", description="Syntax"),
    profile: str = Query(
        "en16931",
        pattern="^(en16931|facturx)$",
        description="EN 16931 core, or the Factur-X profile (requires BT-10)",
    ),
    pretty: bool = Query(False, description="Human-readable XML (never archived)"),
    dry_run: bool = Query(
        False, description="Return the validation report instead of the document"
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is exported. Another company's "
            "invoice answers 404 — no document bytes are produced."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Generate the e-invoice, or validate without generating it.

    ``dry_run=true`` answers JSON — ``{valid, violations[], totals}`` — so a UI
    can show every rule the invoice breaks before anything is produced.
    """
    try:
        scope = await _resolve_scope(db, entity_id)
        await _require_scoped_invoice(db, invoice_id, scope)
        if dry_run:
            document, violations = await EInvoiceService.validate_only(
                db, invoice_id, profile=profile, entity_id=scope
            )
            from src.services.einvoice_validation import (
                EInvoiceValidationService,
            )

            official = await EInvoiceValidationService.validate(
                db,
                invoice_id,
                syntax=format,
                profile=profile,
                entity_id=scope,
            )
            return JSONResponse(
                status_code=200,
                content={
                    "valid": not violations,
                    "profile": profile,
                    "syntax": format,
                    "violations": violations,
                    "official": official.to_dict(),
                    "number": document.number,
                    "totals": {
                        "line_total": document.line_total,
                        "tax_total": document.tax_total,
                        "grand_total": document.grand_total,
                    },
                },
            )
        payload, document = await EInvoiceService.generate(
            db,
            invoice_id,
            syntax=format,
            profile=profile,
            pretty=pretty,
            entity_id=scope,
        )
    except EInvoiceError as exc:
        raise _einvoice_error(exc) from exc

    return Response(
        content=payload,
        media_type="application/xml",
        headers={
            "Content-Disposition": (
                "attachment; filename="
                f'"{"".join(c for c in document.number if c.isascii() and (c.isalnum() or c in "-_"))}'
                f'-{format}.xml"'
            ),
            "X-EInvoice-Profile": profile,
            "X-EInvoice-Syntax": format,
        },
    )


# ---------------------------------------------------------------------------
# GET /{invoice_id}/factur-x — the hybrid document (F64-2c)
# ---------------------------------------------------------------------------


@router.get(
    "/{invoice_id}/factur-x",
    summary="Download the hybrid Factur-X document (CII embedded in the PDF)",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "content": {"application/pdf": {}, "application/json": {}},
            "description": (
                "The invoice PDF with factur-x.xml embedded, or the official "
                "validation and PDF/A structural audit when dry_run=true"
            ),
        },
        404: {"description": "Invoice not found"},
        409: {"description": "Invoice is not issued, or its sent PDF was not kept"},
        422: {"description": "The invoice or its source PDF cannot be used"},
    },
)
async def generate_factur_x(
    invoice_id: uuid.UUID,
    dry_run: bool = Query(
        False,
        description=(
            "Return the official CII validation and the PDF/A structural "
            "audit as JSON instead of the PDF"
        ),
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose invoice is exported. Another company's "
            "invoice answers 404 — no document bytes are produced."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """F64-2c/2d: the hybrid document, or its validation report.

    PDF/A-3 *conformance* is not claimed: the audit reports structure and
    leaves ``conformance`` unverified unless a veraPDF CLI is configured.
    """
    from src.services import factur_x as factur_x_module
    from src.services.factur_x import FacturXService

    try:
        scope = await _resolve_scope(db, entity_id)
        await _require_scoped_invoice(db, invoice_id, scope)
        payload, document = await FacturXService.build(
            db, invoice_id, store=not dry_run, entity_id=scope
        )
    except EInvoiceError as exc:
        raise _einvoice_error(exc) from exc
    except (InvoiceNotFoundError, InvoiceServiceError) as exc:
        raise _invoice_error(exc) from exc

    if dry_run:
        from src.services.einvoice_validation import EInvoiceValidationService

        official = await EInvoiceValidationService.validate(
            db, invoice_id, syntax="cii", profile="facturx", entity_id=scope
        )
        return JSONResponse(
            status_code=200,
            content={
                "number": document.number,
                "official": official.to_dict(),
                "pdf": factur_x_module.audit(payload),
            },
        )

    reference = "".join(
        c
        for c in document.number
        if c.isascii() and (c.isalnum() or c in "-_")
    )
    return Response(
        content=payload,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{reference}-factur-x.pdf"'
            ),
            "X-FacturX-Conformance": "EN 16931",
            "X-FacturX-Embedded": "factur-x.xml",
        },
    )


# ---------------------------------------------------------------------------
# POST /import-e-invoice — a supplier's UBL/CII becomes a DRAFT bill (F64-2b)
# ---------------------------------------------------------------------------


def _import_error(exc: EInvoiceImportError) -> HTTPException:
    """A refusal that names what the supplier's document got wrong."""
    detail = {
        "type": exc.code,
        "code": exc.code,
        "message": exc.message,
        "violations": exc.violations,
    }
    candidates = getattr(exc, "candidates", None)
    if candidates:
        detail["candidates"] = candidates
    return HTTPException(status_code=exc.status_code, detail=detail)


@router.post(
    "/import-e-invoice",
    summary="Import a supplier e-invoice (UBL/CII) as a DRAFT bill",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"description": "The draft bill, its supplier and its archived source"},
        409: {"description": "This supplier's invoice number is already recorded"},
        422: {"description": "The document is unsupported, unsafe, or does not add up"},
    },
)
async def import_e_invoice(
    file: UploadFile = File(..., description="The supplier's XML (UBL or CII)"),
    expense_account_code: str = Form(
        ...,
        description=(
            "The entity COA code every line posts to. The importer never infers "
            "it: a line description cannot tell us which account it belongs to."
        ),
    ),
    create_supplier: bool = Form(
        False,
        description="Create the supplier from the document when no card matches",
    ),
    exchange_rate: str | None = Form(
        None,
        description=(
            "F64-3: base minor units per document minor as a decimal (GBP "
            "base, EUR bill at £0.85/€ -> 0.85). Required when the document "
            "is not in the entity's currency; the bill posts in base"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Parse, verify and draft. Nothing is posted: approval is the existing gate."""
    # Read one byte past the cap so an oversized upload is refused without
    # buffering the whole body first.
    payload = await file.read(EINVOICE_IMPORT_MAX_BYTES + 1)
    try:
        result = await EInvoiceImportService.import_document(
            db,
            payload,
            expense_account_code=expense_account_code.strip(),
            create_supplier=create_supplier,
            exchange_rate=exchange_rate,
        )
    except EInvoiceImportError as exc:
        raise _import_error(exc) from exc

    return JSONResponse(status_code=201, content=result)
