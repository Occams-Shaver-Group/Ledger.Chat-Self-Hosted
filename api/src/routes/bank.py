"""FastAPI router for Bank Statement Import endpoints."""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.routes._entity_scope import entity_scope
from src.services.bank_service import (
    BankAccountNotFoundError,
    BankService,
    BankServiceError,
    BankTransactionNotFoundError,
)
from src.validators.bank import (
    BankAccountCreate,
    BankAccountResponse,
    BankImportResult,
    BankTransactionResponse,
    CategorizeTransaction,
)

router = APIRouter(prefix="/api/v1/bank", tags=["Bank Statement Import"])

#: Statements are read in bounded chunks; the handler never calls the
#: unbounded ``file.read()``.  10 MiB is far above a real statement and far
#: below what an authenticated caller could previously make the process
#: buffer in memory.
STATEMENT_CHUNK_BYTES = 1024 * 1024
MAX_STATEMENT_BYTES = 10 * 1024 * 1024

#: A generic type says nothing about the content, so the extension decides;
#: a specific type must be one this route can actually parse.
_GENERIC_UPLOAD_TYPES = frozenset(
    {"", "application/octet-stream", "binary/octet-stream"}
)
_CSV_CONTENT_TYPES = frozenset(
    {
        "text/csv",
        "application/csv",
        "text/plain",
        "application/vnd.ms-excel",
    }
)
_CSV_EXTENSIONS = frozenset({".csv"})
_OFX_CONTENT_TYPES = frozenset(
    {
        "application/x-ofx",
        "application/ofx",
        "text/xml",
        "application/xml",
        "text/plain",
    }
)
_OFX_EXTENSIONS = frozenset({".ofx", ".qfx"})


def _upload_suffix(filename: Optional[str]) -> str:
    return Path(filename or "").suffix.lower()


def _resolved_scope(scope: object) -> Optional[uuid.UUID]:
    """The value FastAPI resolved for ``entity_scope``.

    A handler is normally called by FastAPI, which replaces the ``Depends``
    marker with the resolved company (or ``None`` for the legacy book).  A
    direct unit-test call can pass the marker itself; that is not a company
    id and must not be handed to the service as one.
    """
    return scope if isinstance(scope, uuid.UUID) else None


def _scope_kwargs(scope: object) -> dict[str, object]:
    """Pass ``entity_id`` only when the dependency actually resolved.

    FastAPI always resolves a dependency to a UUID or ``None``, so a real
    request always carries the scope.  A direct Python call (unit tests) may
    still hold the ``Depends`` marker; there is no request to scope, and the
    service's legacy keyword is the pre-existing behaviour.
    """
    if scope is None or isinstance(scope, uuid.UUID):
        return {"entity_id": _resolved_scope(scope)}
    return {}


