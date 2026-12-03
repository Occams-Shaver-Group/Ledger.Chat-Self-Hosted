"""REST routes for the F6 orchestrator — thin wrappers, no business logic.

Exposes classify → construct → preview, plus approve / reject / pending.
The LLM is only invoked by the message endpoint; approve, reject and
pending never touch it.  Orchestrator structured errors map to 422 with
{type, message}; service exceptions map to 404 / 422.

Contract F19: every endpoint accepts an optional ``entity_id`` (the
message body for /message, a query param for approve/reject/pending, a
form field for the F38 multipart /document upload).
The scope resolves explicit > single-active > NULL legacy; more than one
active entity without an explicit id is a 409 {type: ambiguous_entity} —
never a silent global fallback.

Contract F38: POST /document takes a multipart PDF/JPG/PNG upload,
extracts its text (415 unsupported type, 413 over 10MB, 422 unreadable)
and previews a draft through the same pipeline as /message.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from contextlib import nullcontext
from dataclasses import asdict
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.document_extract import (
    DocumentExtractError,
    extract_document_text,
)
from src.services.document_service import DocumentService
from src.services.advice_service import answer_question
from src.services.chat_gate_service import (
    REQUEST_ADVICE,
    REQUEST_NON_ACCOUNTING,
    ChatGateError,
    screen_injection,
    screen_message,
)
from src.services.entity_service import (
    AmbiguousEntityError,
    EntityNotFoundError,
    require_active_entity,
    resolve_entity_scope,
)
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services import chat_audit_service
from src.services.llm_credential import use_llm_credential
from src.services.orchestrator import (
    EntityScopeError,
    LLMError,
    OrchestrateResult,
    ApprovalRequiredError,
    CounterpartyRequiredError,
    DuplicateDocumentError,
    approve_entry,
    orchestrate_document,
    orchestrate_message,
    reject_entry,
)
from src.services.transaction_service import (
    TransactionNotDraftError,
    TransactionNotFoundError,
    TransactionOwnedByInvoiceError,
    TransactionService,
    UnbalancedTransactionError,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/orchestrator", tags=["Orchestrator"], route_class=PermissionRoute)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class MessageRequest(BaseModel):
    """Body for POST /message — classify + construct a draft preview."""

    message: str
    history: Optional[list[dict[str, Any]]] = None
    session_id: Optional[str] = None
    entity_id: Optional[uuid.UUID] = None


class TransactionRef(BaseModel):
    """Body for POST /approve and /reject — the draft to act on."""

    transaction_id: uuid.UUID


# ---------------------------------------------------------------------------
# Entity scope resolution (Contract F19 + F20)
# ---------------------------------------------------------------------------


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """Explicit > single-active > NULL legacy; ambiguous → the exception.

    Contract F20: an explicit ``entity_id`` must exist AND be active —
    else :class:`EntityNotFoundError` (the routes answer 404
    {type: entity_not_found}) instead of silently degrading to 'main'.
    """
    if entity_id is not None:
        await require_active_entity(db, entity_id)
    return await resolve_entity_scope(db, entity_id)


def _ambiguous_response(exc: AmbiguousEntityError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"type": exc.error_type or "ambiguous_entity", "message": exc.message},
    )


def _entity_not_found_response(exc: EntityNotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={
            "type": exc.error_type or "entity_not_found",
            "message": exc.message,
        },
    )


def _error_response(result: OrchestrateResult) -> JSONResponse:
    """Map a non-preview/non-answer orchestrator result (F48).

    ``clarification`` is a 200 the UI renders; ``duplicate_document`` is a
    409 naming the existing entry (F48); every other failure stays a
    structured 422.
    """
    error: dict[str, str] = result.error or {
        "type": "invalid_response",
        "message": "Orchestrator returned no result",
    }
    if error.get("type") == "clarification":
        return JSONResponse(
            status_code=200,
            content={"status": "clarification", "error": error},
        )
    if error.get("type") == "duplicate_document":
        return JSONResponse(
            status_code=409,
            content={
                "type": "duplicate_document",
                "message": error.get("message", ""),
                "transaction_id": (
                    str(result.duplicate_transaction_id)
                    if result.duplicate_transaction_id is not None
                    else None
                ),
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "type": error.get("type", "error"),
            "message": error.get("message", ""),
        },
    )


def _preview_content(result: OrchestrateResult) -> dict[str, Any]:
    """The preview payload shared by /message and /document (F38)."""
    return {
        # F57: an invoice-backed preview has no transaction (nothing is
        # drafted on the ledger) — the UI must see null, never "None".
        "transaction_id": (
            str(result.transaction_id)
            if result.transaction_id is not None
            else None
        ),
        # F57 — the invoice draft this preview came from; the UI hands the
        # shared preview area to that invoice so Approve/Reject call the
        # invoice endpoints.
        "invoice_id": (
            str(result.invoice_id) if result.invoice_id is not None else None
        ),
        "skill_id": result.skill_id,
        "legs": [
            {
                "code": leg.code,
                "name": leg.name,
                "account_class": leg.account_class,
                "debit_pence": leg.debit_pence,
                "credit_pence": leg.credit_pence,
                "description": leg.description,
            }
            for leg in (result.legs or [])
        ],
        "total_pence": result.total_pence,
        "formance_preview": result.formance_preview,
        "contact": result.contact,
        # F46 — the entry needs a counterparty; the UI asks before approving.
        "counterparty_required": result.counterparty_required,
        "suggested_counterparty": result.suggested_counterparty,
        # F50 — the existing cards the captured name looks like; present only
        # when one of them stopped a near-duplicate being created.
        "similar_contacts": result.similar_contacts,
    }


# ---------------------------------------------------------------------------
# POST /message — preview (nothing posts)
# ---------------------------------------------------------------------------


@router.post(
    "/message",
    summary="Classify a message and construct a draft preview",
    status_code=200,
    responses={
        409: {
            "description": (
                "Ambiguous entity scope: {type: ambiguous_entity}; or the bill "
                "already entered: {type: duplicate_document, message, "
                "transaction_id} (F48)"
            )
        },
        422: {"description": "Structured orchestrator error: {type, message}"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="orchestrator", access="write")
async def message(
    data: MessageRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Run classify → construct → draft. Nothing is posted.

    Returns 200 with status "preview" (draft awaiting approval),
    "clarification" (the LLM needs more detail), or "answer" (a query
    response).  Hard errors map to 422 with {type, message}.  An
    ambiguous entity scope maps to 409 {type: ambiguous_entity}; a bill
    whose supplier invoice number is already on a draft/posted entry maps
    to 409 {type: duplicate_document} and creates nothing (F48).

    F71: both turns are appended to ``orchestrator_turns`` so the chat behind
    a draft can be rebuilt and verified later.
    """
    session_id = (data.session_id or uuid.uuid4().hex)[:128]
    try:
        scope_id = await _resolve_scope(db, data.entity_id)
    except AmbiguousEntityError as exc:
        return await _audited_response(
            db,
            session_id=session_id,
            user_id=current_user.id,
            entity_id=None,
            message=data.message,
            response=_ambiguous_response(exc),
        )
    except EntityNotFoundError as exc:
        return await _audited_response(
            db,
            session_id=session_id,
            user_id=current_user.id,
            entity_id=None,
            message=data.message,
            response=_entity_not_found_response(exc),
        )

    # The LLM calls inside this block use the effective stored credential
    # (user > entity > config).  A direct in-process call -- a unit test
    # invoking the handler without FastAPI -- receives the ``Depends``
    # sentinel instead of a session; there is no store to read then, so the
    # config fallback applies.
    credential_scope = (
        use_llm_credential(db, user_id=current_user.id, entity_id=scope_id)
        if isinstance(db, AsyncSession)
        else nullcontext()
    )
    async with credential_scope:
        response = await _message_response(data, db, scope_id)
    return await _audited_response(
        db,
        session_id=session_id,
        user_id=current_user.id,
        entity_id=scope_id,
        message=data.message,
        response=response,
    )


