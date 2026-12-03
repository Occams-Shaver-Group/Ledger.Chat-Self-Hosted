"""Pydantic facts models for the F4 constructors — one per catalog skill.

Field names, types and requiredness mirror each SKILL.md ``## Facts`` table
1:1. Money is ALWAYS integer pence. ``vat_rate`` uses the engine's
``VALID_VAT_RATES`` values via :class:`VatRate`.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal, Mapping

from pydantic import AfterValidator, BaseModel, Field, ValidationError, model_validator

__all__ = [
    "VatRate",
    "QueryFacts",
    "QUERY_TYPES",
    "BankTransferFacts",
    "FxConversionFacts",
    "CardPurchaseFacts",
    "CustomerReceiptFacts",
    "DepreciationFacts",
    "JournalAccrualFacts",
    "OpeningBalanceItem",
    "OpeningBalancesFacts",
    "PayoutFacts",
    "PayrollFacts",
    "PrepaymentFacts",
    "SalesInvoiceLineFacts",
    "SalesInvoiceFacts",
    "SalesInvoiceLinesFacts",
    "SupplierInvoiceLineFacts",
    "SupplierInvoiceFacts",
    "SupplierPaymentFacts",
    "FACTS_MODELS",
    "parse_facts",
]


def _validate_vat_label(value: str) -> str:
    """A percentage label (``19%``, ``8.25%``) or ``exempt``.

    The label is not restricted to the UK's four rates: the entity's own
    registered jurisdictions decide which labels are offered, and this only
    rejects text that cannot be a rate at all.
    """
    from src.services.tax_rate_service import UnknownTaxRateError, parse_rate_label

    text = value.strip()
    try:
        parse_rate_label(text)
    except UnknownTaxRateError as exc:
        raise ValueError(str(exc)) from exc
    return text


#: A VAT/sales-tax rate label, validated for shape (percentage or ``exempt``).
#: Which labels an entity may use is decided from its registrations, not from
#: a fixed UK-only enum.
VatRate = Annotated[str, AfterValidator(_validate_vat_label)]


class ForeignCurrencyFacts(BaseModel):
    """F64-3 — a captured document may be in another currency.

    ``currency`` names the document's own currency (omitted = the entity's)
    and ``exchange_rate`` is the caller's tax-point rate as a decimal, base
    minor units per document minor (GBP base, EUR document at £0.85/€ ->
    ``"0.85"``). Without a rate a foreign document is refused by the create
    path — the assistant asks for it, it is never invented.
    """

    currency: str | None = Field(default=None, min_length=3, max_length=3)
    exchange_rate: str | None = Field(default=None, max_length=40)


class BankTransferFacts(BaseModel):
    source_account_code: str
    destination_account_code: str
    amount_pence: int
    transfer_date: date
    reference: str | None = None


class FxConversionFacts(BaseModel):
    """Convert one asset into another through ONE clearing account per asset.

    Amounts are integer MINOR UNITS IN THEIR OWN ASSET: ``from_amount`` is
    minor units of ``from_asset`` (GBP/2 pence, JPY/0 yen, BTC/8 satoshi)
    and ``to_amount`` is minor units of ``to_asset``. The rate is implied by
    the two amounts — it is never passed and never guessed. Each asset needs
    its own clearing account because one account may not hold two assets in
    one entry, so a clearing code equal to either bank code is refused.
    """

    from_account_code: str
    from_clearing_code: str
    to_account_code: str
    to_clearing_code: str
    from_asset: str
    to_asset: str
    from_amount: int
    to_amount: int
    reference: str | None = None


class CardPurchaseFacts(ForeignCurrencyFacts):
    """Contract F36b — a purchase paid immediately by card / bank transfer.

    Cash (debit) basis: the expense or asset is recognised AND paid in the
    same entry — no creditor involved.  ``account_code`` is the expense or
    asset account hit. Exactly ONE amount is stated: ``net_pence`` when the
    user gave a net figure, or ``gross_pence`` when the figure is
    VAT-inclusive (the constructor removes the tax at ``vat_rate``).
    """

    purchase_date: date
    bank_account_code: str
    account_code: str
    net_pence: int | None = Field(
        default=None,
        description=(
            "Net amount in integer minor units; exactly one of net_pence or "
            "gross_pence must be supplied"
        ),
    )
    gross_pence: int | None = Field(
        default=None,
        description=(
            "VAT-inclusive amount in integer minor units; use this when the "
            "user states a total that already includes tax"
        ),
    )
    vat_rate: VatRate | None = None
    description: str = ""
    supplier_name: str | None = None

    @model_validator(mode="after")
    def _exactly_one_amount(self) -> "CardPurchaseFacts":
        stated = [v for v in (self.net_pence, self.gross_pence) if v is not None]
        if len(stated) != 1:
            raise ValueError(
                "exactly one of net_pence or gross_pence is required"
            )
        return self


class CustomerReceiptFacts(BaseModel):
    customer_name: str
    receipt_date: date
    bank_account_code: str
    amount_pence: int
    invoice_refs: list[str] = Field(default_factory=list)
    allocated_pence: list[int] = Field(default_factory=list)


class PayoutFacts(BaseModel):
    """One marketplace payout: many sales, less fees and refunds, one bank credit.

    Every constructor takes account CODES rather than assuming a template's
    chart, and this one is no exception: ``fees_account_code`` and
    ``refunds_account_code`` are supplied by the caller's own COA. That is the
    clearing convention -- a payout may land in a clearing/undeposited account
    instead of the bank by naming it as ``bank_account_code``, and the fees and
    refunds are explicit named accounts rather than an unexplained net.

    ``net_pence`` is DERIVED, never passed: a payout whose components do not add
    up is a reconciliation error, not a rounding difference.
    """

    platform: str
    payout_date: date
    gross_pence: int
    bank_account_code: str
    revenue_account_code: str
    fees_account_code: str
    refunds_account_code: str
    fees_pence: int = 0
    refunds_pence: int = 0
    vat_pence: int = 0
    vat_account_code: str = "2210"

    @property
    def net_pence(self) -> int:
        return self.gross_pence - self.fees_pence - self.refunds_pence


class DepreciationFacts(BaseModel):
    asset_account_code: str
    cost_pence: int
    residual_pence: int = 0
    useful_life_months: int
    period_end_date: date
    method: Literal["straight_line"]


class JournalAccrualFacts(BaseModel):
    expense_account_code: str
    amount_pence: int
    period_end_date: date
    description: str
    reversal_date: date | None = None
    is_provision: bool = False


class OpeningBalanceItem(BaseModel):
    code: str
    name: str
    balance_pence: int


class OpeningBalancesFacts(BaseModel):
    opening_date: date
    assets: list[OpeningBalanceItem]
    liabilities: list[OpeningBalanceItem]
    equity_account_code: str


class PayrollFacts(BaseModel):
    period_end_date: date
    pay_date: date
    gross_pence: int
    paye_pence: int
    employee_nic_pence: int
    employer_nic_pence: int
    pension_employee_pence: int = 0
    pension_employer_pence: int = 0
    pension_payable_account_code: str | None = None
    bank_account_code: str

    @model_validator(mode="after")
    def _pension_payable_code_required(self) -> "PayrollFacts":
        if (self.pension_employee_pence or self.pension_employer_pence) and not (
            self.pension_payable_account_code
        ):
            raise ValueError(
                "pension_payable_account_code is required whenever a pension "
                "field is set (the client must create it in their COA)"
            )
        return self


class PrepaymentFacts(BaseModel):
    direction: Literal["prepaid_expense", "deferred_income"]
    account_code: str
    total_pence: int
    start_date: date
    end_date: date
    release_schedule: Literal["monthly", "per_period"]
    bank_account_code: str
    vat_rate: VatRate | None = None


class SalesInvoiceLineFacts(BaseModel):
    description: str
    net_pence: int
    vat_rate: VatRate
    revenue_account_code: str
    # F63-4c — the US state (e.g. "CA") naming the registration this line is
    # taxed under. Only meaningful on a sales_tax entity; a state with no
    # active registration is refused, never guessed.
    tax_state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")


class SalesInvoiceFacts(ForeignCurrencyFacts):
    """F57 — a chat-captured sale is exactly ONE invoice line.

    One description, one revenue account, one net value, one VAT rate. A
    message describing more than one line is answered with a clarification
    (add the extra lines in the Invoices tab), never compressed into a
    single line. ``invoice_ref`` is the CUSTOMER's own PO reference and is
    optional: the system issues our ``INV-YYYY-NNNN`` at approval.
    """

    customer_name: str
    invoice_ref: str | None = None
    invoice_date: date
    due_date: date | None = None
    description: str
    net_pence: int
    vat_rate: VatRate
    revenue_account_code: str
    # F63-4c — see SalesInvoiceLineFacts.tax_state.
    tax_state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")


class SalesInvoiceLinesFacts(ForeignCurrencyFacts):
    """The pre-F57 multi-line sales-invoice facts — kept for compatibility.

    Still parsed by :func:`parse_facts` when the payload carries ``lines``
    (and still returned by the ``sales_invoice`` constructor's own tests).
    No chat path produces it: the prompt's schema is the single-line
    :class:`SalesInvoiceFacts`.
    """

    customer_name: str
    invoice_ref: str | None = None
    invoice_date: date
    due_date: date | None = None
    lines: list[SalesInvoiceLineFacts]


class SupplierInvoiceLineFacts(BaseModel):
    description: str
    net_pence: int
    vat_rate: VatRate
    expense_account_code: str


class SupplierInvoiceFacts(ForeignCurrencyFacts):
    supplier_name: str
    invoice_ref: str
    invoice_date: date
    due_date: date | None = None
    lines: list[SupplierInvoiceLineFacts]


class SupplierPaymentFacts(BaseModel):
    supplier_name: str
    payment_date: date
    bank_account_code: str
    amount_pence: int
    invoice_refs: list[str] = Field(default_factory=list)
    allocated_pence: list[int] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Contract F29 — query mode (NOT a catalog skill)
# ---------------------------------------------------------------------------

#: The deterministic, read-only question types the orchestrator answers.
QUERY_TYPES: frozenset[str] = frozenset(
    {"trial_balance", "account_balance", "accounts", "contacts", "pending"}
)


class QueryFacts(BaseModel):
    """Contract F29 query-mode facts — classify a QUESTION about the books.

    ``query_type`` is deliberately a plain ``str`` (not a ``Literal``) and
    is validated against :data:`QUERY_TYPES` by the orchestrator: an
    unknown type must surface as the structured ``invalid_query`` error,
    not as a facts-validation error.  ``account_code`` is only meaningful
    for ``account_balance``.  No money ever travels through this model —
    the orchestrator answers from the reports/COA/contacts services in
    integer pence.
    """

    query_type: str
    account_code: str | None = None


#: Every skill id the orchestrator may dispatch to a constructor.  One entry
#: per ``CONSTRUCTORS`` key: a skill missing here is rejected by
#: :func:`parse_facts` as an "unknown skill id" before construction, so the
#: chat/document path could never reach it (point 5: payout and
#: fx-conversion were exactly that gap).
FACTS_MODELS: dict[str, type[BaseModel]] = {
    "bank-transfer": BankTransferFacts,
    "card-purchase": CardPurchaseFacts,
    "customer-receipt": CustomerReceiptFacts,
    "depreciation": DepreciationFacts,
    "fx-conversion": FxConversionFacts,
    "journal-accrual": JournalAccrualFacts,
    "opening-balances": OpeningBalancesFacts,
    "payout": PayoutFacts,
    "payroll": PayrollFacts,
    "prepayment": PrepaymentFacts,
    "sales-invoice": SalesInvoiceFacts,
    "supplier-invoice": SupplierInvoiceFacts,
    "supplier-payment": SupplierPaymentFacts,
}


def parse_facts(skill_id: str, data: Mapping[str, Any]) -> BaseModel:
    """Validate raw fact data into the skill's facts model.

    Raises :class:`ConstructorError` (never pydantic's ``ValidationError``)
    for unknown skills, missing required facts, or invalid values (e.g. an
    unknown ``vat_rate``), so every facts failure surfaces as the single
    exception type of the constructors package.
    """
    from . import ConstructorError  # deferred import — avoids an import cycle

    model_cls = FACTS_MODELS.get(skill_id)
    if model_cls is None:
        raise ConstructorError(f"unknown skill id {skill_id!r}")
    # F57 compatibility: the prompt's sales-invoice schema is ONE line, but
    # the ``sales_invoice`` constructor and its callers still speak the
    # pre-F57 multi-line facts. A payload carrying ``lines`` parses as the
    # legacy model — no chat path produces one (the prompt never shows it).
    if skill_id == "sales-invoice" and "lines" in data:
        model_cls = SalesInvoiceLinesFacts
    try:
        return model_cls.model_validate(dict(data))
    except ValidationError as exc:
        raise ConstructorError(f"invalid facts for {skill_id}: {exc}") from exc
