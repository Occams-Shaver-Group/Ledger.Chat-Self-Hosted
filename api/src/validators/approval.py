"""Pydantic schemas for Approval Request/Step request/response validation."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field, model_validator


# ---------------------------------------------------------------------------
# ApprovalCreate
# ---------------------------------------------------------------------------

class ApprovalCreate(BaseModel):
    """Schema for creating a new approval request."""

    transaction_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Transaction to approve (optional)",
    )
    invoice_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Invoice to approve (optional)",
    )
    vat_return_id: Optional[uuid.UUID] = Field(
        default=None,
        description="VAT return to approve (optional)",
    )
    threshold_amount: int = Field(
        ...,
        ge=0,
        description="Monetary threshold amount in pence",
    )
    reason: Optional[str] = Field(
        default=None,
        description="Optional reason for the approval request",
    )

    @model_validator(mode="after")
    def at_most_one_entity(self) -> "ApprovalCreate":
        """A request names ONE row, or none (the direct-request exception).

        The amount and the module permission are read from the named entity;
        naming two would let one of them supply the amount while the other is
        the workflow the approval is later matched against. Zero is allowed:
        a direct request has no row to read, which is the explicit policy
        exception in ``ApprovalService.create_request``.
        """
        named = [
            ident
            for ident in (
                self.transaction_id,
                self.invoice_id,
                self.vat_return_id,
            )
            if ident is not None
        ]
        if len(named) > 1:
            raise ValueError(
                "an approval request may reference at most one of "
                "transaction_id, invoice_id, vat_return_id"
            )
        return self


# ---------------------------------------------------------------------------
# ApprovalStepResponse
# ---------------------------------------------------------------------------

class ApprovalStepResponse(BaseModel):
    """Schema for approval step responses."""

    id: uuid.UUID
    approval_request_id: uuid.UUID
    approver_id: Optional[uuid.UUID] = None
    level: int
    status: str
    comment: Optional[str] = None
    decided_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# ApprovalResponse
# ---------------------------------------------------------------------------

class ApprovalResponse(BaseModel):
    """Schema for approval request responses including steps."""

    id: uuid.UUID
    transaction_id: Optional[uuid.UUID] = None
    invoice_id: Optional[uuid.UUID] = None
    vat_return_id: Optional[uuid.UUID] = None
    status: str
    requested_by: uuid.UUID
    current_level: int
    total_levels: int
    reason: Optional[str] = None
    threshold_amount: Optional[int] = None
    approval_mode: str = "single"
    solo_approver: bool = False
    steps: list[ApprovalStepResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# ApprovalListResponse
# ---------------------------------------------------------------------------

class ApprovalListResponse(BaseModel):
    """Wrapper for listing multiple approval requests."""

    approvals: list[ApprovalResponse]
    total: int


# ---------------------------------------------------------------------------
# ApprovalAction
# ---------------------------------------------------------------------------

class ApprovalAction(BaseModel):
    """Schema for approving or rejecting an approval step."""

    comment: Optional[str] = Field(
        default=None,
        description="Optional comment for approve/reject action",
    )


# ---------------------------------------------------------------------------
# ApprovalSettings — the account's policy
# ---------------------------------------------------------------------------

class ApprovalSettingsUpdate(BaseModel):
    """Change the approval policy. Only an owner/admin may.

    Both fields are optional so a caller can flip one knob without restating
    the other.
    """

    dual_approval_enabled: Optional[bool] = Field(
        default=None,
        description=(
            "Off = single-user auth: every request needs one decision. "
            "On = an amount at or above the threshold needs the tiered "
            "number of levels, capped by how many approvers exist."
        ),
    )
    dual_approval_threshold_pence: Optional[int] = Field(
        default=None,
        ge=1,
        le=100_000_000,
        description="Amount in pence at which dual approval starts applying",
    )


class ApprovalSettingsResponse(BaseModel):
    """The policy, plus what it means in practice for this account."""

    dual_approval_enabled: bool
    dual_approval_threshold_pence: int
    updated_at: Optional[datetime] = None
    updated_by: Optional[uuid.UUID] = None
    #: Distinct users who could decide a level today (requester excluded).
    available_approvers: int = 0
    #: The most levels any request can require right now.
    effective_max_levels: int = 1

    model_config = {"from_attributes": True}
