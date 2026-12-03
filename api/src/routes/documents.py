"""FastAPI router for Document OCR & Extraction endpoints.

Every route here declares ``scope="entity:required"``.  The owner reversed
T7's tenant-wide decision (``docs/contracts/T7-trust-boundary.md`` §5): a
document is one company's record, so ``PermissionRoute`` binds the request's
entity (``X-Entity-Id`` or the ``entity_id`` query parameter) on all six, the
upload stamps it on the row, and T3's listener turns another entity's id into
a 404.  ``scope="tenant"`` bound nothing and left ``list_documents`` issuing
``select(Document)`` with no entity predicate -- the known reason ``enforce``
could not be armed.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.document_service import (
    DocumentContentUnavailableError,
    DocumentNotFoundError,
    DocumentService,
    DocumentServiceError,
    ExtractionAlreadyConfirmedError,
)
from src.tenancy.scope_enforcement import current_entity_scope
from src.validators.document import (
    ConfirmExtractionRequest,
    DocumentListResponse,
    DocumentResponse,
    DocumentUploadResponse,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/documents", tags=["Document OCR"], route_class=PermissionRoute)


def _document_error(exc: DocumentServiceError) -> HTTPException:
    """A refusal that names its rule when it has one (the invoice route's shape).

    ``document_entity_required`` is the one a client must branch on -- it says
    which signal is missing, not merely that the upload failed.  The older
    document refusals carry no ``error_type`` and keep their plain message, so
    nothing already relying on that text changes shape.
    """
    if exc.error_type:
        return HTTPException(
            status_code=exc.status_code,
            detail={
                "type": exc.error_type,
                "code": exc.error_type,
                "message": exc.message,
            },
        )
    return HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /upload — Upload document
# ---------------------------------------------------------------------------


@router.post(
    "/upload",
    response_model=DocumentUploadResponse,
    summary="Upload a document for OCR extraction",
    status_code=status.HTTP_201_CREATED,
    responses={
        422: {"description": "Unsupported content type"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="documents", access="write")
async def upload_document(
    file: UploadFile = File(..., description="Receipt or invoice document (JPEG, PNG, PDF)"),
    db: AsyncSession = Depends(get_db),
) -> DocumentUploadResponse:
    """Upload a receipt or invoice document for OCR data extraction.

    Supported formats: image/jpeg, image/png, application/pdf.
    Extraction is triggered automatically after upload.
    In MVP mode, extraction is simulated based on filename patterns.

    The document is attributed to the entity the request is bound to (the
    ``PermissionRoute`` dependency installed it from ``X-Entity-Id`` or the
    ``entity_id`` query parameter).  With no bound entity the service refuses
    with 422 ``document_entity_required`` rather than storing an unattributed
    row; the argument is explicit here so the route's decision is visible at
    the seam that makes it.
    """
    if not file.content_type:
        raise HTTPException(
            status_code=422,
            detail="Content-Type header is required",
        )

    file_content = await file.read()
    if not file_content:
        raise HTTPException(
            status_code=422,
            detail="Empty file uploaded",
        )

    try:
        return await DocumentService.upload_document(
            db,
            file_content=file_content,
            filename=file.filename or "unnamed",
            content_type=file.content_type,
            entity_id=current_entity_scope.get(),
        )
    except DocumentServiceError as exc:
        raise _document_error(exc) from exc


# ---------------------------------------------------------------------------
# GET / — List documents
# ---------------------------------------------------------------------------


@router.get(
    "/",
    response_model=DocumentListResponse,
    summary="List documents",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="documents", access="read")
async def list_documents(
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status: uploaded, extracting, extracted, reviewed, failed",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> DocumentListResponse:
    """List all uploaded documents with optional status filter and pagination.

    The result is this entity's documents only: T3's listener injects
    ``Document.entity_id == <bound scope>`` into both the page and the count,
    so an unattributed legacy row is invisible to a scoped read rather than
    shared between companies.
    """
    items, total = await DocumentService.list_documents(
        db,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
    )
    return DocumentListResponse(items=items, total=total)


# ---------------------------------------------------------------------------
# GET /{document_id} — Get document with extraction
# ---------------------------------------------------------------------------


@router.get(
    "/{document_id}",
    response_model=DocumentResponse,
    summary="Get document with extraction data",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Document not found"}},
)
@isolated(auth="authenticated", scope="entity:required", module="documents", access="read")
async def get_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Return a single document by its UUID, including any extraction data."""
    document = await DocumentService.get_document(db, document_id)
    if document is None:
        raise HTTPException(
            status_code=404,
            detail=f"Document '{document_id}' not found",
        )
    return document


# ---------------------------------------------------------------------------
# GET /{document_id}/download — Download original file
# ---------------------------------------------------------------------------


@router.get(
    "/{document_id}/download",
    summary="Download original document file",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Document not found"},
        410: {"description": "Stored content unavailable (legacy upload)"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="documents", access="read")
async def download_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the original uploaded file, byte for byte.

    The bytes come from stored content (Finding 29). A row uploaded before
    storage was wired has no content; that is a 410 with an explicit
    message, never a body of zeros posing as the file.
    """
    document = await DocumentService.get_document_raw(db, document_id)
    if document is None:
        raise HTTPException(
            status_code=404,
            detail=f"Document '{document_id}' not found",
        )
    if document.content is None:
        missing = DocumentContentUnavailableError(str(document_id))
        raise HTTPException(
            status_code=missing.status_code,
            detail=missing.message,
        )

    return Response(
        content=document.content,
        media_type=document.content_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{document.filename}"'
            ),
            "X-Document-Status": document.status,
            "X-Content-SHA256": document.content_sha256 or "",
        },
    )


# ---------------------------------------------------------------------------
# POST /{document_id}/extract — Trigger extraction
# ---------------------------------------------------------------------------


@router.post(
    "/{document_id}/extract",
    response_model=DocumentResponse,
    summary="Trigger OCR extraction on a document",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Document not found"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="documents", access="write")
async def extract_document(
    document_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Explicitly trigger extraction on a previously uploaded document.

    Re-runs extraction even if the document was already extracted,
    overwriting the previous extraction data.
    Useful for retrying a failed extraction or re-extracting with
    an updated engine.
    """
    try:
        return await DocumentService.extract_data(db, document_id)
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{document_id}/confirm — Confirm/review extraction
# ---------------------------------------------------------------------------


@router.post(
    "/{document_id}/confirm",
    response_model=DocumentResponse,
    summary="Confirm or correct extracted data",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Document not found"},
        409: {"description": "Extraction already reviewed"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="documents", access="write")
async def confirm_extraction(
    document_id: uuid.UUID,
    data: ConfirmExtractionRequest,
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Mark a document's extraction as reviewed by a human.

    Optionally provide corrected data, which replaces the original
    extraction_data and sets confidence_score to 1.0 (human-verified).
    """
    try:
        return await DocumentService.confirm_extraction(
            db,
            document_id=document_id,
            corrected_data=data.corrected_data,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ExtractionAlreadyConfirmedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
