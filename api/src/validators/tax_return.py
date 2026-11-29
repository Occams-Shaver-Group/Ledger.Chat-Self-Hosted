"""Pydantic models for the tax returns — Contract F63-4b.

Two reads and one write:

* :class:`SalesTaxReturnResponse` — what a US entity collected, by state.
* :class:`VatSummaryResponse` — what a VAT entity collected, by rate, net of
  recoverable input tax.
* :class:`SalesTaxRemitResponse` — the DRAFT journal entry that settles the
  US return. It is a proposal; approving it is the existing transaction flow.

Amounts are integer minor units (pence / cents) everywhere; no rate label is
ever parsed here.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# GET /tax/sales-tax-return
# ---------------------------------------------------------------------------


class SalesTaxReturnRow(BaseModel):
    """One jurisdiction's line of the return.

    A row exists for every ACTIVE registration even when nothing was sold —
    "registered but nil" and "not registered" are different facts. The one
    row with ``tax_jurisdiction_id: null`` carries the exempt lines, which
    belong to no jurisdiction at all.
    """

    tax_jurisdiction_id: Optional[uuid.UUID] = Field(
        default=None,
        description="The nexus row; null for the Exempt / no jurisdiction row",
    )
    country: Optional[str] = Field(
        default=None, description="ISO 3166-1 alpha-2 code (null on the nil row)"
    )
    state: Optional[str] = Field(
        default=None, description="State code, e.g. OH (null on the nil row)"
    )
    label: str = Field(..., description="Human-readable jurisdiction label")
    rate_bp: int = Field(..., description="Basis points: 725 = 7.25%")
    taxable_net: int = Field(..., description="Net sales in the period (minor units)")
    tax_collected: int = Field(..., description="Tax collected, net of credits")
    invoice_count: int = Field(..., description="Posted invoices contributing here")
    credit_note_count: int = Field(
        ..., description="Credit notes netted against this jurisdiction"
    )


class SalesTaxReturnResponse(BaseModel):
    """The US return: rows plus the totals they must reconcile to."""

    entity_id: uuid.UUID
    period_start: date
    period_end: date
    rows: list[SalesTaxReturnRow]
    total_tax_collected: int = Field(
        ..., description="Sum of the rows; may be negative after credits"
    )
    total_taxable_net: int = Field(..., description="Sum of the rows' taxable_net")


# ---------------------------------------------------------------------------
# GET /tax/vat-summary
# ---------------------------------------------------------------------------


class VatSummaryRow(BaseModel):
    """Output tax collected at one rate."""

    rate_bp: int = Field(..., description="Basis points: 2000 = 20%")
    net: int = Field(..., description="Net sales at this rate (minor units)")
    tax: int = Field(..., description="Tax collected at this rate, net of credits")
    invoice_count: int = Field(..., description="Posted invoices contributing here")


class VatSummaryResponse(BaseModel):
    """A summary, not a filing — the UK 9-box return still lives in vat_service."""

    entity_id: uuid.UUID
    period_start: date
    period_end: date
    output_rows: list[VatSummaryRow]
    total_output_tax: int
    total_input_tax: int = Field(
        ..., description="Debit − credit on the entity's 2220 account; 0 when absent"
    )
    net_payable: int = Field(
        ..., description="output − input; negative is a repayment position"
    )


# ---------------------------------------------------------------------------
# POST /tax/sales-tax-return/remit
# ---------------------------------------------------------------------------


class SalesTaxRemitRequest(BaseModel):
    """The period to settle and, optionally, the bank it is paid from."""

    period_start: date = Field(..., description="First day of the period (inclusive)")
    period_end: date = Field(..., description="Last day of the period (inclusive)")
    bank_account_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Which of the entity's bank accounts pays it; omitted only when "
            "the entity has exactly one"
        ),
    )


class RemittancePosting(BaseModel):
    """One leg of the draft entry, with its chart code so the caller can see it."""

    account_id: uuid.UUID
    account_code: str
    debit_amount: int
    credit_amount: int


class SalesTaxRemitResponse(BaseModel):
    """The drafted entry. Status is always ``draft`` — nothing is posted here."""

    transaction_id: uuid.UUID
    total_pence: int
    effective_date: date
    postings: list[RemittancePosting]
