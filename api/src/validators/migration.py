"""Pydantic inputs for the Mode A cutover — Contract F-MA-01.

``MigrationBatchCreate`` opens a cutover and names its equity clearing
account.  ``OpeningItemCreate`` is one open AR/AP/bank fact: the structural
requirements are enforced here (so a route gets a 422 before the service is
reached), while the batch-dependent rules — tax-basis inheritance, the FX
rate and account resolution — live in ``OpeningItemService``.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from src.models.migration import AR_AP_KINDS, BANK_KINDS, VALID_TAX_BASES
from src.validators.report import TrialBalanceReport


class TaxBasis(StrEnum):
    """How the entity's tax is recognised — mirrors the DB check constraint."""

    accrual = "accrual"
    cash = "cash"


class OpeningItemKind(StrEnum):
    """The six opening-item kinds Mode A can carry across."""

    ar_invoice = "ar_invoice"
    ar_credit = "ar_credit"
    ap_bill = "ap_bill"
    ap_credit = "ap_credit"
    bank_withdrawal = "bank_withdrawal"
    bank_deposit = "bank_deposit"


def _normalise_currency(value: str) -> str:
    """Upper-case and validate a three-letter ISO 4217 code."""
    code = (value or "").strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError("currency must be a three-letter ISO 4217 code")
    return code