async def _message_response(
    data: MessageRequest,
    db: AsyncSession,
    scope_id: Optional[uuid.UUID],
) -> JSONResponse:
    """The screening/orchestrator body of POST /message."""
    # F66 — screen the input before the LLM sees it, then route by type.
    # tx (including ledger/report lookups) keeps the existing pipeline;
    # advice answers from the entity's own COA; non-accounting refuses.
    try:
        screening = await screen_message(data.message)
    except ChatGateError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"type": exc.error_type, "message": exc.message},
        )

    if screening.request_type == REQUEST_NON_ACCOUNTING:
        return JSONResponse(
            status_code=200,
            content={
                "status": "advice",
                "kind": "refusal",
                "markdown": "Sorry that's outside my current remit.",
            },
        )

    if screening.request_type == REQUEST_ADVICE:
        try:
            markdown = await answer_question(
                db, scope_id, data.message, data.history
            )
        except LLMError as exc:
            logger.warning("advice LLM failed: %s", exc)
            return JSONResponse(
                status_code=503,
                content={
                    "type": "advice_unavailable",
                    "message": "The accounting assistant is unavailable; please retry.",
                },
            )
        return JSONResponse(
            status_code=200,
            content={"status": "advice", "kind": "answer", "markdown": markdown},
        )

    result = await orchestrate_message(
        db, data.message, history=data.history, entity_id=scope_id
    )

    if result.status == "preview":
        return JSONResponse(
            status_code=200,
            content={
                "status": "preview",
                "preview": _preview_content(result),
            },
        )

    if result.status == "answer":
        return JSONResponse(
            status_code=200,
            content={
                "status": "answer",
                "query_type": result.query_type,
                "data": result.data,
                "contact": result.contact,
            },
        )

    return _error_response(result)


