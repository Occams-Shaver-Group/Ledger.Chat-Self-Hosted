"""Pydantic inputs for the Mode A cutover — Contracts F-MA-01 and F-MA-03.

``MigrationBatchCreate`` opens a cutover and names its equity clearing
account.  ``OpeningItemCreate`` is one open AR/AP/bank fact: the structural
requirements are enforced here (so a route gets a 422 before the service is
reached), while the batch-dependent rules — tax-basis inheritance, the FX
rate and account resolution — live in ``OpeningItemService``.

``MigrationCommitRequest`` is the whole cutover payload (opening TB, opening
items, future-dated schedules, approval and freeze proof) committed as one
atomic batch; ``MigrationRollbackRequest`` asks for that batch's reversal.
Everything structural — a balanced journal, 64-character lowercase hashes,
a non-empty approval — is refused here; the rules that need the batch row
(the cutover-date comparisons, the control-account ban, account resolution)
live in ``MigrationBatchService``.
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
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


class OpeningItemSettleRequest(BaseModel):
    """A receipt or payment clearing an opening AR/AP item.

    ``amount_minor`` is in the entity's BASE currency (pence) because the
    item's ``outstanding_minor`` is base: there is no document currency to
    translate here and no FX rate is accepted or invented.  A foreign cash
    movement is the ordinary FX posting path's concern; this request settles
    the base balance the cutover posted.

    ``idempotency_key`` is the client's UUID for this settlement.  Replaying
    it returns the settlement already recorded and never posts or decrements
    a second time; reusing it with a different payload is refused.
    """

    bank_account_id: uuid.UUID = Field(
        ...,
        description="COA account id of the active bank account the cash moved through",
    )
    amount_minor: int = Field(
        ...,
        gt=0,
        description="Base-currency cash settled by this journal (pence)",
    )
    settled_on: date = Field(
        ...,
        description="Date the cash moved (the settlement date)",
    )
    idempotency_key: uuid.UUID = Field(
        ...,
        description="Client-generated UUID making the settlement safe to retry",
    )
    reference: Optional[str] = Field(
        default=None,
        max_length=64,
        description=(
            "Optional payment/receipt reference; defaults to the item's "
            "document reference on the journal"
        ),
    )

    @field_validator("reference")
    @classmethod
    def _strip_optional_reference(cls, value: Optional[str]) -> Optional[str]:
        return _clean_text(value)


class OpeningItemSettlementResult(BaseModel):
    """The recorded settlement and the item's position after it."""

    id: uuid.UUID
    entity_id: uuid.UUID
    opening_item_id: uuid.UUID
    transaction_id: uuid.UUID
    amount_minor: int
    settled_on: date
    outstanding_minor: int = Field(
        description="The opening item's remaining base balance (pence)"
    )
    status: str = Field(description="The opening item's status after settlement")
    created_by: Optional[uuid.UUID] = None
    created_at: datetime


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


# ---------------------------------------------------------------------------
# F-MA-03 — atomic commit, rollback and the clearing lock
# ---------------------------------------------------------------------------

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _normalise_hex64(value: Optional[str], field_name: str) -> Optional[str]:
    """Return a stripped 64-char lowercase SHA-256, or refuse it."""
    if value is None:
        return None
    cleaned = value.strip()
    if not _HEX64.fullmatch(cleaned):
        raise ValueError(
            f"{field_name} must be 64 lowercase hexadecimal characters"
        )
    return cleaned


def _require_balanced(postings: list["CutoverPostingInput"]) -> None:
    """Refuse a journal whose debits and credits are not equal and non-zero."""
    total_debits = sum(posting.debit_amount for posting in postings)
    total_credits = sum(posting.credit_amount for posting in postings)
    if total_debits != total_credits:
        raise ValueError(
            f"journal unbalanced: debits {total_debits} != credits "
            f"{total_credits}"
        )
    if total_debits == 0:
        raise ValueError("journal must carry at least one positive amount")


