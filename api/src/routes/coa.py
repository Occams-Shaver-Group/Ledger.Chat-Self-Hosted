"""FastAPI router for Chart of Accounts endpoints."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.coa_service import (
    AccountInUseError,
    AccountNotFoundError,
    CoaService,
    DuplicateCodeError,
    InvalidCodeRangeError,
    InvalidTemplateNameError,
    TemplateNotFoundError,
)
from src.validators.account import (
    AccountCreate,
    AccountListResponse,
    AccountResponse,
    AccountUpdate,
    VatRateUpdate,
)

router = APIRouter(prefix="/api/v1/coa", tags=["Chart of Accounts"])


# ---------------------------------------------------------------------------
# GET / — List accounts
# ---------------------------------------------------------------------------
@router.get(
    "/",
    response_model=AccountListResponse,
    summary="List all accounts",
    status_code=status.HTTP_200_OK,
)
async def list_accounts(
    include_inactive: bool = False,
    entity_id: Optional[uuid.UUID] = None,
    db: AsyncSession = Depends(get_db),
) -> AccountListResponse:
    """Return all active accounts, or all accounts if include_inactive=true.

    ``entity_id`` (Contract F39, from the chat-ui proxy) scopes the listing
    to one entity's COA; ``None`` keeps the legacy global listing.
    """
    accounts = await CoaService.list_accounts(
        db, include_inactive=include_inactive, entity_id=entity_id
    )
    return AccountListResponse(accounts=accounts, total=len(accounts))


# ---------------------------------------------------------------------------
# GET /{account_id} — Get account by ID
# ---------------------------------------------------------------------------
@router.get(
    "/{account_id}",
    response_model=AccountResponse,
    summary="Get account by ID",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Account not found"}},
)
async def get_account(
    account_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Return a single account by its UUID."""
    account = await CoaService.get_account(db, account_id)
    if account is None:
        raise HTTPException(status_code=404, detail=f"Account '{account_id}' not found")
    return account


# ---------------------------------------------------------------------------
# POST / — Create account
# ---------------------------------------------------------------------------
@router.post(
    "/",
    response_model=AccountResponse,
    summary="Create a new account",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Account code already exists"}, 422: {"description": "Validation error"}},
)
async def create_account(
    data: AccountCreate,
    entity_id: Optional[uuid.UUID] = None,
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Create a new account. Code must be unique and in valid range for category.

    ``entity_id`` (Contract F39, from the chat-ui proxy) stamps the new
    account with the entity scope; ``None`` keeps the legacy global stamp.
    """
    try:
        return await CoaService.create_account(db, data, entity_id=entity_id)
    except DuplicateCodeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvalidCodeRangeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# PATCH /{account_id} — Update account
# ---------------------------------------------------------------------------
@router.patch(
    "/{account_id}",
    response_model=AccountResponse,
    summary="Partially update an account",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Account not found"}, 422: {"description": "Validation error"}},
)
async def update_account(
    account_id: uuid.UUID,
    data: AccountUpdate,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose COA owns this account (Kolega H9). The "
            "Selected company is required for a scoped edit; omitted only "
            "reaches legacy (unscoped) accounts."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Update one or more fields on an existing account.

    The account must belong to ``entity_id``'s book; another company's id
    answers 404 (Kolega H9).
    """
    try:
        return await CoaService.update_account(
            db, account_id, data, entity_id=entity_id
        )
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvalidCodeRangeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# DELETE /{account_id} — Soft delete account
# ---------------------------------------------------------------------------
@router.delete(
    "/{account_id}",
    response_model=AccountResponse,
    summary="Soft-delete an account",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Account not found"},
        409: {"description": "Account has transactions and cannot be deleted"},
    },
)
async def soft_delete_account(
    account_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose COA owns this account (Kolega H9); another "
            "company's account answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Soft-delete an account by setting is_active=False.

    Contract F39 — refused with 409 when the account has ANY transactions
    (Postgres or Formance).  The account must belong to ``entity_id``'s
    book (Kolega H9).
    """
    try:
        return await CoaService.soft_delete_account(
            db, account_id, entity_id=entity_id
        )
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except AccountInUseError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# PUT /{account_id}/vat-rate — Set VAT rate
# ---------------------------------------------------------------------------
@router.put(
    "/{account_id}/vat-rate",
    response_model=AccountResponse,
    summary="Set VAT rate on an account",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Account not found"}, 422: {"description": "Invalid VAT rate"}},
)
async def set_vat_rate(
    account_id: uuid.UUID,
    data: VatRateUpdate,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose COA owns this account (Kolega H9); another "
            "company's account answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> AccountResponse:
    """Set or update the default VAT rate for an account.

    The account must belong to ``entity_id``'s book (Kolega H9)."""
    try:
        return await CoaService.set_vat_rate(
            db, account_id, data.vat_rate, entity_id=entity_id
        )
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /templates/{template_name}/load — Load a COA template
# ---------------------------------------------------------------------------
@router.post(
    "/templates/{template_name}/load",
    response_model=AccountListResponse,
    summary="Load a COA template",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Template not found"}},
)
async def load_template(
    template_name: str,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose COA receives the template (Kolega H9). The "
            "setup flow always sends it, so template rows are stamped with "
            "the new company's book, never the global one."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> AccountListResponse:
    """Load accounts from a COA template JSON file into the database.

    Template names correspond to files in api/src/coa_templates/.
    Available: uk_sole_trader_no_vat, uk_sole_trader_vat, uk_limited_company_no_vat,
    uk_limited_company_vat, uk_partnership_no_vat, uk_partnership_vat,
    micro_entity_simplified, property_landlord_vat

    With ``entity_id`` the rows are stamped with that company (Kolega H9);
    a malformed or path-like template name is refused (Kolega M6).
    """
    try:
        accounts = await CoaService.load_template(
            db, template_name, entity_id=entity_id
        )
    except (TemplateNotFoundError, InvalidTemplateNameError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    return AccountListResponse(accounts=accounts, total=len(accounts))