async def _audited_response(
    db: AsyncSession,
    *,
    session_id: str,
    user_id: Optional[uuid.UUID],
    entity_id: Optional[uuid.UUID],
    message: str,
    response: JSONResponse,
) -> JSONResponse:
    """Append the user and assistant turns, then return the response.

    A failed audit write is logged, never allowed to turn a successful
    capture into an error. ``db`` is accepted for symmetry with the route's
    dependencies; the service writes through its own session.
    """
    try:
        body = json.loads(response.body)
    except Exception:  # noqa: BLE001 — audit must not break the response
        body = {"raw": response.body.decode("utf-8", "replace")[:4000]}
    transaction_id: Optional[uuid.UUID] = None
    preview = body.get("preview")
    if isinstance(preview, dict) and preview.get("transaction_id"):
        try:
            transaction_id = uuid.UUID(str(preview["transaction_id"]))
        except (ValueError, TypeError):
            transaction_id = None
    try:
        await chat_audit_service.record_exchange(
            session_id=session_id,
            user_id=user_id,
            entity_id=entity_id,
            message=message,
            response=body,
            status_code=response.status_code,
            transaction_id=transaction_id,
        )
    except Exception:  # noqa: BLE001 — audit must not break the response
        logger.warning("chat audit write failed for session %s", session_id, exc_info=True)
    response.headers["X-Chat-Session"] = session_id
    return response


# ---------------------------------------------------------------------------
# POST /document — upload a PDF/JPG/PNG, extract its text, preview a draft
# (Contract F38).  The document's TEXT (never an image) rides the SAME
# classify → construct pipeline as /message, so preview/approve is unchanged.
# ---------------------------------------------------------------------------

#: Accepted extensions / content types (Contract F38) — anything else is 415.
ALLOWED_DOCUMENT_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png")
ALLOWED_DOCUMENT_CONTENT_TYPES = (
    "application/pdf",
    "image/jpeg",
    "image/jpg",
    "image/png",
)
#: Generic upload types are not a signal either way — the extension decides.
GENERIC_DOCUMENT_CONTENT_TYPES = ("", "application/octet-stream")

#: Hard upload limit (Contract F38) — larger uploads are 413.
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024


def _document_type_supported(filename: str, content_type: str) -> bool:
    """True when the type is on the whitelist (Contract F38).

    Verifier fix-list: the EXTRACTOR dispatches on the extension, so a
    named file's extension must itself be whitelisted — the content type
    is consulted only for extension-less uploads.  (A ``.exe`` that
    claims ``image/png`` is refused here, not 422'd downstream.)
    """
    extension = os.path.splitext(filename or "")[1].lower()
    ctype = (content_type or "").split(";")[0].strip().lower()
    if extension:
        return extension in ALLOWED_DOCUMENT_EXTENSIONS
    if ctype in GENERIC_DOCUMENT_CONTENT_TYPES:
        return False
    return ctype in ALLOWED_DOCUMENT_CONTENT_TYPES


def _storage_content_type(filename: str, content_type: str) -> str:
    """The MIME type DocumentService records for an accepted upload (F47).

    The upload guards accept ``image/jpg`` and extension-led generic types;
    DocumentService's whitelist knows ``image/jpeg``, so normalise here
    rather than widening the documents contract.
    """
    ctype = (content_type or "").split(";")[0].strip().lower()
    extension = os.path.splitext(filename or "")[1].lower()
    if ctype in GENERIC_DOCUMENT_CONTENT_TYPES:
        if extension in (".jpg", ".jpeg"):
            return "image/jpeg"
        if extension == ".png":
            return "image/png"
        return "application/pdf"
    if ctype == "image/jpg":
        return "image/jpeg"
    return ctype