class ApprovalInput(BaseModel):
    """A named approval of one cutover batch.

    The hash is evidence — 64 lowercase hex — not the payload; the batch
    stores it so a verifier can compare it with the artefact it approved.
    """

    name: str = Field(..., min_length=1, max_length=255)
    at: Optional[datetime] = Field(
        default=None,
        description="When the approval was given; defaults to commit time",
    )
    scope: str = Field(
        ...,
        min_length=1,
        description="What the approval covers, e.g. 'entity + batch hash'",
    )
    hash: str = Field(
        ...,
        min_length=64,
        max_length=64,
        description="SHA-256 of the approval evidence (64 lowercase hex)",
    )
    approver_user_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "The authenticated user who gave the approval. Required, and "
            "must differ from the committer, whenever the commit has an "
            "actor: a cutover is a four-eyes control."
        ),
    )

    @field_validator("name", "scope")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("hash")
    @classmethod
    def _hash_is_lowercase_hex(cls, value: str) -> str:
        cleaned = _normalise_hex64(value, "hash")
        if cleaned is None:  # a required field cannot be absent here
            raise ValueError("hash must not be blank")
        return cleaned

    @field_validator("at")
    @classmethod
    def _at_is_aware(cls, value: Optional[datetime]) -> Optional[datetime]:
        """A naive timestamp is UTC; a timestamptz column never guesses."""
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class CutoverPostingInput(BaseModel):
    """One leg of the opening TB or a future-dated schedule journal."""

    account_code: str = Field(..., min_length=1, max_length=10)
    debit_amount: int = Field(default=0, ge=0)
    credit_amount: int = Field(default=0, ge=0)
    description: Optional[str] = Field(default=None, max_length=500)

    @field_validator("account_code")
    @classmethod
    def _strip_account_code(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("account_code must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _exactly_one_positive(self) -> "CutoverPostingInput":
        if (self.debit_amount > 0) == (self.credit_amount > 0):
            raise ValueError(
                "each posting must have exactly one of debit_amount or "
                "credit_amount greater than zero"
            )
        return self


class OpeningTBInput(BaseModel):
    """The opening trial balance posted at the cutover date."""

    description: str = Field(..., min_length=1, max_length=500)
    effective_date: date = Field(
        ..., description="Must equal the batch's cutover date"
    )
    postings: list[CutoverPostingInput] = Field(..., min_length=2)

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("description must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _balanced(self) -> "OpeningTBInput":
        _require_balanced(self.postings)
        return self


class CutoverScheduleInput(BaseModel):
    """One future-dated journal committed with the batch."""

    description: str = Field(..., min_length=1, max_length=500)
    effective_date: date = Field(
        ..., description="Must be after the batch's cutover date"
    )
    postings: list[CutoverPostingInput] = Field(..., min_length=2)

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("description must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _balanced(self) -> "CutoverScheduleInput":
        _require_balanced(self.postings)
        return self


class MigrationValidateTBInput(BaseModel):
    """The opening TB as a validation call receives it.

    Deliberately no balance check here: ``migration.validate`` is the dry run
    that must answer ``valid: false`` with the balance error, not refuse the
    payload at the schema boundary. Every posting is still structurally one
    debit or one credit.
    """

    description: str = Field(..., min_length=1, max_length=500)
    effective_date: date = Field(
        ..., description="Must equal the batch's cutover date"
    )
    postings: list[CutoverPostingInput] = Field(..., min_length=1)

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("description must not be blank")
        return cleaned


class MigrationValidateScheduleInput(BaseModel):
    """One future-dated schedule as a validation call receives it.

    Like the TB, it is checked by the service so an unbalanced schedule is a
    reported error rather than a schema refusal.
    """

    description: str = Field(..., min_length=1, max_length=500)
    effective_date: date = Field(
        ..., description="Must be after the batch's cutover date"
    )
    postings: list[CutoverPostingInput] = Field(..., min_length=1)

    @field_validator("description")
    @classmethod
    def _strip_description(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("description must not be blank")
        return cleaned


class MigrationValidateRequest(BaseModel):
    """The financial dry run for a staged batch (Contract F-MA-04).

    It carries what a commit would carry minus the approval and freeze proof:
    validation proves the payload's arithmetic, dates, accounts and opening
    item rules without posting or requiring the human controls.
    """

    opening_tb: MigrationValidateTBInput
    opening_items: list[OpeningItemCreate] = Field(default_factory=list)
    schedules: list[MigrationValidateScheduleInput] = Field(
        default_factory=list
    )


class MigrationCommitRequest(BaseModel):
    """The complete Mode A cutover: TB, opening items, schedules and proof.

    ``approval`` and ``freeze_proof_hash`` stay optional at the schema level
    so the service can answer a stable typed 422 for their absence; a route
    request without them is refused either way.
    """

    opening_tb: OpeningTBInput
    opening_items: list[OpeningItemCreate] = Field(default_factory=list)
    schedules: list[CutoverScheduleInput] = Field(default_factory=list)
    approval: Optional[ApprovalInput] = Field(
        default=None,
        description="The named approval that covers this batch",
    )
    freeze_proof_hash: Optional[str] = Field(
        default=None,
        description="SHA-256 proving the source was frozen (64 lowercase hex)",
    )
    statement_balances: Optional[dict[str, int]] = Field(
        default=None,
        description=(
            "Optional bank statement balances keyed by COA code, for the "
            "bank-identity probe of the verify report"
        ),
    )

    @field_validator("freeze_proof_hash")
    @classmethod
    def _freeze_hash_is_lowercase_hex(
        cls, value: Optional[str]
    ) -> Optional[str]:
        return _normalise_hex64(value, "freeze_proof_hash")

    @field_validator("statement_balances")
    @classmethod
    def _balance_codes_are_clean(
        cls, value: Optional[dict[str, int]]
    ) -> Optional[dict[str, int]]:
        if value is None:
            return None
        cleaned: dict[str, int] = {}
        for code, amount in value.items():
            key = (code or "").strip()
            if not key:
                raise ValueError("statement_balances keys must not be blank")
            cleaned[key] = int(amount)
        return cleaned


class MigrationApprovalRequest(BaseModel):
    """A second user's authenticated approval of a staged batch.

    The approval is recorded on the batch row by the service; the committer
    then presents the batch id, not a self-asserted approver id. The
    ``payload_hash`` is the digest of the exact numbers the approver saw; it
    is stored and compared again at commit.
    """

    scope: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="What the approver reviewed (batch, cutover date, source)",
    )
    payload_hash: str = Field(
        ...,
        max_length=64,
        description=(
            "SHA-256 of the exact cutover payload the approver signed "
            "(64 lowercase hex)"
        ),
    )

    @field_validator("scope")
    @classmethod
    def _strip_scope(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("scope must not be blank")
        return cleaned

    @field_validator("payload_hash")
    @classmethod
    def _payload_hash_is_hex64(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", cleaned):
            raise ValueError(
                "payload_hash must be 64 lowercase hexadecimal characters"
            )
        return cleaned


class MigrationPayloadDigest(BaseModel):
    """The digest an approver signs for one exact commit payload."""

    batch_id: uuid.UUID
    payload_hash: str


class MigrationApprovalResult(BaseModel):
    """The recorded four-eyes approval."""

    batch_id: uuid.UUID
    approver_user_id: uuid.UUID
    approver_name: str
    scope: str
    approved_at: datetime
    payload_hash: Optional[str] = None


class MigrationRollbackRequest(BaseModel):
    """Ask for a posted batch to be reversed and its items voided."""

    reason: str = Field(..., min_length=1, max_length=1000)
    approval: Optional[ApprovalInput] = Field(
        default=None,
        description="Optional approval of the rollback itself",
    )

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned


class MigrationCommitResult(BaseModel):
    """The typed answer to a batch commit or rollback.

    ``counts`` is the batch's recorded shape (tb_lines, ar_items, ap_items,
    bank_items, schedules); ``verify`` is the F-MA-02 proof recomputed over
    the batch's own journals after the operation.
    """

    batch_id: uuid.UUID
    status: str
    counts: dict[str, int] = Field(default_factory=dict)
    verify: MigrationVerifyReport


# ---------------------------------------------------------------------------
# Contract F1 — CMIF import staging and the migration_mode switch
# ---------------------------------------------------------------------------


class CMIFImportResponse(BaseModel):
    """The staged CMIF import summary returned by the import routes."""

    import_id: uuid.UUID
    status: str
    entity_id: uuid.UUID
    source_platform: str
    cutover_date: date
    currency: str
    bundle_sha256: str
    manifest_hash: Optional[str] = None
    freeze_proof_hash: Optional[str] = None
    counts: dict = Field(default_factory=dict)
    reused: bool = False


class MigrationModeRequest(BaseModel):
    """Enable or disable the entity's cutover ``migration_mode`` switch."""

    enabled: bool = Field(
        ...,
        description="True to bypass posting gates during a cutover",
    )
    reason: Optional[str] = Field(
        default=None,
        max_length=1000,
        description="Optional reason recorded in the change log",
    )

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class MigrationModeResponse(BaseModel):
    """The entity's migration_mode state after a toggle request."""

    entity_id: uuid.UUID
    migration_mode: bool
    changed: bool


class MigrationModeStatusResponse(BaseModel):
    """The entity's current migration_mode state."""

    entity_id: uuid.UUID
    migration_mode: bool
