"""FastAPI router for Document OCR & Extraction endpoints."""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from collections import OrderedDict, deque
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services import login_throttle
from src.services.entity_service import (
    AmbiguousEntityError,
    resolve_entity_scope,
)
from src.services.document_service import (
    DocumentContentUnavailableError,
    DocumentNotFoundError,
    DocumentService,
    DocumentServiceError,
    DocumentTooLargeError,
    ExtractionAlreadyConfirmedError,
)
from src.validators.document import (
    ConfirmExtractionRequest,
    DocumentListResponse,
    DocumentResponse,
    DocumentUploadResponse,
)

router = APIRouter(prefix="/api/v1/documents", tags=["Document OCR"])

#: Read the upload in bounded chunks so a caller cannot make the process
#: buffer an unbounded body before the service's size check runs (Kolega
#: M32).  Starlette has already spooled the multipart part, but the route
#: itself must never materialize more than the cap in memory.
UPLOAD_CHUNK_BYTES = 1024 * 1024

#: Multipart boundaries and part headers add a few hundred bytes around the
#: file.  The Content-Length guard (which runs before ``file.read()``) is
#: deliberately loose by this much so a legal 25 MiB upload is not refused
#: for its boundary alone; the exact cap is enforced on the bytes.
MULTIPART_OVERHEAD_BYTES = 8 * 1024


#: The entity context a proxying front end sets for the selected company.
ENTITY_HEADER = "x-entity-id"

#: OCR extract/confirm trigger an expensive extraction.  Both used to accept
#: an unbounded stream of calls from one authenticated caller (round-5
#: finding 50212717).  The limiter is process-local and bounded: a
#: multi-worker deployment gets N windows, which still caps one worker's
#: work; ``0`` disables the cap for an operator who really wants that.
OCR_RATE_LIMIT_REQUESTS = 30
OCR_RATE_LIMIT_WINDOW_SECONDS = 60.0
#: Hard ceiling on the number of live caller buckets, so a flood of distinct
#: tokens/addresses cannot grow the map without bound.
OCR_RATE_LIMIT_MAX_BUCKETS = 4096
_ocr_windows: "OrderedDict[str, deque[float]]" = OrderedDict()


def _ocr_rate_settings() -> tuple[int, float]:
    """Read the limit at call time so a deployment (or a test) can set it."""
    try:
        requests = int(
            os.getenv("DOCUMENT_OCR_RATE_LIMIT", str(OCR_RATE_LIMIT_REQUESTS))
        )
    except ValueError:
        requests = OCR_RATE_LIMIT_REQUESTS
    try:
        window = float(
            os.getenv(
                "DOCUMENT_OCR_RATE_LIMIT_WINDOW_SECONDS",
                str(OCR_RATE_LIMIT_WINDOW_SECONDS),
            )
        )
    except ValueError:
        window = OCR_RATE_LIMIT_WINDOW_SECONDS
    return max(requests, 0), max(window, 1.0)


def _ocr_rate_key(request: Request) -> str:
    """A per-caller key: the bearer token digest, else the trusted-proxy IP.

    The token is only fingerprinted (sha256), never stored as presented.  The
    IP fallback uses the same trusted-proxy rule as login throttling, so a
    spoofed ``X-Forwarded-For`` from an untrusted peer cannot pick its bucket.
    """
    header = (request.headers.get("authorization") or "").strip()
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            return "token:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return "ip:" + (login_throttle.client_bucket(request) or "unknown")


def _enforce_ocr_rate_limit(request: Request) -> None:
    """Refuse this caller with 429 when the OCR window is full."""
    requests, window = _ocr_rate_settings()
    if requests <= 0:
        return
    now = time.monotonic()
    key = _ocr_rate_key(request)
    recent = _ocr_windows.get(key)
    if recent is None:
        while len(_ocr_windows) >= OCR_RATE_LIMIT_MAX_BUCKETS:
            _ocr_windows.popitem(last=False)
        recent = deque()
        _ocr_windows[key] = recent
    else:
        _ocr_windows.move_to_end(key)
    while recent and now - recent[0] >= window:
        recent.popleft()
    if len(recent) >= requests:
        retry_after = max(1, int(window - (now - recent[0])))
        raise HTTPException(
            status_code=429,
            detail="Too many OCR requests; wait a moment and try again.",
            headers={"Retry-After": str(retry_after)},
        )
    recent.append(now)


def _header_entity_id(request: Request) -> Optional[uuid.UUID]:
    """The ``X-Entity-Id`` context header, or None when it is absent."""
    raw = request.headers.get(ENTITY_HEADER)
    if not raw or not raw.strip():
        return None
    try:
        return uuid.UUID(raw.strip())
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "type": "invalid_entity_id",
                "message": f"X-Entity-Id '{raw}' is not a UUID",
            },
        ) from exc