def _parse_history_form(history: str) -> tuple[list[dict[str, Any]] | None, JSONResponse | None]:
    """Parse the optional ``history`` form field (a JSON array of turns)."""
    try:
        parsed = json.loads(history)
    except ValueError:
        parsed = None
    if not isinstance(parsed, list):
        return None, JSONResponse(
            status_code=422,
            content={
                "type": "invalid_history",
                "message": (
                    "history must be a JSON array of {role, content} objects"
                ),
            },
        )
    return parsed, None


async def _audit_document_response(
    response: JSONResponse,
    *,
    session_id: str,
    user_id: Optional[uuid.UUID],
    entity_id: Optional[uuid.UUID],
    filename: str,
) -> JSONResponse:
    """Audit an uploaded document's parsed result (F71)."""
    try:
        body = json.loads(response.body)
    except Exception:  # noqa: BLE001
        body = {"raw": response.body.decode("utf-8", "replace")[:4000]}
    transaction_id: Optional[uuid.UUID] = None
    preview = body.get("preview")
    if isinstance(preview, dict) and preview.get("transaction_id"):
        try:
            transaction_id = uuid.UUID(str(preview["transaction_id"]))
        except (ValueError, TypeError):
            transaction_id = None
    try:
        await chat_audit_service.record_exchange(
            session_id=session_id,
            user_id=user_id,
            entity_id=entity_id,
            message=f"[document] {filename}",
            response=body,
            status_code=response.status_code,
            transaction_id=transaction_id,
        )
    except Exception:  # noqa: BLE001 — audit must not break the upload
        logger.warning("chat audit write failed for document %s", filename, exc_info=True)
    response.headers["X-Chat-Session"] = session_id
    return response


