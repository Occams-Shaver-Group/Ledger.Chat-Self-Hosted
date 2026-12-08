"""Pydantic schemas for Transaction, Posting, and VATLine request/response validation."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field, model_validator

#: A journal entry is not a bulk-import format, but a migration's opening
#: trial balance is one balanced entry with a leg per account (a 502-leg
#: opening TB is a real customer shape), and an invoice adds at most 200
#: lines plus VAT/debtor/creditor legs.  The cap is a complexity bound, not a
#: business limit: 2,000 leaves room for every legitimate entry while still
#: refusing a request that would instantiate and sum an arbitrary number of
#: PostingCreate objects (payload/complexity DoS).
MAX_POSTINGS_PER_TRANSACTION = 2000


# ---------------------------------------------------------------------------
# PostingCreate
# ---------------------------------------------------------------------------

class PostingCreate(BaseModel):
    """Schema for creating a single posting line within a transaction."""

    account_id: uuid.UUID = Field(
        ...,
        description="Chart of Accounts account UUID",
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
        max_length=MAX_POSTINGS_PER_TRANSACTION,
        description=(
            "At least 2 posting lines (double-entry) and at most "
            f"{MAX_POSTINGS_PER_TRANSACTION}"
        ),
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

    @model_validator(mode="after")
    def exchange_rate_is_a_usable_decimal(self) -> "TransactionCreate":
        """Refuse an unusable FX rate at the schema boundary (CWE-20).

        ``exchange_rate`` is a decimal string, and the ledger translates money
        with it. A negative, zero, NaN/Infinity, over-precise or plainly
        non-numeric value must never enter the model: ``Decimal('NaN')`` and
        ``Decimal('Infinity')`` are constructible, and a negative rate would
        flip the sign of every translated leg.

        This delegates to :func:`src.services.fx.parse_rate_e8` — the ONE
        parser the posting path itself uses — so the schema and the ledger can
        never disagree about what a valid rate is (a second, drifting regex
        would be worse than none). ``None`` stays valid: it means the
        document is in the entity's own currency.

        Imported here, not at module level: ``src.services.__init__`` imports
        the services, which import this module — a top-level import would be
        circular.
        """
        if self.exchange_rate is None:
            return self
        from src.services.fx import FxRateError, parse_rate_e8

        try:
            parse_rate_e8(self.exchange_rate)
        except FxRateError as exc:
            raise ValueError(exc.message) from None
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
