"""Approval middleware — threshold-based approval routing for write operations.

Provides `require_approval` dependency that auto-approves small amounts
and creates approval requests for amounts above the threshold.

**NOT A LIVE ROUTE DEPENDENCY.** No router in ``api/src`` imports this module
or names ``require_approval`` in a route signature; the only callers are the
unit tests that pin its contract. It is retained as a vetted building block
for a future approval-gated write, but nothing in the running application is
gated by it today. Do not read its presence as "large writes require
approval", and do not attach it to a route without an owner decision (the
approval request would change that route's response contract to 202).

The amount is read from the referenced record in the server's own database,
inside the dependency. There is no parameter through which a route can supply
money — not a literal, not a callback — so ``payload.total_amount`` cannot be
smuggled into the £500 comparison: the client controls which record the route
names (its path id), and the server decides what that record is worth.
"""

from __future__ import annotations

import uuid
from typing import Callable, Optional

from fastapi import Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.approval_service import (
    AUTO_APPROVE_THRESHOLD,
    ApprovalService,
    ApprovalServiceError,
)
from src.validators.approval import ApprovalCreate

#: This module is a building block, not a gate wired into the app. Any route
#: that wants it must depend on ``require_approval`` explicitly; the flag is
#: here so the fact is greppable and testable rather than folklore.
IS_ROUTE_DEPENDENCY = False

# ---------------------------------------------------------------------------
# Threshold constants (imported from service for single source of truth)
# ---------------------------------------------------------------------------

THRESHOLD_AUTO = AUTO_APPROVE_THRESHOLD  # 50000 pence = £500.00

#: The model and the pence column each approval-bearing record derives its
#: amount from.  Kept here, next to the threshold, so a new record type must
#: state how it is valued rather than trusting a caller to say.
_TRANSACTION = "transaction"
_INVOICE = "invoice"
_VAT_RETURN = "vat_return"

_AMOUNT_COLUMNS: dict[str, str] = {
    _TRANSACTION: "total_amount",
    _INVOICE: "total",
    _VAT_RETURN: "box5",
}


async def _server_amount(
    db: AsyncSession,
    transaction_id: Optional[uuid.UUID],
    invoice_id: Optional[uuid.UUID],
    vat_return_id: Optional[uuid.UUID],
) -> tuple[int, str]:
    """Load the referenced row and return ``(|amount|, kind)`` in pence.

    The amount is read from the persisted record, never from the request.
    A missing row is a 404; a row that has no amount yet (a draft without a
    computed total) is refused rather than read as zero, because zero would
    auto-approve a write the server cannot value.  The comparison uses the
    magnitude: a £10,000 credit is as material as a £10,000 debit.
    """
    if transaction_id is not None:
        from src.models.transaction import Transaction

        kind, record_id = _TRANSACTION, transaction_id
        row = await db.get(Transaction, record_id)
    elif invoice_id is not None:
        from src.models.invoice import Invoice

        kind, record_id = _INVOICE, invoice_id
        row = await db.get(Invoice, record_id)
    else:
        from src.models.vat import VatReturn

        kind, record_id = _VAT_RETURN, vat_return_id
        row = await db.get(VatReturn, record_id)

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{kind} '{record_id}' not found for approval",
        )

    amount = getattr(row, _AMOUNT_COLUMNS[kind], None)
    if amount is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"{kind} '{record_id}' has no amount yet; the server cannot "
                "apply the approval threshold"
            ),
        )
    return abs(int(amount)), kind


# ---------------------------------------------------------------------------
# require_approval — FastAPI dependency factory
# ---------------------------------------------------------------------------


def require_approval(
    *,
    transaction_id: Optional[uuid.UUID] = None,
    invoice_id: Optional[uuid.UUID] = None,
    vat_return_id: Optional[uuid.UUID] = None,
    reason: Optional[str] = None,
) -> Callable:
    """Return a FastAPI dependency that gates write operations behind approval.

    Auto-approves amounts below £500.  For amounts >= £500, creates an
    approval request and returns HTTP 202 with the approval details
    (the client must then wait for approval before the operation completes).

    The amount is NOT a parameter.  The dependency loads the record named by
    exactly one of ``transaction_id``, ``invoice_id`` or ``vat_return_id``
    and reads its amount in pence from the database (see
    :func:`_server_amount`).  The previous signature took
    ``amount_pence: int`` first, which is precisely the shape that lets a
    route write ``require_approval(payload.total_amount, ...)`` — the client
    then chooses the number the £500 test is applied to.  The signature now
    has no way to accept money at all, so that mistake is not expressible.

    Supplying none (or several) of the ids is a route-definition mistake and
    raises ``ValueError`` when the dependency is built.

    Usage: the factory needs the path id, so build the checker inside a
    sub-dependency rather than in the route signature (where the path
    parameter does not exist yet at definition time)::

        async def approved_transaction(
            transaction_id: uuid.UUID,
            current_user: User = Depends(get_current_user),
            db: AsyncSession = Depends(get_db),
        ) -> None:
            checker = require_approval(
                transaction_id=transaction_id,
                reason="Posting a large transaction",
            )
            await checker(current_user=current_user, db=db)

        @router.post("/transactions/{transaction_id}/approve")
        async def approve_transaction(
            transaction_id: uuid.UUID,
            _approved: None = Depends(approved_transaction),
        ):
            # Reaches here only for amounts < £500 (auto-approved)
            ...

    Args:
        transaction_id: The referenced transaction, when that is the record.
        invoice_id: The referenced invoice, when that is the record.
        vat_return_id: The referenced VAT return, when that is the record.
        reason: Optional human-readable reason for the approval request.

    Returns:
        A FastAPI dependency.  If the amount is < £500 the dependency
        resolves to ``None`` (pass-through).  Otherwise it raises an
        ``HTTPException(202)`` with the pending approval request details.
    """
    references = [
        reference
        for reference in (transaction_id, invoice_id, vat_return_id)
        if reference is not None
    ]
    if len(references) != 1:
        raise ValueError(
            "require_approval needs exactly one record reference "
            "(transaction_id, invoice_id or vat_return_id) to load the "
            "amount from; it does not accept an amount argument"
        )

    async def approval_checker(
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> None:
        amount_pence, _kind = await _server_amount(
            db, transaction_id, invoice_id, vat_return_id
        )

        # Auto-approve: amount below threshold → proceed
        if amount_pence < THRESHOLD_AUTO:
            return

        # Create an approval request and halt with 202
        data = ApprovalCreate(
            transaction_id=transaction_id,
            invoice_id=invoice_id,
            vat_return_id=vat_return_id,
            threshold_amount=amount_pence,
            reason=reason or f"Approval required for amount: {amount_pence}p",
        )
        try:
            approval = await ApprovalService.create_request(
                db,
                data,
                current_user.id,
            )
        except ApprovalServiceError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            )

        raise HTTPException(
            status_code=status.HTTP_202_ACCEPTED,
            detail={
                "message": "Approval required",
                "approval_id": str(approval.id),
                "status": approval.status,
                "current_level": approval.current_level,
                "total_levels": approval.total_levels,
            },
        )

    return approval_checker