@router.post(
    "/document",
    summary="Extract the text from an uploaded document and preview a draft",
    status_code=200,
    responses={
        413: {"description": "Document over 10MB: {type: document_too_large}"},
        415: {"description": "Unsupported type: {type: unsupported_document_type}"},
        409: {
            "description": (
                "The bill already entered: {type: duplicate_document, message, "
                "transaction_id} (F48)"
            )
        },
        422: {"description": "Structured extraction/orchestrator error: {type, message}"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="orchestrator", access="write")
async def document(
    file: UploadFile = File(
        ..., description="Invoice/bill/payroll document (PDF, JPG, JPEG or PNG)"
    ),
    entity_id: uuid.UUID | None = Form(
        None, description="Entity scope (required when several are active)"
    ),
    history: str | None = Form(
        None, description="Conversation history as a JSON string"
    ),
    session_id: str | None = Form(
        None, description="Client chat session id for the audit trail (F71)"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Multipart upload → extract text → store the copy → preview.

    Guards: unsupported type → 415, over :data:`MAX_DOCUMENT_BYTES` → 413,
    unreadable/OCR-missing → 422 {type, message}.  On success the response
    mirrors /message plus ``source_text``, ``filename`` and ``document_id``
    so the UI can show what was read and find the stored copy.  The upload
    is stored through :class:`DocumentService` (content-addressed, F47) and
    linked to the draft when the preview creates one; a storage failure
    only logs a warning — the entry matters more than the copy.  Nothing
    posts here.
    """
    filename = file.filename or ""
    audit_session = (session_id or uuid.uuid4().hex)[:128]
    if not _document_type_supported(filename, file.content_type or ""):
        return JSONResponse(
            status_code=415,
            content={
                "type": "unsupported_document_type",
                "message": (
                    f"{filename or 'uploaded file'} is not a supported "
                    "document — upload a PDF, JPG, JPEG or PNG"
                ),
            },
        )

    data = await file.read()
    if len(data) > MAX_DOCUMENT_BYTES:
        return JSONResponse(
            status_code=413,
            content={
                "type": "document_too_large",
                "message": (
                    f"document is {len(data)} bytes — the limit is "
                    f"{MAX_DOCUMENT_BYTES} bytes (10MB)"
                ),
            },
        )

    parsed_history: list[dict[str, Any]] | None = None
    if history:
        parsed_history, history_error = _parse_history_form(history)
        if history_error is not None:
            return history_error

    try:
        scope_id = await _resolve_scope(db, entity_id)
    except AmbiguousEntityError as exc:
        return _ambiguous_response(exc)
    except EntityNotFoundError as exc:
        return _entity_not_found_response(exc)

    try:
        text = extract_document_text(filename, data)
    except DocumentExtractError as exc:
        return JSONResponse(
            status_code=422,
            content={"type": exc.type, "message": exc.message},
        )

    # F66 — the extracted text reaches the same LLM, so it gets the same
    # injection screen. A document is always a tx request; no type call.
    try:
        await screen_injection(text)
    except ChatGateError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"type": exc.error_type, "message": exc.message},
        )

    # F47 — keep the bill that justifies the entry.  Bytes are already in
    # memory; the store is content-addressed, so repeat uploads reuse it
    # inside the same company.  ``scope_id`` is the entity this request
    # resolved above; the document is stamped with it so the stored bill
    # belongs to the company whose entry it justifies (and a second company's
    # identical bytes get their own row).  A failure here never blocks the
    # preview.
    stored_document = None
    try:
        stored_document = await DocumentService.store_document(
            db,
            data,
            filename,
            _storage_content_type(filename, file.content_type or ""),
            entity_id=scope_id,
        )
    except Exception as exc:  # noqa: BLE001 — storage must not block the entry
        logger.warning(
            "orchestrator/document: could not store %s (%s); "
            "the preview continues without a stored copy",
            filename or "upload",
            exc,
        )
        # A failed statement can leave the session unusable; the preview
        # still runs on it, so clear that state first.
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 — never let cleanup block the entry
            pass

    credential_scope = (
        use_llm_credential(db, user_id=current_user.id, entity_id=scope_id)
        if isinstance(db, AsyncSession)
        else nullcontext()
    )
    async with credential_scope:
        result = await orchestrate_document(
            db,
            text,
            filename=filename,
            entity_id=scope_id,
            history=parsed_history,
        )

    document_id = (
        str(stored_document.id)
        if stored_document is not None and stored_document.id is not None
        else None
    )

    if result.status == "preview" and stored_document is not None:
        try:
            await DocumentService.link_document(
                db, stored_document, result.transaction_id
            )
        except Exception as exc:  # noqa: BLE001 — the draft is already made
            logger.warning(
                "orchestrator/document: could not link document %s to "
                "transaction %s (%s)",
                document_id,
                result.transaction_id,
                exc,
            )

    if result.status == "preview":
        return await _audit_document_response(
            JSONResponse(
                status_code=200,
                content={
                    "status": "preview",
                    "preview": _preview_content(result),
                    "source_text": result.source_text,
                    "filename": filename,
                    # F47 — the stored copy (NULL when storage failed).
                    "document_id": document_id,
                },
            ),
            session_id=audit_session,
            user_id=current_user.id,
            entity_id=scope_id,
            filename=filename,
        )

    if result.status == "answer":
        return await _audit_document_response(
            JSONResponse(
                status_code=200,
                content={
                    "status": "answer",
                    "query_type": result.query_type,
                    "data": result.data,
                    "contact": result.contact,
                    "source_text": result.source_text,
                    "filename": filename,
                    "document_id": document_id,
                },
            ),
            session_id=audit_session,
            user_id=current_user.id,
            entity_id=scope_id,
            filename=filename,
        )

    return _error_response(result)


# ---------------------------------------------------------------------------
# POST /approve — post the draft (mirrors + parity)
# ---------------------------------------------------------------------------


@router.post(
    "/approve",
    summary="Post an approved draft transaction",
    status_code=200,
    responses={
        404: {"description": "Transaction not found"},
        409: {"description": "Ambiguous entity scope: {type: ambiguous_entity}"},
        422: {"description": "Transaction not in draft, or unbalanced"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="orchestrator", access="write")
async def approve(
    data: TransactionRef,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity scope (required when several are active)"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Post the draft: assigns JE ref, mirrors to Formance, verifies parity."""
    try:
        scope_id = await _resolve_scope(db, entity_id)
    except AmbiguousEntityError as exc:
        return _ambiguous_response(exc)
    except EntityNotFoundError as exc:
        return _entity_not_found_response(exc)
    try:
        result = await approve_entry(
            db, data.transaction_id, entity_id=scope_id, user_id=current_user.id
        )
    except ApprovalRequiredError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "approval_required",
                "approval_id": str(exc.approval_id),
                "message": str(exc),
            },
        )
    except CounterpartyRequiredError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "counterparty_required",
                "transaction_id": str(exc.transaction_id),
                "suggestion": exc.suggestion,
                "message": str(exc),
            },
        )
    except DuplicateDocumentError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "duplicate_document",
                "transaction_id": str(exc.existing_id),
                "message": str(exc),
            },
        )
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message)
    except TransactionNotDraftError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    except UnbalancedTransactionError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    return {
        "status": "posted",
        "transaction": result.transaction,
        "parity_ok": result.parity_ok,
        "parity_report": asdict(result.parity_report),
    }


