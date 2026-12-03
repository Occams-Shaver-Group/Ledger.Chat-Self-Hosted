"""Pydantic models for Invoice request/response validation — Module 6."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

VatRate = str  # a LABEL: "20%", "8.25%", "0%", "exempt" — never basis points


class InvoiceLineCreate(BaseModel):
    """Schema for creating an invoice line item."""

    description: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Line item description",
        examples=["Website design - 10 hours @ £85/hr"],
    )
    quantity: int = Field(
        default=1,
        gt=0,
        description="Quantity (whole units)",
    )
    unit_price: int = Field(
        ...,
        ge=0,
        description="Unit price in pence",
        examples=[8500],
    )
    vat_rate: Optional[str] = Field(
        default=None,
        pattern=r"^(\d+(\.\d{1,2})?%|exempt)$",
        description=(
            "Rate LABEL as printed: '20%', '8.25%', '0%', 'exempt'. Parsed "
            "server-side into basis points — the client never sends basis "
            "points. A 'vat' line must carry one; a 'sales_tax' line takes "
            "the jurisdiction row's own label when it carries none; a 'none' "
            "entity's line may leave it out."
        ),
        examples=["20%"],
    )
    tax_jurisdiction_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "F63-4 — for a 'sales_tax' entity, the ACTIVE US registration "
            "this line is taxed under. Its rate_bp and label are used; the "
            "client cannot name a rate the registration does not have."
        ),
    )
    tax_state: Optional[str] = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description=(
            "F63-4c — US state code (e.g. 'OH') naming the entity's ACTIVE "
            "sales-tax registration this line is taxed under. Exactly one of "
            "this and tax_jurisdiction_id. Only meaningful for a "
            "'sales_tax' entity; the state is normalised to upper case."
        ),
        examples=["OH"],
    )
    reverse_charge: bool = Field(
        default=False,
        description=(
            "F63-4 — VAT reverse charge: the recipient accounts for the tax. "
            "Legal only under a 'vat' entity and only at a 0 rate."
        ),
    )
    revenue_account_code: Optional[str] = Field(
        default=None,
        max_length=10,
        description=(
            "Revenue account this line credits (F57). Omitted/NULL posts the "
            "line to 4000."
        ),
        examples=["4000"],
    )
    inventory_item_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Point 6 — the stocked item this line sells. The cost of goods is "
            "computed from the item's weighted average when the draft is "
            "written and stored on the line; approval issues the stock. Only "
            "legal on a same-currency (base) invoice."
        ),
    )

    @field_validator("tax_state")
    @classmethod
    def _upper_state(cls, value: Optional[str]) -> Optional[str]:
        """'oh' and 'Oh' name the same state; the column stores 'OH'."""
        return value.upper() if value else None


class CreditNoteLineCreate(BaseModel):
    """One line of a credit note (point 7) — what is coming back.

    The point of naming ``invoice_line_id`` is that the caller must NOT have
    to restate the invoice: description, unit price, rate label, revenue
    account, tax treatment and stocked item are taken from that invoice line,
    and only the fields given here override them. A line with no
    ``invoice_line_id`` is a goodwill line: it posts revenue and VAT but
    returns no stock, so it still has to be priced.
    """

    invoice_line_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "The invoice line being returned. Its description, price, rate, "
            "revenue account and stocked item are inherited; only send a "
            "field to override one. Omitted = a goodwill line (value only)."
        ),
    )
    description: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Override for the printed line description",
    )
    quantity: int = Field(
        ...,
        gt=0,
        description="Whole units returned by this line",
    )
    unit_price: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Document minor units per unit; inherited from the invoice line "
            "when it is named, required on a goodwill line"
        ),
    )
    vat_rate: Optional[str] = Field(
        default=None,
        pattern=r"^(\d+(\.\d{1,2})?%|exempt)$",
        description=(
            "Rate LABEL overriding the invoice line's; omitted inherits it. "
            "Resolved by the same per-tax-system table the invoice uses."
        ),
    )
    revenue_account_code: Optional[str] = Field(
        default=None,
        max_length=10,
        description=(
            "Revenue account to debit; inherited from the invoice line when "
            "it is named, otherwise 4000"
        ),
    )


class CreditNoteLineResponse(BaseModel):
    """One returned line, as stored on the credit note."""

    id: uuid.UUID
    invoice_line_id: Optional[uuid.UUID] = None
    item_id: Optional[uuid.UUID] = None
    description: str
    quantity: int
    unit_price: int
    vat_rate: str
    net_pence: int
    vat_pence: int
    cost_pence: int

    model_config = {"from_attributes": True}


class InvoiceLineResponse(BaseModel):
    """Schema for invoice line responses."""

    id: uuid.UUID
    invoice_id: uuid.UUID
    description: str
    quantity: int
    unit_price: int
    vat_rate: str
    vat_amount: int
    line_total: int
    sort_order: int
    # F63-4 — the parsed rate, the nexus row, and the reverse-charge flag.
    vat_rate_bp: Optional[int] = None
    tax_jurisdiction_id: Optional[uuid.UUID] = None
    reverse_charge: bool = False
    # F63-4c — the state of the stored registration, when its row is loaded
    # (the contact_name pattern: absent, never a lazy load).
    tax_state: Optional[str] = None
    # F57 — the account this line credits; NULL falls back to 4000.
    revenue_account_code: Optional[str] = None
    # Point 6 — the stocked item and the cost of goods stored with the line.
    inventory_item_id: Optional[uuid.UUID] = None
    cost_pence: Optional[int] = None

    @field_validator("reverse_charge", mode="before")
    @classmethod
    def _absent_reverse_charge_is_false(cls, value: object) -> bool:
        """A row that has never been flushed carries None, not False.

        The column is NOT NULL DEFAULT false, so None here means "not
        reverse charged" — the same fact before the default is applied.
        """
        return bool(value)

    model_config = {"from_attributes": True}


class InvoiceCreate(BaseModel):
    """Schema for creating a draft invoice."""

    contact_id: uuid.UUID = Field(
        ...,
        description="UUID of the customer contact",
    )
    issue_date: date = Field(
        ...,
        description="Date the invoice was issued",
    )
    due_date: date = Field(
        ...,
        description="Date payment is due (must be >= issue_date)",
    )
    lines: list[InvoiceLineCreate] = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Invoice line items (at least 1 required)",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Optional invoice notes / payment instructions",
    )
    currency: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=3,
        description=(
            "ISO 4217 code; omitted inherits the entity's currency. A code "
            "that differs from the entity's is a foreign invoice: it needs "
            "'exchange_rate' and its journal posts in the entity's base "
            "currency (F64-3)"
        ),
    )
    exchange_rate: Optional[str] = Field(
        default=None,
        max_length=40,
        description=(
            "F64-3: base minor units per document minor unit as a decimal "
            "(GBP base, EUR invoice at £0.85/€ -> '0.85'). Required when "
            "'currency' differs from the entity's; never defaulted"
        ),
    )
    entity_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Entity this invoice books to (F57). Omitted: the single active "
            "entity, and 409 when several are active."
        ),
    )
    buyer_reference: Optional[str] = Field(
        default=None,
        max_length=100,
        description="BT-10 buyer reference (F64-2a); required for Factur-X",
    )
    payment_means_code: Optional[str] = Field(
        default=None,
        max_length=3,
        description="BT-81 payment means, UNTIDD 4461 (e.g. 30 credit transfer)",
    )
    vat_exemption_reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="BT-120 exemption reason; required when a line is exempt",
    )


class InvoiceUpdate(BaseModel):
    """Fields a DRAFT invoice may be corrected with (F58).

    Every field is optional but at least one must be sent. ``lines`` is
    replace-all: the list given becomes the invoice's lines, in order, with
    each line's VAT and total recomputed by the same helper the create path
    uses. ``notes`` is applied only when it is present in the request, so a
    PATCH of the dates cannot silently wipe the notes.
    """

    contact_id: Optional[uuid.UUID] = Field(
        default=None,
        description="UUID of the customer contact",
    )
    issue_date: Optional[date] = Field(
        default=None,
        description="Date the invoice was issued",
    )
    due_date: Optional[date] = Field(
        default=None,
        description="Date payment is due (must be >= issue_date)",
    )
    lines: Optional[list[InvoiceLineCreate]] = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Replacement line items (replace-all semantics)",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Optional invoice notes / payment instructions",
    )
    buyer_reference: Optional[str] = Field(
        default=None,
        max_length=100,
        description="BT-10 buyer reference (F64-2a)",
    )
    payment_means_code: Optional[str] = Field(
        default=None,
        max_length=3,
        description="BT-81 payment means, UNTIDD 4461",
    )
    vat_exemption_reason: Optional[str] = Field(
        default=None,
        max_length=500,
        description="BT-120 exemption reason",
    )
    exchange_rate: Optional[str] = Field(
        default=None,
        max_length=40,
        description=(
            "F64-3: correct a foreign invoice's rate (base minor per "
            "document minor). Only meaningful while the invoice is a draft "
            "with no journal; a same-currency invoice refuses a rate "
            "other than 1"
        ),
    )

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "InvoiceUpdate":
        """An empty PATCH is a client bug, not a no-op (422)."""
        if not self.model_fields_set:
            raise ValueError("at least one field must be provided")
        return self


class InvoiceSettle(BaseModel):
    """One receipt's allocation against an invoice (F64-3b, partial from P3).

    ``amount_document`` is what this receipt settles of the invoice's own
    total; ``amount_base`` is the cash the bank actually received. They are
    two facts, not one rate: a foreign invoice's cash can differ from the
    document portion by the realised exchange difference, and a same-currency
    invoice must state them equal because there is nothing to realise.
    """

    settled_on: date = Field(
        ...,
        description="Date the cash moved (the settlement date)",
    )
    amount_base: int = Field(
        ...,
        gt=0,
        description=(
            "Base minor units actually received — the bank's fact, not a "
            "rate applied to the document"
        ),
    )
    amount_document: int = Field(
        ...,
        gt=0,
        description=(
            "Document minor units this receipt settles; the sum over an "
            "invoice's settlements never exceeds its total"
        ),
    )
    bank_account_code: str = Field(
        ...,
        min_length=1,
        max_length=10,
        description="Entity COA code of the bank account credited",
    )


class InvoiceSettlementResponse(BaseModel):
    """The stored allocation and its realised exchange difference."""

    id: uuid.UUID
    invoice_id: uuid.UUID
    transaction_id: uuid.UUID
    amount_document: int
    amount_base: int
    ar_base: int
    fx_difference: int
    settled_on: date

    model_config = {"from_attributes": True}


class InvoiceSettlementsResponse(BaseModel):
    """Every receipt allocated to one invoice, with the remaining document.

    ``amount_document_outstanding`` is the invoice's total minus what the
    settlements cover — the figure a client shows as "still due", not a
    recomputation from the receipt dates.
    """

    invoice_id: uuid.UUID
    status: str
    amount_document_settled: int
    amount_document_outstanding: int
    amount_base_settled: int
    settlements: list[InvoiceSettlementResponse]


class InvoiceResponse(BaseModel):
    """Schema for invoice responses (all fields including computed totals)."""

    id: uuid.UUID
    reference: Optional[str] = None
    contact_id: uuid.UUID
    # F58 — the customer's name, so a client can name an invoice without
    # having cached its contacts (a chat hand-off used to show a blank one).
    contact_name: Optional[str] = None
    # F57 — the stored entity scope; None on legacy rows.
    entity_id: Optional[uuid.UUID] = None
    status: str
    issue_date: date
    due_date: date
    subtotal: int
    vat_total: int
    total: int
    currency: str
    # F64-3 — the stored rate (base minor per document minor × 1e8); None on
    # a same-currency invoice.
    exchange_rate_e8: Optional[int] = None
    notes: Optional[str] = None
    # F64-2a — the e-invoice fields, so a client can complete them.
    buyer_reference: Optional[str] = None
    payment_means_code: Optional[str] = None
    vat_exemption_reason: Optional[str] = None
    sent_at: Optional[datetime] = None
    viewed_at: Optional[datetime] = None
    paid_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    # F53 — the archived copy of the invoice as sent (None until sent).
    pdf_document_id: Optional[uuid.UUID] = None
    # F55 — the journal entry the invoice posts (None until approved) and its
    # own status, the truth of "approved": posted ⇔ approved.
    transaction_id: Optional[uuid.UUID] = None
    transaction_status: Optional[str] = None
    # F64-3b — the full settlement and its realised difference, when one
    # exists (loaded by the settle/get paths; None otherwise).
    settlement: Optional["InvoiceSettlementResponse"] = None
    lines: list[InvoiceLineResponse] = Field(default_factory=list)

    model_config = {"from_attributes": True}


class InvoicePreviewLeg(BaseModel):
    """One DR/CR leg of an invoice's journal, as the preview shows it (F55)."""

    account_code: str
    account_name: str
    # F57 — the account's class, so a chat preview rendered from these legs
    # keeps the same columns as every other preview.
    account_class: str = ""
    debit_pence: int = 0
    credit_pence: int = 0
    description: Optional[str] = None