def _clean_text(value: Optional[str]) -> Optional[str]:
    """Strip surrounding whitespace; treat a blank string as absent."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class MigrationBatchCreate(BaseModel):
    """Open one cutover batch for a single entity."""

    entity_id: uuid.UUID = Field(
        ...,
        description="The single accounting entity this batch belongs to",
    )
    source_platform: str = Field(
        ...,
        min_length=1,
        max_length=30,
        description="Source accounting platform (e.g. sage, xero)",
    )
    cutover_date: date = Field(
        ...,
        description="Date the opening balances are struck",
    )
    currency: str = Field(
        ...,
        min_length=3,
        max_length=3,
        description="Entity base currency for every opening journal",
    )
    clearing_account_code: str = Field(
        default="3200",
        min_length=1,
        max_length=10,
        description="COA code of the Equity clearing account",
    )
    idempotency_key: uuid.UUID = Field(
        ...,
        description="Client-generated UUID making batch creation safe to retry",
    )
    tax_basis: Optional[TaxBasis] = Field(
        default=None,
        description="accrual | cash; inherited by AR/AP items when not given",
    )
    manifest_hash: Optional[str] = Field(
        default=None,
        max_length=64,
        description="SHA-256 of the source manifest",
    )
    freeze_proof_hash: Optional[str] = Field(
        default=None,
        max_length=64,
        description="SHA-256 proving the source was frozen before extraction",
    )

    @field_validator("currency")
    @classmethod
    def _currency_is_upper(cls, value: str) -> str:
        return _normalise_currency(value)

    @field_validator("source_platform", "clearing_account_code")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("manifest_hash", "freeze_proof_hash")
    @classmethod
    def _strip_optional_hash(cls, value: Optional[str]) -> Optional[str]:
        return _clean_text(value)


class OpeningItemCreate(BaseModel):
    """One open sub-ledger item carried across a Mode A cutover."""

    kind: OpeningItemKind = Field(
        ...,
        description="ar_invoice | ar_credit | ap_bill | ap_credit | "
        "bank_withdrawal | bank_deposit",
    )
    source_system: str = Field(
        ...,
        min_length=1,
        max_length=30,
        description="Source ledger that supplied this item",
    )
    external_id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="The item's identifier in the source system",
    )
    entity_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Optional entity assertion; when supplied it must equal the "
            "batch's entity"
        ),
    )
    contact_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Customer or supplier; required for AR/AP kinds",
    )
    document_reference: Optional[str] = Field(
        default=None,
        max_length=64,
        description="The source invoice or bill number; required for AR/AP",
    )
    issue_date: date = Field(
        ...,
        description="Document / value date; also the journal effective date",
    )
    due_date: Optional[date] = Field(
        default=None,
        description="AR/AP due date (ageing key); required for AR/AP",
    )
    currency: str = Field(
        ...,
        min_length=3,
        max_length=3,
        description="ISO 4217 code of the source document",
    )
    exchange_rate: Optional[Decimal] = Field(
        default=None,
        description=(
            "Base minor per document minor as a decimal (GBP base, EUR "
            "document at £0.85/€ -> '0.85'). Required when currency differs "
            "from the batch's; absent or 1 when it is the same"
        ),
    )
    amount_minor: int = Field(
        ...,
        gt=0,
        description="Gross document amount in document currency (pence)",
    )
    tax_code: Optional[str] = Field(
        default=None,
        max_length=32,
        description="Source tax code; recorded, never posted. Required for AR/AP",
    )
    tax_amount_minor: Optional[int] = Field(
        default=None,
        ge=0,
        description="VAT included in the gross (pence); required for AR/AP",
    )
    tax_basis: Optional[TaxBasis] = Field(
        default=None,
        description="accrual | cash; inherited from the batch for AR/AP",
    )
    bank_account_code: Optional[str] = Field(
        default=None,
        max_length=10,
        description="COA code of the bank account; required for bank kinds",
    )

    @field_validator("currency")
    @classmethod
    def _currency_is_upper(cls, value: str) -> str:
        return _normalise_currency(value)

    @field_validator("source_system", "external_id")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("document_reference", "tax_code", "bank_account_code")
    @classmethod
    def _strip_optional_code(cls, value: Optional[str]) -> Optional[str]:
        return _clean_text(value)

    @field_validator("tax_basis")
    @classmethod
    def _tax_basis_is_known(
        cls, value: Optional[TaxBasis]
    ) -> Optional[TaxBasis]:
        if value is not None and str(value) not in VALID_TAX_BASES:
            raise ValueError("tax_basis must be 'accrual' or 'cash'")
        return value

    @model_validator(mode="after")
    def _kind_requirements(self) -> "OpeningItemCreate":
        """Enforce the structural fields each kind cannot post without.

        The batch-dependent half — tax_basis inheritance and the exchange
        rate — is validated by :class:`OpeningItemService`, which can see
        the batch.
        """
        if self.kind in AR_AP_KINDS:
            if self.contact_id is None:
                raise ValueError("AR/AP opening items require contact_id")
            if not self.document_reference:
                raise ValueError(
                    "AR/AP opening items require document_reference"
                )
            if self.due_date is None:
                raise ValueError("AR/AP opening items require due_date")
            if not self.tax_code:
                raise ValueError("AR/AP opening items require tax_code")
            if self.tax_amount_minor is None:
                raise ValueError(
                    "AR/AP opening items require tax_amount_minor (0 allowed)"
                )
        elif self.kind in BANK_KINDS:
            if not self.bank_account_code:
                raise ValueError(
                    "bank opening items require bank_account_code"
                )
        return self


class MigrationVerifyReport(BaseModel):
    """Proof that a cutover's own postings reproduce its opening position.

    Contract F-MA-02. Every amount is integer pence. The two parities compare
    a control-account balance built from the batch's **posted** journals with
    the open items that claim the same balance; both must be zero, as must
    the clearing account and — when statement balances were supplied — the
    bank identity. ``target_tb`` is the entity's full trial balance as at the
    batch's cutover date, so the verifier can see the target book itself.

    ``bank_book_balance`` / ``bank_uncleared_net`` / ``bank_identity`` are
    ``None`` when no statement balances were supplied and the bank is then
    not part of ``ok``.
    """

    batch_id: uuid.UUID = Field(description="The cutover batch being verified")
    entity_id: uuid.UUID = Field(description="The batch's single entity")
    as_of_date: date = Field(description="The batch's cutover date")
    target_tb: TrialBalanceReport = Field(
        description="The entity's trial balance from 1900-01-01 to the cutover"
    )
    ar_control_balance: int = Field(
        description="Debit − credit on 1100 across the batch's posted journals"
    )
    ar_opening_net: int = Field(
        description="Open ar_invoice outstanding − open ar_credit outstanding"
    )
    ar_parity: int = Field(
        description="ar_control_balance − ar_opening_net; must be 0"
    )
    ap_control_balance: int = Field(
        description="Credit − debit on 2000 across the batch's posted journals"
    )
    ap_opening_net: int = Field(
        description="Open ap_bill outstanding − open ap_credit outstanding"
    )
    ap_parity: int = Field(
        description="ap_control_balance − ap_opening_net; must be 0"
    )
    clearing_balance: int = Field(
        description="Debit − credit on the batch's clearing account; must be 0"
    )
    bank_book_balance: Optional[int] = Field(
        default=None,
        description=(
            "Sum of debit − credit on the supplied bank codes across the "
            "batch's posted journals; None when no statements were supplied"
        ),
    )
    bank_uncleared_net: Optional[int] = Field(
        default=None,
        description=(
            "Sum of bank_deposit − bank_withdrawal outstanding on the "
            "supplied codes"
        ),
    )
    bank_identity: Optional[int] = Field(
        default=None,
        description=(
            "Sum of book − (statement + deposits − withdrawals) over the "
            "supplied codes; must be 0"
        ),
    )
    variance: int = Field(
        description="Sum of the absolute residuals; 0 means the cutover verifies"
    )
    ok: bool = Field(description="True when variance is 0")