# ---------------------------------------------------------------------------
# POST /reject — discard the draft
# ---------------------------------------------------------------------------


@router.post(
    "/reject",
    summary="Discard a draft transaction",
    status_code=200,
    responses={
        404: {"description": "Transaction not found"},
        422: {"description": "Transaction not in draft"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="orchestrator", access="write")
async def reject(
    data: TransactionRef,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity scope (required when several are active)"
    ),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Discard the draft. Posted rows are append-only — never deleted.

    The resolved entity scope passes through to ``reject_entry``: a draft
    stamped with a different entity is refused (404 entity_mismatch) —
    never a cross-entity discard (Contract F20).
    """
    try:
        scope_id = await _resolve_scope(db, entity_id)
    except AmbiguousEntityError as exc:
        return _ambiguous_response(exc)
    except EntityNotFoundError as exc:
        return _entity_not_found_response(exc)
    try:
        result = await reject_entry(db, data.transaction_id, entity_id=scope_id)
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message)
    except TransactionNotDraftError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    except TransactionOwnedByInvoiceError as exc:
        # F55 fix: an invoice's journal is not the chat's to discard.
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "type": "transaction_owned_by_invoice",
                "invoice_id": str(exc.invoice_id),
                "message": exc.message,
            },
        )
    except EntityScopeError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "type": exc.error_type or "entity_mismatch",
                "message": exc.message,
            },
        )
    return {"status": result.status, "transaction_id": str(result.transaction_id)}


# ---------------------------------------------------------------------------
# GET /pending — drafts awaiting approval (newest first)
# ---------------------------------------------------------------------------


@router.get(
    "/pending",
    summary="List draft transactions awaiting approval",
    status_code=200,
    responses={409: {"description": "Ambiguous entity scope: {type: ambiguous_entity}"}},
)
@isolated(auth="authenticated", scope="entity:required", module="orchestrator", access="read")
async def pending(
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity scope (required when several are active)"
    ),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return drafts only (status='draft'), newest first, with legs —
    scoped to the resolved entity (stamped rows) in multi-entity mode.

    An invoice's own journal draft is excluded (F55 fix): it is managed by
    the invoice's approve/reject/cancel path, and offering it here is what
    let the chat's generic Reject target (and orphan) it.
    """
    try:
        scope_id = await _resolve_scope(db, entity_id)
    except AmbiguousEntityError as exc:
        return _ambiguous_response(exc)
    except EntityNotFoundError as exc:
        return _entity_not_found_response(exc)
    transactions, total = await TransactionService.list_transactions(
        db,
        status="draft",
        entity_id=scope_id,
        exclude_invoice_linked=True,
    )
    return {
        "transactions": [
            TransactionService._transaction_to_response(t) for t in transactions
        ],
        "total": total,
    }


# ---------------------------------------------------------------------------
# GET /sessions/{session_id} — the durable chat audit trail (F71)
# ---------------------------------------------------------------------------


@router.get(
    "/sessions/{session_id}",
    summary="Read a chat session and verify its hash chain",
)
@isolated(auth="authenticated", scope="entity:required", module="orchestrator", access="read")
async def session_history(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Every turn of one chat session, oldest first.

    The hash chain is verified on read, so the response itself says whether
    the transcript is intact. A non-admin may only read a session whose turns
    are all their own.
    """
    turns = await chat_audit_service.session_turns(db, session_id)
    if not turns:
        raise HTTPException(status_code=404, detail="unknown chat session")
    if current_user.role not in ("owner", "admin") and any(
        turn.user_id != current_user.id for turn in turns
    ):
        raise HTTPException(
            status_code=403, detail="this chat session belongs to another user"
        )
    return {
        "session_id": session_id,
        "verified": chat_audit_service.verify_session(turns),
        "turns": [
            {
                "id": str(turn.id),
                "role": turn.role,
                "content": turn.content,
                "payload": turn.payload,
                "transaction_id": (
                    str(turn.transaction_id) if turn.transaction_id else None
                ),
                "created_at": turn.created_at.isoformat(),
                "prev_hash": turn.prev_hash,
                "hash": turn.hash,
            }
            for turn in turns
        ],
    }
