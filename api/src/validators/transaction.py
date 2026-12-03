"""Pydantic schemas for Transaction, Posting, and VATLine request/response validation."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field, model_validator


#: Formance's asset grammar: an asset code and its decimal precision
#: (``GBP/2``, ``JPY/0``, ``BTC/8``). The precision is what makes a leg's
#: minor units exact — one asset per leg is what lets a journal convert.
ASSET_PATTERN = r"^[A-Z][A-Z0-9]{1,11}/[0-9]$"


# ---------------------------------------------------------------------------
# PostingCreate
# ---------------------------------------------------------------------------

class PostingCreate(BaseModel):
    """Schema for creating a single posting line within a transaction."""

    account_id: uuid.UUID = Field(
        ...,
        description="Chart of Accounts account UUID",
    )
    asset: Optional[str] = Field(
        default=None,
        pattern=ASSET_PATTERN,
        description=(
            "The leg's own Formance asset as '<CODE>/<precision>' "
            "(GBP/2, JPY/0, BTC/8). NULL derives '<currency>/2' from the "
            "transaction. One account may not hold two assets in one entry."
        ),
    )
    debit_amount: int = Field(
        default=0,
        ge=0,
        description="Debit amount in pence (must be >= 0)",
    )
    credit_amount: int = Field(
        default=0,
        ge=0,
        description="Credit amount in pence (must be >= 0)",
    )
    description: Optional[str] = Field(
        default=None,
        description="Line-level narrative",
    )

    @model_validator(mode="after")
    def exactly_one_positive(self) -> "PostingCreate":
        """Ensure exactly one of debit_amount or credit_amount is > 0."""
        debit_positive = self.debit_amount > 0
        credit_positive = self.credit_amount > 0
        if debit_positive == credit_positive:
            raise ValueError(
                "Each posting must have exactly one of debit_amount or credit_amount > 0"
            )
        return self


# ---------------------------------------------------------------------------
# TransactionCreate
# ---------------------------------------------------------------------------

class TransactionCreate(BaseModel):
    """Schema for creating a new journal entry transaction (draft)."""

    description: str = Field(
        ...,
        min_length=1,
        description="Human-readable transaction description",
    )
    contact_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Optional contact reference (Module 6)",
    )
    currency: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=3,
        description=(
            "ISO 4217 code; omitted inherits the entity's currency. A code "
            "that differs from the entity's is a foreign document: it needs "
            "''exchange_rate'' and posts in the entity's base currency "
            "(F64-3)"
        ),
    )
    exchange_rate: Optional[str] = Field(
        default=None,
        max_length=40,
        description=(
            "F64-3: base minor units per document minor unit as a decimal "
            "(GBP base, EUR document at £0.85/€ -> ''0.85''). Required when "
            "''currency'' differs from the entity's; never defaulted"
        ),
    )
    effective_date: Optional[date] = Field(
        default=None,
        description="Business date for this transaction",
    )
    postings: list[PostingCreate] = Field(
        ...,
        min_length=2,
        description="At least 2 posting lines (double-entry)",
    )
    idempotency_key: uuid.UUID = Field(
        ...,
        description="Client-generated UUID to prevent duplicate transactions",
    )
    counterparty_required: bool = Field(
        default=False,
        description=(
            "Captured as a purchase or sale that named no counterparty; it "
            "cannot post until one is recorded (F46)"
        ),
    )
    document_reference: Optional[str] = Field(
        default=None,
        max_length=64,
        description=(
            "The supplier's own invoice number as extracted (F48); NULL "
            "when no number was read. Not the JE reference."
        ),
    )
    mirror_hub_account_code: Optional[str] = Field(
        default=None,
        max_length=10,
        description=(
            "F3: the account code the money actually moved through (a "
            "marketplace payout's settlement account). The Formance mirror "
            "then emits one posting per other leg against it, so the ledger "
            "narrates the entry. Omitted: the historical greedy pairing."
        ),
    )

    @model_validator(mode="after")
    def balanced_transaction(self) -> "TransactionCreate":
        """Validate sum-to-zero: total debits must equal total credits and > 0."""
        total_debits = sum(p.debit_amount for p in self.postings)
        total_credits = sum(p.credit_amount for p in self.postings)

        if total_debits == 0 and total_credits == 0:
            raise ValueError("Transaction must have at least one positive amount")

        if total_debits != total_credits:
            raise ValueError(
                f"Transaction is unbalanced: total debits {total_debits} != "
                f"total credits {total_credits} (in pence)"
            )

        return self


# ---------------------------------------------------------------------------
# PostingResponse
# ---------------------------------------------------------------------------

class PostingResponse(BaseModel):
    """Schema for posting responses including account details."""

    id: uuid.UUID
    transaction_id: uuid.UUID
    account_id: uuid.UUID
    account_code: Optional[str] = None
    account_name: Optional[str] = None
    asset: Optional[str] = None
    debit_amount: int
    credit_amount: int
    description: Optional[str] = None
    vat_lines: list["VATLineResponse"] = Field(default_factory=list)
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# VATLineResponse
# ---------------------------------------------------------------------------

class VATLineResponse(BaseModel):
    """Schema for VAT line responses."""

    id: uuid.UUID
    posting_id: uuid.UUID
    vat_rate: str
    vat_amount: int
    net_amount: int
    vat_type: str

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# TransactionResponse
# ---------------------------------------------------------------------------

class TransactionResponse(BaseModel):
    """Schema for transaction responses including all postings."""

    id: uuid.UUID
    reference: Optional[str] = None
    description: Optional[str] = None
    contact_id: Optional[uuid.UUID] = None
    total_amount: Optional[int] = None
    currency: str
    status: str
    effective_date: Optional[date] = None
    idempotency_key: Optional[uuid.UUID] = None
    recorded_at: Optional[datetime] = None
    postings: list[PostingResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# TransactionListResponse
# ---------------------------------------------------------------------------

class TransactionListResponse(BaseModel):
    """Wrapper for listing multiple transactions."""

    transactions: list[TransactionResponse]
    total: int


# ---------------------------------------------------------------------------
# BillSettle / BillSettlementResponse (F64-3b-2)
# ---------------------------------------------------------------------------

class BillSettle(BaseModel):
    """F64-3b-2 — settle a foreign supplier bill with the cash the bank paid."""

    settled_on: date = Field(
        ...,
        description="Date the cash moved (the settlement date)",
    )
    amount_base: int = Field(
        ...,
        gt=0,
        description=(
            "Base minor units actually paid — the bank's fact, not a rate "
            "applied to the document"
        ),
    )
    bank_account_code: str = Field(
        ...,
        min_length=1,
        description="COA code of the bank account the cash left",
    )


class BillSettlementResponse(BaseModel):
    """The stored allocation and its realised exchange difference."""

    id: uuid.UUID
    bill_transaction_id: uuid.UUID
    payment_transaction_id: uuid.UUID
    amount_base: int
    ap_base: int
    fx_difference: int
    settled_on: date

    model_config = {"from_attributes": True}