async def selected_entity_scope(
    request: Request,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book the request acts on (Kolega H8). The "
            "app sends the selected company as this query parameter or as "
            "the X-Entity-Id header; omitted resolves the single active "
            "company, and is a 409 when several are active."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> Optional[uuid.UUID]:
    """Resolve the request's book scope — explicit, else the active company.

    A document request must never fall back to "every company's documents":
    the omitted id means "the company this deployment has selected" (the
    single active one), not the whole table.  More than one active company
    is the same fail-loud 409 the orchestrator answers, never a silent
    global read.
    """
    try:
        explicit = entity_id if entity_id is not None else _header_entity_id(
            request
        )
        return await resolve_entity_scope(db, explicit)
    except AmbiguousEntityError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "type": exc.error_type or "ambiguous_entity",
                "message": exc.message,
            },
        )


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
async def upload_document(
    request: Request,
    file: UploadFile = File(..., description="Receipt or invoice document (JPEG, PNG, PDF)"),
    scope_id: Optional[uuid.UUID] = Depends(selected_entity_scope),
    db: AsyncSession = Depends(get_db),
) -> DocumentUploadResponse:
    """Upload a receipt or invoice document for OCR data extraction.

    Supported formats: image/jpeg, image/png, application/pdf.
    Extraction is triggered automatically after upload.
    In MVP mode, extraction is simulated based on filename patterns.
    """
    if not file.content_type:
        raise HTTPException(
            status_code=422,
            detail="Content-Type header is required",
        )

    limit = DocumentService.MAX_DOCUMENT_BYTES
    try:
        # Kolega M32 — refuse an oversized body BEFORE reading it into memory.
        # The multipart parser may know the part's size already; when it does
        # not (custom clients), the chunked read below enforces the cap.
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit + MULTIPART_OVERHEAD_BYTES:
                    raise DocumentTooLargeError(int(declared), limit)
            except ValueError:
                # A malformed Content-Length is the server stack's problem,
                # not a reason to reject a body that may still be legal.
                pass
        if file.size is not None and file.size > limit:
            raise DocumentTooLargeError(int(file.size), limit)

        chunks: list[bytes] = []
        read_bytes = 0
        while True:
            chunk = await file.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            read_bytes += len(chunk)
            if read_bytes > limit:
                raise DocumentTooLargeError(read_bytes, limit)
            chunks.append(chunk)
        file_content = b"".join(chunks)
        if not file_content:
            raise HTTPException(
                status_code=422,
                detail="Empty file uploaded",
            )

        return await DocumentService.upload_document(
            db,
            file_content=file_content,
            filename=file.filename or "unnamed",
            content_type=file.content_type,
            entity_id=scope_id,
        )
    except DocumentServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET / — List documents
# ---------------------------------------------------------------------------


@router.get(
    "/",
    response_model=DocumentListResponse,
    summary="List documents",
    status_code=status.HTTP_200_OK,
)
async def list_documents(
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status: uploaded, extracting, extracted, reviewed, failed",
    ),
    scope_id: Optional[uuid.UUID] = Depends(selected_entity_scope),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> DocumentListResponse:
    """List all uploaded documents with optional status filter and pagination."""
    items, total = await DocumentService.list_documents(
        db,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
        entity_id=scope_id,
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
async def get_document(
    document_id: uuid.UUID,
    scope_id: Optional[uuid.UUID] = Depends(selected_entity_scope),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Return a single document by its UUID, including any extraction data."""
    document = await DocumentService.get_document(
        db, document_id, entity_id=scope_id
    )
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
async def download_document(
    document_id: uuid.UUID,
    scope_id: Optional[uuid.UUID] = Depends(selected_entity_scope),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the original uploaded file, byte for byte.

    The bytes come from stored content (Finding 29). A row uploaded before
    storage was wired has no content; that is a 410 with an explicit
    message, never a body of zeros posing as the file.

    ``entity_id`` scopes the download (Kolega H8): an id from another
    company's book answers 404 like any other missing document.
    """
    document = await DocumentService.get_document_raw(
        db, document_id, entity_id=scope_id
    )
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
async def extract_document(
    request: Request,
    document_id: uuid.UUID,
    scope_id: Optional[uuid.UUID] = Depends(selected_entity_scope),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Explicitly trigger extraction on a previously uploaded document.

    Re-runs extraction even if the document was already extracted,
    overwriting the previous extraction data.
    Useful for retrying a failed extraction or re-extracting with
    an updated engine.  ``entity_id`` scopes the trigger (Kolega H8) and
    the caller is rate-limited because extraction is expensive.
    """
    _enforce_ocr_rate_limit(request)
    try:
        return await DocumentService.extract_data(
            db, document_id, entity_id=scope_id
        )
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
async def confirm_extraction(
    request: Request,
    document_id: uuid.UUID,
    data: ConfirmExtractionRequest,
    scope_id: Optional[uuid.UUID] = Depends(selected_entity_scope),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Mark a document's extraction as reviewed by a human.

    Optionally provide corrected data, which replaces the original
    extraction_data and sets confidence_score to 1.0 (human-verified).
    ``entity_id`` scopes the review (Kolega H8); the same per-caller OCR
    budget as extract applies.
    """
    _enforce_ocr_rate_limit(request)
    try:
        return await DocumentService.confirm_extraction(
            db,
            document_id=document_id,
            corrected_data=data.corrected_data,
            entity_id=scope_id,
        )
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ExtractionAlreadyConfirmedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