class InvoicePreviewResponse(BaseModel):
    """What approving this invoice would post, before it posts (F55)."""

    reference: Optional[str] = None
    proposed_reference: Optional[str] = Field(
        default=None,
        description="For a draft with no reference yet: the number approval "
        "would take (MAX+1 for the issue year). Computed, never reserved — "
        "another draft's approval can take it first.",
    )
    legs: list[InvoicePreviewLeg] = Field(default_factory=list)
    subtotal: int
    vat_total: int
    total: int
    balanced: bool


class InvoiceApprovalResponse(BaseModel):
    """The outcome of ``POST /invoices/{id}/approve`` (F55).

    ``pending_approval`` is not an error: the transaction is a draft and the
    approval request (``approval_id``) is what has to be decided first.
    """

    status: str
    transaction_id: uuid.UUID
    reference: Optional[str] = None
    approval_id: Optional[uuid.UUID] = None
    levels: int = Field(
        default=1,
        description="How many approvals the pending request needs. 1 means "
        "one user's decision — never a second approver that does not exist.",
    )
    solo_approver: bool = Field(
        default=False,
        description="True when the requester is the only approver on the "
        "account (their own decision is recorded, not a second signature)",
    )


class InvoiceListResponse(BaseModel):
    """Wrapper for listing multiple invoices."""

    invoices: list[InvoiceResponse]
    total: int


class CreditNoteCreate(BaseModel):
    """Optional request body for creating a credit note (point 7).

    Every field is optional: the no-body call still credits the remaining
    uncredited gross (the historical behaviour). Supplying ``lines`` is what
    names the invoice lines and quantities being returned.
    """

    reason: Optional[str] = Field(
        default=None,
        description="Why the credit is being issued",
    )
    lines: Optional[list[CreditNoteLineCreate]] = Field(
        default=None,
        max_length=200,
        description=(
            "The invoice lines being returned, with quantities. Omit for a "
            "value-only credit of everything still uncredited."
        ),
    )


class CreditNoteResponse(BaseModel):
    """Schema for credit note responses — the note and what it returned."""

    id: uuid.UUID
    invoice_id: uuid.UUID
    reference: Optional[str] = None
    contact_id: uuid.UUID
    total: int
    reason: Optional[str] = None
    created_at: datetime
    # Point 7 — the returned lines. Empty for a value-only (no-lines) credit.
    lines: list[CreditNoteLineResponse] = Field(default_factory=list)

    model_config = {"from_attributes": True}
