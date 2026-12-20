"""Pydantic models for report request/response validation — Module 8."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

VALID_SCHEDULES = ("daily", "weekly", "monthly", "quarterly")
VALID_FORMATS = ("json", "csv", "html", "pdf")
VALID_CATEGORIES = ("financial", "tax", "management", "other")
VALID_REPORT_TYPES = ("profit_and_loss", "balance_sheet", "trial_balance", "aged_ar", "aged_ap")


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class ReportRunRequest(BaseModel):
    """Schema for running an on-demand report."""

    template_name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Machine name of the report template (e.g. profit_and_loss, balance_sheet)",
    )
    start_date: date = Field(
        ...,
        description="Start date of the reporting period (inclusive)",
    )
    end_date: date = Field(
        ...,
        description="End date of the reporting period (inclusive). Must be >= start_date.",
    )
    format: str = Field(
        "json",
        description="Output format: json, csv, html, or pdf",
    )
    comparison: bool = Field(
        False,
        description="Include prior period comparison if True",
    )
    entity_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Optional entity scope (Contract F20) — filters the "
        "report's Postgres queries to one entity's rows; None = legacy "
        "unfiltered",
    )
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Additional report-specific parameters",
    )


class ScheduleReportCreate(BaseModel):
    """Schema for creating a scheduled report."""

    template_id: uuid.UUID = Field(
        ...,
        description="FK to report_templates",
    )
    schedule: str = Field(
        ...,
        pattern=r"^(daily|weekly|monthly|quarterly)$",
        description="Recurrence: daily, weekly, monthly, or quarterly",
    )
    next_run: datetime = Field(
        ...,
        description="Next scheduled run timestamp (must be in the future)",
    )
    recipient_email: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Email address to send the report to",
    )
    format: str = Field(
        "json",
        description="Output format: json, csv, html, or pdf",
    )
    entity_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "Company whose book the report reads. Omitted resolves the "
            "single active entity; scope is stored on the schedule."
        ),
    )


# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class ReportTemplateResponse(BaseModel):
    """Schema for report template responses."""

    id: uuid.UUID
    name: str
    display_name: str
    description: Optional[str] = None
    category: str
    parameters_schema: dict[str, Any]
    created_at: datetime

    model_config = {"from_attributes": True}


class ReportTemplateListResponse(BaseModel):
    """Wrapper for listing report templates."""

    templates: list[ReportTemplateResponse]
    total: int


class ScheduledReportResponse(BaseModel):
    """Schema for scheduled report responses."""

    id: uuid.UUID
    template_id: uuid.UUID
    schedule: str
    next_run: datetime
    recipient_email: Optional[str] = None
    format: str
    is_active: bool
    created_at: datetime
    entity_id: Optional[uuid.UUID] = None
    # Run bookkeeping (finding 30): what the runner last did with this row.
    last_run: Optional[datetime] = None
    last_status: Optional[str] = None
    last_error: Optional[str] = None
    run_count: int = 0

    model_config = {"from_attributes": True}


class ScheduledReportListResponse(BaseModel):
    """Wrapper for listing scheduled reports."""

    schedules: list[ScheduledReportResponse]
    total: int


# ---------------------------------------------------------------------------
# Report output schemas
# ---------------------------------------------------------------------------

# --- P&L ---


class PnLAccountLine(BaseModel):
    """A single account line in a P&L report."""

    account_id: uuid.UUID
    account_code: str
    account_name: str
    amount: int = Field(description="Amount in pence for the period")
    previous_amount: Optional[int] = Field(
        default=None,
        description="Amount in pence for the comparison period",
    )


class PnLSection(BaseModel):
    """A section within the P&L report."""

    section_name: str = Field(description="Section label (e.g. Revenue, Direct Costs, Expenses)")
    accounts: list[PnLAccountLine] = Field(default_factory=list)
    subtotal: int = Field(description="Subtotal for this section in pence")
    previous_subtotal: Optional[int] = Field(default=None)


class CashBasisAmounts(BaseModel):
    """One side of the cash-basis bridge: revenue / direct costs / expenses."""

    revenue: int = 0
    direct_costs: int = 0
    expenses: int = 0
    net_profit: int = 0


class CashBasisLeg(BaseModel):
    """A P&L account and the amount recognised against it (pence)."""

    account_code: str
    account_name: str
    amount: int


class CashBasisSettlement(BaseModel):
    """One trade document with recognition activity inside the report window."""

    document_kind: Literal[
        "sales_invoice", "sales_credit_note", "bill", "supplier_credit_note"
    ]
    document_id: Optional[uuid.UUID] = Field(
        default=None, description="invoices.id when the document is an invoice"
    )
    reference: Optional[str] = None
    document_date: date
    contact_name: Optional[str] = None
    gross: int = Field(description="Absolute gross of the document, pence")
    settled: int = Field(description="Absolute amount settled by the window end")
    settled_by: Literal["receipt", "payment", "refund", "declared_paid", "mixed"]
    recognised: int = Field(description="Net recognised for this document in the window")
    legs: list[CashBasisLeg] = Field(default_factory=list)


class CashBasisExclusion(BaseModel):
    """A P&L amount deliberately left out of the cash figure, with its reason."""

    account_code: str
    account_name: str
    amount: int
    count: int
    reason: Literal["non_cash_journal", "write_off"]


class CashBasisUnclassified(BaseModel):
    """A trade movement the engine could not classify — never silently dropped."""

    transaction_id: uuid.UUID
    reference: Optional[str] = None
    date: date
    ar_net: int
    ap_net: int
    reason: str


class CashBasisFxExcluded(BaseModel):
    """A foreign-currency row excluded from the derivation (no conversion, F64-3)."""

    kind: Literal["transaction"]
    id: uuid.UUID
    reference: Optional[str] = None
    currency: str
    amount: int


class CashBasisDisclosure(BaseModel):
    """The auditable bridge from the accrual figure to the cash figure (F64-1)."""

    method: Literal["settlement"] = "settlement"
    label: str = "Cash basis — settlement view"
    complete: bool = Field(
        description="False when a row could not be classified or was excluded for FX"
    )
    accrual: CashBasisAmounts = Field(
        description="The accrual figure for the same window — identical to the accrual report"
    )
    cash: CashBasisAmounts
    adjustment: CashBasisAmounts = Field(description="cash − accrual")
    unapplied_receipts: CashBasisAmounts
    unapplied_payments: CashBasisAmounts
    declared_paid: CashBasisAmounts = Field(
        description="Revenue/expense recognised on mark_paid, with no receipt on file"
    )
    settlements: list[CashBasisSettlement] = Field(default_factory=list)
    direct_cash: list[CashBasisLeg] = Field(default_factory=list)
    exclusions: list[CashBasisExclusion] = Field(default_factory=list)
    unclassified: list[CashBasisUnclassified] = Field(default_factory=list)
    fx_excluded: list[CashBasisFxExcluded] = Field(default_factory=list)
    limits: list[str] = Field(default_factory=list)


class ReportCaveat(BaseModel):
    """A visible qualification on a report's figures (D8 P&L caveat).

    The canonical P&L from ``ReportService.run_pl`` / ``report.run`` (MCP) and
    ``POST /api/v1/reports/run`` carries these; the legacy Formance report
    engine is out of scope and does not.
    """

    code: str
    message: str
    severity: str = "warning"


class ProfitAndLossReport(BaseModel):
    """Full Profit & Loss (Income Statement) report."""

    report_type: str = Field("profit_and_loss")
    start_date: date
    end_date: date
    comparison: bool = False
    revenue: PnLSection
    direct_costs: PnLSection
    gross_profit: int = Field(description="Revenue - Direct Costs in pence")
    gross_profit_label: str = Field(
        "Gross Profit",
        description="The framework's name for the gross-profit total (F63-6)",
    )
    previous_gross_profit: Optional[int] = None
    expenses: PnLSection
    net_profit: int = Field(description="Gross Profit - Expenses in pence")
    net_profit_label: str = Field(
        "Net Profit",
        description="The framework's name for the bottom-line total (F63-6)",
    )
    previous_net_profit: Optional[int] = None
    basis: str = Field(
        "accrual",
        description="Accounting basis the entity keeps: accrual|cash (F63-6)",
    )
    cash_basis: Optional[CashBasisDisclosure] = Field(
        default=None,
        description=(
            "Present only on a cash entity's P&L: the accrual-to-cash bridge, "
            "the settlement audit trail and the named limits (F64-1)"
        ),
    )
    framework: str = Field(
        "uk-gaap",
        description="Reporting framework whose wording this report uses (F63-6)",
    )
    caveats: list[ReportCaveat] = Field(
        default_factory=list,
        description=(
            "Visible qualifications on the figures (D8: inventory_unmanaged "
            "when migrated stock is not yet managed by the inventory engine)"
        ),
    )
    generated_at: datetime


# --- Balance Sheet ---


class BSAccountLine(BaseModel):
    """A single account line in a Balance Sheet report."""

    account_id: uuid.UUID
    account_code: str
    account_name: str
    amount: int = Field(description="Amount in pence")


class BSSection(BaseModel):
    """A section within the Balance Sheet report."""

    section_name: str = Field(description="Section label (e.g. Current Assets, Fixed Assets)")
    accounts: list[BSAccountLine] = Field(default_factory=list)
    subtotal: int = Field(description="Subtotal for this section in pence")


class BalanceSheetReport(BaseModel):
    """Full Balance Sheet (Statement of Financial Position) report."""

    report_type: str = Field("balance_sheet")
    as_of_date: date
    current_assets: BSSection
    fixed_assets: BSSection
    total_assets: int = Field(description="Current Assets + Fixed Assets in pence")
    current_liabilities: BSSection
    long_term_liabilities: BSSection
    total_liabilities: int = Field(description="Current Liabilities + Long-term Liabilities in pence")
    equity: BSSection
    total_equity: int = Field(description="Total Equity in pence")
    total_liabilities_and_equity: int = Field(
        description="Total Liabilities + Total Equity. Must equal Total Assets.",
    )
    balanced: bool = Field(description="True if Total Assets == Total Liabilities + Equity")
    basis: str = Field(
        "accrual",
        description="Accounting basis the entity keeps: accrual|cash (F63-6)",
    )
    framework: str = Field(
        "uk-gaap",
        description="Reporting framework whose wording this report uses (F63-6)",
    )
    generated_at: datetime


# --- Trial Balance ---


class TrialBalanceLine(BaseModel):
    """A single line in a Trial Balance report."""

    account_id: uuid.UUID
    account_code: str
    account_name: str
    category: str
    debit_amount: int = Field(description="Total debits in pence")
    credit_amount: int = Field(description="Total credits in pence")
    net_amount: int = Field(description="Net amount (debit - credit) in pence")


class TrialBalanceReport(BaseModel):
    """Full Trial Balance report — validates that total debits equal total credits."""

    report_type: str = Field("trial_balance")
    start_date: date
    end_date: date
    accounts: list[TrialBalanceLine]
    total_debits: int = Field(description="Sum of all debit amounts in pence")
    total_credits: int = Field(description="Sum of all credit amounts in pence")
    difference: int = Field(description="Total Debits - Total Credits. Must be 0.", default=0)
    balanced: bool = Field(description="True if difference is 0")
    basis: str = Field(
        "accrual",
        description="Accounting basis the entity keeps: accrual|cash (F63-6). "
        "A trial balance is basis-independent and is available on both.",
    )
    framework: str = Field(
        "uk-gaap",
        description="Reporting framework whose wording this report uses (F63-6)",
    )
    generated_at: datetime


# --- Aged AR ---


class AgingBucket(BaseModel):
    """An aging bucket with total and line items."""

    bucket: str = Field(description="Bucket label (e.g. 0-30, 31-60, 61-90, 90+)")
    count: int = Field(description="Number of items in this bucket")
    total: int = Field(description="Total amount in pence for this bucket")


class AgedARLine(BaseModel):
    """A single outstanding AR line — an invoice or a cutover opening item.

    ``source`` tells the reader where the line came from (Contract F-MA-02):
    ``invoice`` keeps the historical invoice behaviour, ``opening_item`` is a
    Mode A cutover item and names its row in ``opening_item_id``. An opening
    item has no invoice, so ``invoice_id`` is optional — the field existed
    required before F-MA-02 and stays present for invoice lines.
    """

    invoice_id: Optional[uuid.UUID] = Field(
        default=None,
        description="invoices.id when the line is an invoice; NULL for an opening item",
    )
    invoice_reference: Optional[str] = None
    contact_name: str
    due_date: date
    days_overdue: int = Field(description="Number of days past due")
    bucket: str = Field(description="Aging bucket: 0-30|31-60|61-90|90+")
    outstanding: int = Field(
        description="Outstanding amount in pence; negative for an AR credit"
    )
    source: str = Field(
        "invoice",
        description="Where the line came from: invoice | opening_item",
    )
    opening_item_id: Optional[uuid.UUID] = Field(
        default=None,
        description="opening_items.id when source is 'opening_item'",
    )


class AgedARReport(BaseModel):
    """Aged Accounts Receivable report."""

    report_type: str = Field("aged_ar")
    as_of_date: date
    lines: list[AgedARLine]
    buckets: list[AgingBucket] = Field(
        description="Summary by aging bucket: 0-30, 31-60, 61-90, 90+"
    )
    total_outstanding: int = Field(description="Total outstanding AR in pence")
    basis: str = Field(
        "accrual",
        description="Accounting basis the entity keeps: accrual|cash (F63-6)",
    )
    framework: str = Field(
        "uk-gaap",
        description="Reporting framework whose wording this report uses (F63-6)",
    )
    generated_at: datetime


# --- Aged AP ---


class AgedAPLine(BaseModel):
    """A single outstanding AP line — a trade-creditor bill or an opening item.

    ``source`` distinguishes the legacy 2000-derived bills
    (``transaction``) from Mode A cutover items (``opening_item``, Contract
    F-MA-02). Legacy bills carry no due date of their own, so ``due_date``
    mirrors ``effective_date`` for them; an opening item carries the source
    document's due date and ages from it.
    """

    transaction_id: uuid.UUID
    transaction_reference: Optional[str] = None
    account_name: str
    effective_date: date
    days_overdue: int = Field(description="Number of days past due")
    bucket: str = Field(description="Aging bucket: 0-30|31-60|61-90|90+")
    outstanding: int = Field(
        description="Outstanding amount in pence; negative for an AP credit"
    )
    source: str = Field(
        "transaction",
        description="Where the line came from: transaction | opening_item",
    )
    opening_item_id: Optional[uuid.UUID] = Field(
        default=None,
        description="opening_items.id when source is 'opening_item'",
    )
    contact_name: Optional[str] = Field(
        default=None,
        description="Supplier name from the bill's contact; NULL when none",
    )
    due_date: Optional[date] = Field(
        default=None,
        description="Due date the line ages from; legacy bills use effective_date",
    )


class AgedAPReport(BaseModel):
    """Aged Accounts Payable report."""

    report_type: str = Field("aged_ap")
    as_of_date: date
    lines: list[AgedAPLine]
    buckets: list[AgingBucket] = Field(
        description="Summary by aging bucket: 0-30, 31-60, 61-90, 90+"
    )
    total_outstanding: int = Field(description="Total outstanding AP in pence")
    basis: str = Field(
        "accrual",
        description="Accounting basis the entity keeps: accrual|cash (F63-6)",
    )
    framework: str = Field(
        "uk-gaap",
        description="Reporting framework whose wording this report uses (F63-6)",
    )
    generated_at: datetime


# ---------------------------------------------------------------------------
# Union response for run endpoint
# ---------------------------------------------------------------------------


class ReportRunResponse(BaseModel):
    """Wrapper for any report run result."""

    report_type: str
    report: Any = Field(description="The report data (P&L, BS, TB, Aged AR, or Aged AP)")
    format: str = Field(default="json")