async def _read_statement_upload(
    file: UploadFile,
    *,
    kind: str,
    extensions: frozenset[str],
    content_types: frozenset[str],
) -> bytes:
    """Read one statement upload with a type check and a streaming cap.

    The handler used ``await file.read()``: the whole multipart part was
    loaded before any size was considered, so a caller could make the
    process buffer arbitrary memory.  The chunks are counted here and the
    upload is refused at the cap; the filename extension and (when specific)
    the declared content type must match what the importer can parse.
    """
    suffix = _upload_suffix(file.filename)
    if suffix not in extensions:
        allowed = ", ".join(sorted(extensions))
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"{kind} uploads must use one of: {allowed}",
        )
    declared = (file.content_type or "").split(";", 1)[0].strip().lower()
    if declared not in _GENERIC_UPLOAD_TYPES and declared not in content_types:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"{kind} upload has an unsupported content type ({declared})",
        )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(STATEMENT_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_STATEMENT_BYTES:
            raise HTTPException(
                status_code=getattr(
                    status, "HTTP_413_CONTENT_TOO_LARGE", 413
                ),
                detail=(
                    f"{kind} upload is larger than the "
                    f"{MAX_STATEMENT_BYTES // (1024 * 1024)} MiB limit"
                ),
            )
        chunks.append(chunk)
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# POST /accounts — Create bank account
# ---------------------------------------------------------------------------


@router.post(
    "/accounts",
    response_model=BankAccountResponse,
    summary="Create a new bank account",
    status_code=status.HTTP_201_CREATED,
)
async def create_account(
    data: BankAccountCreate,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankAccountResponse:
    """Create a new bank account for statement import."""
    return await BankService.create_account(db, data, entity_id=scope)


# ---------------------------------------------------------------------------
# GET /accounts — List bank accounts
# ---------------------------------------------------------------------------


@router.get(
    "/accounts",
    response_model=list[BankAccountResponse],
    summary="List bank accounts",
    status_code=status.HTTP_200_OK,
)
async def list_accounts(
    include_inactive: bool = Query(
        False,
        description="Include inactive bank accounts",
    ),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> list[BankAccountResponse]:
    """List bank accounts, optionally including inactive ones."""
    return await BankService.list_accounts(
        db, include_inactive=include_inactive, entity_id=scope
    )


# ---------------------------------------------------------------------------
# GET /accounts/{account_id} — Get bank account
# ---------------------------------------------------------------------------


@router.get(
    "/accounts/{account_id}",
    response_model=BankAccountResponse,
    summary="Get bank account by ID",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Bank account not found"}},
)
async def get_account(
    account_id: uuid.UUID,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankAccountResponse:
    """Return a single bank account by its UUID."""
    account = await BankService.get_account(db, account_id, entity_id=scope)
    if account is None:
        raise HTTPException(
            status_code=404,
            detail=f"Bank account '{account_id}' not found",
        )
    return account


# ---------------------------------------------------------------------------
# POST /import/csv — Import CSV statement
# ---------------------------------------------------------------------------


@router.post(
    "/import/csv",
    response_model=BankImportResult,
    summary="Import bank statement from CSV",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Bank account not found"},
        422: {"description": "CSV parsing error"},
    },
)
async def import_csv(
    file: UploadFile = File(..., description="CSV statement file"),
    account_id: uuid.UUID = Query(..., description="Bank account UUID"),
    template: Optional[str] = Query(
        None,
        pattern=r"^[a-z0-9_]+$",
        description=(
            "Bank template name (barclays, hsbc, lloyds, natwest, monzo, "
            "starling, revolut). Lower-case letters, digits and underscores "
            "only — a bare file stem, never a path. BankService also resolves "
            "and confines the name to bank_templates; this refuses a "
            "path-shaped value at the edge (M36)."
        ),
    ),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankImportResult:
    """Import transactions from a CSV bank statement.

    Auto-detects columns if no template specified. Duplicates are detected
    via SHA-256 hash and skipped automatically.

    The account must belong to the request's resolved company; another
    company's account is a 404, exactly like a missing one.
    """
    file_content = await _read_statement_upload(
        file,
        kind="CSV statement",
        extensions=_CSV_EXTENSIONS,
        content_types=_CSV_CONTENT_TYPES,
    )
    try:
        return await BankService.import_csv(
            db,
            account_id=account_id,
            file_content=file_content,
            template_name=template,
            **_scope_kwargs(scope),
        )
    except BankAccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /import/ofx — Import OFX statement
# ---------------------------------------------------------------------------


@router.post(
    "/import/ofx",
    response_model=BankImportResult,
    summary="Import bank statement from OFX",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Bank account not found"},
        422: {"description": "OFX parsing error"},
    },
)
async def import_ofx(
    file: UploadFile = File(..., description="OFX statement file"),
    account_id: uuid.UUID = Query(..., description="Bank account UUID"),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankImportResult:
    """Import transactions from an OFX bank statement (versions 1.02, 2.1, 2.2).

    Duplicates are detected via FITID and skipped automatically. The account
    must belong to the request's resolved company; another company's account
    is a 404.
    """
    file_content = await _read_statement_upload(
        file,
        kind="OFX statement",
        extensions=_OFX_EXTENSIONS,
        content_types=_OFX_CONTENT_TYPES,
    )
    try:
        return await BankService.import_ofx(
            db,
            account_id=account_id,
            file_content=file_content,
            **_scope_kwargs(scope),
        )
    except BankAccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /transactions — List bank transactions
# ---------------------------------------------------------------------------


@router.get(
    "/transactions",
    response_model=list[BankTransactionResponse],
    summary="List bank transactions",
    status_code=status.HTTP_200_OK,
)
async def list_transactions(
    account_id: uuid.UUID = Query(..., description="Bank account UUID"),
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status: imported, categorized, reconciled",
    ),
    date_from: Optional[date] = Query(
        None,
        description="Filter transactions from this date (inclusive)",
    ),
    date_to: Optional[date] = Query(
        None,
        description="Filter transactions to this date (inclusive)",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> list[BankTransactionResponse]:
    """List bank transactions for a specific bank account with optional filters.

    The account must belong to the request's resolved company; another
    company's account answers 404.
    """
    try:
        items, _total = await BankService.list_transactions(
            db,
            account_id=account_id,
            status=status_filter,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
            **_scope_kwargs(scope),
        )
    except BankAccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return items


# ---------------------------------------------------------------------------
# PATCH /transactions/{transaction_id}/categorize — Categorize transaction
# ---------------------------------------------------------------------------


@router.patch(
    "/transactions/{transaction_id}/categorize",
    response_model=BankTransactionResponse,
    summary="Categorize a bank transaction",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Bank transaction not found"}},
)
async def categorize_transaction(
    transaction_id: uuid.UUID,
    data: CategorizeTransaction,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankTransactionResponse:
    """Assign a category and/or contact to a bank transaction.

    Automatically transitions status from 'imported' to 'categorized'.
    The transaction's bank account and the named contact must both belong to
    the request's resolved company.
    """
    try:
        return await BankService.categorize_transaction(
            db,
            transaction_id=transaction_id,
            contact_id=data.contact_id,
            category=data.category,
            **_scope_kwargs(scope),
        )
    except BankTransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
