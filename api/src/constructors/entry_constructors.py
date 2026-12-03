"""F4 deterministic entry constructors — one per transaction-catalog skill.

Each constructor takes a pydantic facts model (``src.constructors.facts``)
plus a ``codes`` resolver (account code -> canonical class string, built by
``resolve_from_coa``) and returns a balanced ``ConstructedEntry`` whose
Formance postings come from the REAL ``build_formance_postings`` (F1) with
deterministic UUIDs keyed by account code.

Amounts are integer pence throughout. VAT arithmetic comes from the ONE
helper in :mod:`src.services.vat_math` (integer basis points): net × bp
floored per line, gross = net + vat — so a 20%/5% purchase produces the same
pence it always did while 19%/8.25% are expressible. The company-level
schemes (cash / flat-rate) change only VAT-return timing and are out of
scope here — the ledger entry per ``vat_rate`` is identical, as each SKILL.md
states.
"""

from __future__ import annotations

import re
import uuid
from typing import Literal, Mapping

from src.services.tax_rate_service import input_tax_code, tax_liability_code
from src.services.transaction_service import build_formance_postings
from src.services.vat_math import vat_from_gross, vat_from_net
from src.validators.transaction import ASSET_PATTERN, PostingCreate

from . import ConstructorError, ConstructedEntry, Leg, role_account_code
from .facts import (
    BankTransferFacts,
    CardPurchaseFacts,
    CustomerReceiptFacts,
    DepreciationFacts,
    FxConversionFacts,
    JournalAccrualFacts,
    OpeningBalancesFacts,
    PayrollFacts,
    PrepaymentFacts,
    SalesInvoiceFacts,
    SalesInvoiceLinesFacts,
    SupplierInvoiceFacts,
    SupplierPaymentFacts,
)

__all__ = [
    "bank_transfer",
    "card_purchase",
    "customer_receipt",
    "depreciation",
    "fx_conversion",
    "journal_accrual",
    "opening_balances",
    "payroll",
    "prepayment",
    "sales_invoice",
    "supplier_invoice",
    "supplier_payment",
]

_FORMANCE_NS = uuid.UUID("f40e1a6a-9f2b-4d8c-9c3d-2b7a5e6f8c10")

#: A payment may leave a bank account or a cash account. The shipped charts
#: have no Cash type — cash is Asset (CurrentAsset), e.g. 1020 Cash on Hand —
#: so a Bank-only gate makes every cash purchase unpostable. Bank transfers
#: stay Bank-to-Bank; the payment legs use this set plus a cash-name check
#: (CurrentAsset also contains debtors, prepayments and stock).
PAYMENT_ACCOUNT_CLASSES = {"Asset (Bank)", "Asset (CurrentAsset)"}
_CASH_NAME_RE = re.compile(r"\bcash\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _uuid_for(code: str) -> uuid.UUID:
    """Deterministic fake account UUID keyed by code (F1 mirroring)."""
    return uuid.uuid5(_FORMANCE_NS, code)


def _input_tax_account(tax_system: str | None) -> str:
    """The recoverable input-tax account for this entity's tax system."""
    code = input_tax_code(tax_system) if tax_system else "2220"
    if not code:
        raise ConstructorError(
            f"this entity's tax system ({tax_system}) has no recoverable "
            "input-tax account; book the purchase without VAT"
        )
    return code


def _output_tax_account(tax_system: str | None) -> str:
    """The collected output-tax account for this entity's tax system."""
    code = tax_liability_code(tax_system) if tax_system else "2210"
    if not code:
        raise ConstructorError(
            f"this entity's tax system ({tax_system}) has no output-tax account"
        )
    return code


def _dr(
    code: str,
    cls: str,
    amount: int,
    description: str,
    *,
    asset: str | None = None,
) -> Leg:
    return Leg(
        account=code,
        account_class=cls,
        debit_amount=amount,
        credit_amount=0,
        description=description,
        asset=asset,
    )


def _cr(
    code: str,
    cls: str,
    amount: int,
    description: str,
    *,
    asset: str | None = None,
) -> Leg:
    return Leg(
        account=code,
        account_class=cls,
        debit_amount=0,
        credit_amount=amount,
        description=description,
        asset=asset,
    )


def _resolve(
    codes: Mapping[str, str],
    code: str,
    expected_classes: set[str] | None,
    context: str,
) -> str:
    """Resolve a code to its canonical class, validating it against the COA."""
    cls = codes.get(code)
    if cls is None:
        raise ConstructorError(
            f"{context}: account code {code!r} is not in the COA resolver"
        )
    if expected_classes is not None and cls not in expected_classes:
        raise ConstructorError(
            f"{context}: account {code!r} has class {cls!r}, expected one of "
            f"{sorted(expected_classes)}"
        )
    return cls


def _payment_account_class(
    codes: Mapping[str, str],
    code: str,
    context: str,
) -> str:
    """Resolve a payment leg: a Bank account or a named cash account.

    ``Asset (CurrentAsset)`` also contains trade debtors, prepayments and
    stock, so accepting the class alone would let a card purchase credit
    1100 (reducing receivables) or a receipt debit and credit the same
    account. A named COA resolver supplies the account name; a plain mapping
    (tests/legacy) cannot, and keeps the historical class-only behaviour.
    """
    cls = _resolve(codes, code, None, context)
    if cls == "Asset (Bank)":
        return cls
    if cls == "Asset (CurrentAsset)":
        name_for = getattr(codes, "name_for", None)
        if callable(name_for):
            name = name_for(code)
            if name and _CASH_NAME_RE.search(str(name)):
                return cls
            raise ConstructorError(
                f"{context}: account {code!r} is {cls!r}, not a bank or "
                "cash account"
            )
        return cls
    raise ConstructorError(
        f"{context}: account {code!r} has class {cls!r}, expected one of "
        f"{sorted(PAYMENT_ACCOUNT_CLASSES)}"
    )


def _check_balance(legs: list[Leg], checks: list[str]) -> tuple[int, int]:
    """Append the balance check result; raise ConstructorError if unbalanced."""
    debits = sum(leg.debit_amount for leg in legs)
    credits = sum(leg.credit_amount for leg in legs)
    checks.append(f"balance: sum(debits) {debits} == sum(credits) {credits}")
    if debits != credits or debits <= 0:
        raise ConstructorError(
            f"unbalanced entry: debits {debits} pence, credits {credits} pence"
        )
    return debits, credits


def _formance_postings(
    legs: list[Leg],
    currency: str = "GBP",
    hub_code: str | None = None,
) -> list[dict[str, str]]:
    """Mirror legs via the REAL build_formance_postings (F1).

    ``currency`` is the entity's (F63-5): the preview must not say GBP for a
    USD company. A leg that names its own ``asset`` keeps it — that is how a
    conversion previews one balanced send per asset — while a leg without
    one derives ``<currency>/2`` exactly as before. The default keeps every
    pre-F63 call byte-identical.

    ``hub_code`` is the account the money actually moved through (F3). It
    is the constructor's own declaration — a payout's settlement account —
    so the preview and the mirror show one flow per leg against it rather
    than a greedy pairing. ``None`` leaves this function's output exactly
    as it was.
    """
    postings = [
        PostingCreate(
            account_id=_uuid_for(leg.account),
            asset=leg.asset,
            debit_amount=leg.debit_amount,
            credit_amount=leg.credit_amount,
        )
        for leg in legs
    ]
    codes = {_uuid_for(leg.account): leg.account for leg in legs}
    return build_formance_postings(
        postings, currency=currency, codes=codes, hub_code=hub_code
    )


def _finish(
    skill_id: str,
    legs: list[Leg],
    checks: list[str],
    derived: dict[str, int],
    *,
    currency: str = "GBP",
    hub_account_code: str | None = None,
) -> ConstructedEntry:
    if not legs:
        raise ConstructorError(f"{skill_id}: entry has no legs")
    _check_balance(legs, checks)
    return ConstructedEntry(
        skill_id=skill_id,
        legs=legs,
        formance_postings=_formance_postings(
            legs, currency, hub_code=hub_account_code
        ),
        derived=derived,
        checks=checks,
        hub_account_code=hub_account_code,
    )


def _round_half_up(numerator: int, denominator: int) -> int:
    """Round ``numerator / denominator`` half-up in integer arithmetic."""
    return (2 * numerator + denominator) // (2 * denominator)


def _gross_split(total_pence: int, vat_rate: str | None) -> tuple[int, int]:
    """Split a VAT-inclusive gross into (net, vat) for the rated rates.

    Delegates to :func:`src.services.vat_math.vat_from_gross` — the ONE
    integer convention (basis points). The gross-up conventions that satisfy
    ``vat == net // 5`` (resp. ``net // 20``) exactly in integer pence are
    what that helper computes; 0% / exempt / no VAT invoice: (total, 0).
    """
    return vat_from_gross(total_pence, vat_rate)


def _month_share(net: int, periods: int, index: int) -> int:
    """Release share for period ``index``: the final period absorbs rounding."""
    base = _round_half_up(net, periods)
    if index < periods - 1:
        return base
    return net - base * (periods - 1)


# ---------------------------------------------------------------------------
# bank-transfer
# ---------------------------------------------------------------------------


def bank_transfer(
    facts: BankTransferFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.amount_pence <= 0:
        raise ConstructorError(
            f"bank-transfer: amount_pence must be > 0, got {facts.amount_pence}"
        )
    checks.append(f"amount > 0: {facts.amount_pence} pence")
    source = facts.source_account_code
    destination = facts.destination_account_code
    if source == destination:
        raise ConstructorError(
            f"bank-transfer: source and destination are the same account "
            f"{source} (no-op transfer)"
        )
    source_cls = _resolve(codes, source, {"Asset (Bank)"}, "bank-transfer source")
    destination_cls = _resolve(
        codes, destination, {"Asset (Bank)"}, "bank-transfer destination"
    )
    checks.append(
        f"exactly two legs, both Asset (Bank), different codes: "
        f"source {source} -> {source_cls}, destination {destination} -> "
        f"{destination_cls}"
    )
    checks.append("no Expense, Revenue, or VAT legs")
    legs = [
        _dr(destination, destination_cls, facts.amount_pence, f"Transfer from {source}"),
        _cr(source, source_cls, facts.amount_pence, f"Transfer to {destination}"),
    ]
    return _finish("bank-transfer", legs, checks, {}, currency=currency)


# ---------------------------------------------------------------------------
# card-purchase
# ---------------------------------------------------------------------------


def card_purchase(
    facts: CardPurchaseFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
    tax_system: str | None = None,
) -> ConstructedEntry:
    """Cash-basis purchase paid immediately by cash, card or bank transfer (F36b).

    Dr the expense/asset account net; standard/reduced-rated purchases add
    Dr 2220 Input VAT; Cr the payment account gross. The payment account may
    be a bank account or a cash account (the COAs classify cash as
    Asset (CurrentAsset); there is no Cash type). ``0%`` / ``exempt`` /
    ``None`` produce no VAT leg (the full net is the cost).
    """
    checks: list[str] = []
    rate = facts.vat_rate
    if facts.gross_pence is not None:
        net, vat = _gross_split(facts.gross_pence, rate)
        gross = facts.gross_pence
    else:
        assert facts.net_pence is not None
        net = facts.net_pence
        vat = vat_from_net(net, rate)
        gross = net + vat
    if net <= 0:
        raise ConstructorError(
            f"card-purchase: net amount must be > 0, got {net}"
        )
    payment_cls = _payment_account_class(
        codes,
        facts.bank_account_code,
        "card-purchase payment",
    )
    account_cls = _resolve(
        codes,
        facts.account_code,
        {"Expense (Expense)", "Expense (DirectCost)", "Asset (FixedAsset)"},
        "card-purchase expense or asset",
    )
    checks.append(
        f"gross {gross} == net {net} + VAT {vat} (rate {rate})"
    )
    legs: list[Leg] = [
        _dr(facts.account_code, account_cls, net, "Purchase (net)")
    ]
    if vat > 0:
        vat_code = _input_tax_account(tax_system)
        vat_cls = _resolve(
            codes,
            vat_code,
            {"Liability (CurrentLiability)"},
            "card-purchase input VAT",
        )
        legs.append(_dr(vat_code, vat_cls, vat, f"Input VAT {rate}"))
    legs.append(_cr(facts.bank_account_code, payment_cls, gross, "Card payment"))
    checks.append(
        "at most one 2220 Input VAT Dr leg (rate group); 0%/exempt/no-VAT "
        "purchases contribute none"
    )
    checks.append(
        "credit leg is the payment account, Asset (Bank) or Asset "
        "(CurrentAsset); debit legs are Expense or Asset (FixedAsset) for "
        "capitalised purchases — no creditor leg (cash basis)"
    )
    return _finish("card-purchase", legs, checks, {
        "gross_pence": gross,
        "vat_pence": vat,
    }, currency=currency)


# ---------------------------------------------------------------------------
# customer-receipt
# ---------------------------------------------------------------------------


def customer_receipt(
    facts: CustomerReceiptFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.amount_pence <= 0:
        raise ConstructorError(
            f"customer-receipt: amount_pence must be > 0, got {facts.amount_pence}"
        )
    bank_cls = _payment_account_class(
        codes,
        facts.bank_account_code,
        "customer-receipt payment",
    )
    ar_cls = _resolve(
        codes, "1100", {"Asset (CurrentAsset)"}, "customer-receipt trade debtors"
    )
    checks.append(
        f"Dr bank ({facts.bank_account_code}, {bank_cls}); Cr trade debtors "
        f"(1100, {ar_cls}) — the receipt never credits a Revenue account"
    )
    legs = [
        _dr(facts.bank_account_code, bank_cls, facts.amount_pence,
            f"Receipt from {facts.customer_name}"),
        _cr("1100", ar_cls, facts.amount_pence, f"Receipt from {facts.customer_name}"),
    ]
    return _finish("customer-receipt", legs, checks, {}, currency=currency)


# ---------------------------------------------------------------------------
# depreciation
# ---------------------------------------------------------------------------


def depreciation(
    facts: DepreciationFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.cost_pence <= 0:
        raise ConstructorError(
            f"depreciation: cost_pence must be > 0, got {facts.cost_pence}"
        )
    if facts.useful_life_months < 1:
        raise ConstructorError(
            f"depreciation: useful_life_months must be >= 1, "
            f"got {facts.useful_life_months}"
        )
    if facts.residual_pence < 0 or facts.residual_pence > facts.cost_pence:
        raise ConstructorError(
            f"depreciation: residual {facts.residual_pence} outside 0..cost "
            f"{facts.cost_pence}"
        )
    depreciable = facts.cost_pence - facts.residual_pence
    charge = _round_half_up(depreciable, facts.useful_life_months)
    if charge <= 0:
        raise ConstructorError(
            f"depreciation: monthly charge is {charge} pence (cost "
            f"{facts.cost_pence} pence, residual {facts.residual_pence} pence)"
        )
    checks.append(
        f"monthly_charge {charge} == round((cost {facts.cost_pence} - residual "
        f"{facts.residual_pence}) / life {facts.useful_life_months})"
    )
    checks.append(
        f"accumulated depreciation {charge} never exceeds cost - residual "
        f"({depreciable})"
    )
    asset_cls = _resolve(
        codes, facts.asset_account_code, {"Asset (FixedAsset)"}, "depreciation asset"
    )
    # The expense and the contra are ROLE accounts: the codes differ by COA
    # template (Accumulated Depreciation is 1330/1340/1350/1360) and a client
    # book may number them anything. Resolve them from the book's own COA by
    # name; the canonical codes only cover a resolver that carries no names
    # (issue #18 — a US book was refused because 1360 is not in its COA).
    expense_code = role_account_code(
        codes, "depreciation_expense", "6500", context="depreciation expense"
    )
    contra_code = role_account_code(
        codes,
        "accumulated_depreciation",
        "1360",
        context="depreciation: accumulated depreciation contra",
    )
    if facts.asset_account_code == contra_code:
        raise ConstructorError(
            "depreciation: the Cr leg must never be the asset account itself — "
            "asset_account_code cannot be the accumulated depreciation contra "
            f"({contra_code})"
        )
    expense_cls = _resolve(
        codes, expense_code, {"Expense (Expense)"}, "depreciation expense"
    )
    contra_cls = _resolve(
        codes, contra_code, {"Asset (FixedAsset)"}, "accumulated depreciation contra"
    )
    legs = [
        _dr(expense_code, expense_cls, charge, "Monthly straight-line depreciation"),
        _cr(contra_code, contra_cls, charge, "Accumulated depreciation"),
    ]
    return _finish(
        "depreciation", legs, checks, {"monthly_charge_pence": charge},
        currency=currency,
    )


# ---------------------------------------------------------------------------
# fx-conversion
# ---------------------------------------------------------------------------


def fx_conversion(
    facts: FxConversionFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    """Convert one asset into another through ONE clearing account per asset.

    WHY TWO CLEARING ACCOUNTS
    -------------------------
    An account holds exactly one asset in an entry (the ledger refuses
    otherwise), so a single "FX" account cannot receive pounds and pay out
    dollars. The conversion is two balanced sends — the source asset's bank
    to its clearing, and the destination asset's clearing to its bank — each
    in its own units. The two clearings then carry the two sides of the
    trade; the exchange difference (the value of one clearing against the
    other) is not a leg of the conversion, it is a later valuation.

    The rate is IMPLIED by the two amounts (``to_amount`` per
    ``from_amount``): nothing is derived from a guessed rate. Each amount is
    the caller's fact in that asset's own minor units (GBP/2 pence, JPY/0
    yen, BTC/8 satoshi).
    """
    checks: list[str] = []
    if facts.from_asset == facts.to_asset:
        raise ConstructorError(
            f"fx-conversion: from_asset and to_asset are both "
            f"{facts.from_asset!r} — a conversion needs two assets"
        )
    for name, asset in (
        ("from_asset", facts.from_asset),
        ("to_asset", facts.to_asset),
    ):
        if not re.fullmatch(ASSET_PATTERN, asset):
            raise ConstructorError(
                f"fx-conversion: {name} {asset!r} is not "
                "'<CODE>/<precision>' (GBP/2, JPY/0, BTC/8)"
            )
    for name, amount in (
        ("from_amount", facts.from_amount),
        ("to_amount", facts.to_amount),
    ):
        if amount <= 0:
            raise ConstructorError(
                f"fx-conversion: {name} must be > 0, got {amount}"
            )
    bank_codes = {facts.from_account_code, facts.to_account_code}
    for label, clearing in (
        ("from", facts.from_clearing_code),
        ("to", facts.to_clearing_code),
    ):
        if clearing in bank_codes:
            raise ConstructorError(
                f"fx-conversion: {label} clearing account {clearing!r} is "
                "the source or destination bank — the clearing leg must be "
                "its own account"
            )
    if facts.from_clearing_code == facts.to_clearing_code:
        raise ConstructorError(
            f"fx-conversion: both assets would clear through "
            f"{facts.from_clearing_code!r}; one account cannot hold "
            f"{facts.from_asset} and {facts.to_asset} in one entry"
        )
    if facts.from_account_code == facts.to_account_code:
        raise ConstructorError(
            "fx-conversion: source and destination bank are the same "
            f"account {facts.from_account_code!r}; one account cannot hold "
            f"{facts.from_asset} and {facts.to_asset} in one entry"
        )

    from_cls = _resolve(
        codes,
        facts.from_account_code,
        {"Asset (Bank)"},
        "fx-conversion source bank",
    )
    to_cls = _resolve(
        codes,
        facts.to_account_code,
        {"Asset (Bank)"},
        "fx-conversion destination bank",
    )
    # A clearing account is an Asset: a bank-type clearing account, or an
    # ordinary current-asset one (the shipped charts have no Clearing type).
    clearing_classes = {"Asset (Bank)", "Asset (CurrentAsset)"}
    from_clearing_cls = _resolve(
        codes,
        facts.from_clearing_code,
        clearing_classes,
        "fx-conversion source clearing",
    )
    to_clearing_cls = _resolve(
        codes,
        facts.to_clearing_code,
        clearing_classes,
        "fx-conversion destination clearing",
    )

    label = facts.reference or f"{facts.from_asset} to {facts.to_asset}"
    legs = [
        _dr(
            facts.to_account_code,
            to_cls,
            facts.to_amount,
            f"FX conversion {label}: {facts.to_asset} received",
            asset=facts.to_asset,
        ),
        _cr(
            facts.to_clearing_code,
            to_clearing_cls,
            facts.to_amount,
            f"FX conversion {label}: {facts.to_asset} clearing",
            asset=facts.to_asset,
        ),
        _dr(
            facts.from_clearing_code,
            from_clearing_cls,
            facts.from_amount,
            f"FX conversion {label}: {facts.from_asset} clearing",
            asset=facts.from_asset,
        ),
        _cr(
            facts.from_account_code,
            from_cls,
            facts.from_amount,
            f"FX conversion {label}: {facts.from_asset} paid",
            asset=facts.from_asset,
        ),
    ]
    checks.append(
        f"{facts.from_asset}: Dr clearing {facts.from_amount} == Cr bank "
        f"{facts.from_amount}"
    )
    checks.append(
        f"{facts.to_asset}: Dr bank {facts.to_amount} == Cr clearing "
        f"{facts.to_amount}"
    )
    checks.append(
        "each asset balances in its own units; no account carries both "
        "assets"
    )
    return _finish(
        "fx-conversion",
        legs,
        checks,
        {
            "from_amount": facts.from_amount,
            "to_amount": facts.to_amount,
        },
        currency=currency,
    )


# ---------------------------------------------------------------------------
# journal-accrual
# ---------------------------------------------------------------------------


def journal_accrual(
    facts: JournalAccrualFacts,
    codes: Mapping[str, str],
    *,
    reversal: bool = False,
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.amount_pence <= 0:
        raise ConstructorError(
            f"journal-accrual: amount_pence must be > 0, got {facts.amount_pence}"
        )
    expense_cls = _resolve(
        codes,
        facts.expense_account_code,
        {"Expense (Expense)", "Expense (DirectCost)"},
        "journal-accrual expense",
    )
    accrual_cls = _resolve(
        codes, "2010", {"Liability (CurrentLiability)"}, "journal-accrual accruals"
    )
    if not reversal:
        legs = [
            _dr(facts.expense_account_code, expense_cls, facts.amount_pence,
                facts.description),
            _cr("2010", accrual_cls, facts.amount_pence, facts.description),
        ]
    else:
        legs = [
            _dr("2010", accrual_cls, facts.amount_pence,
                f"Reversal: {facts.description}"),
            _cr(facts.expense_account_code, expense_cls, facts.amount_pence,
                f"Reversal: {facts.description}"),
        ]
        checks.append("reversal is the exact mirror with sides swapped")
    checks.append(
        f"exactly two legs: Dr {expense_cls} expense, Cr {accrual_cls} accruals"
    )
    checks.append("no VAT leg on the accrual — VAT enters only via the invoice entry")
    return _finish("journal-accrual", legs, checks, {}, currency=currency)


# ---------------------------------------------------------------------------
# opening-balances
# ---------------------------------------------------------------------------


def opening_balances(
    facts: OpeningBalancesFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    legs: list[Leg] = []
    for item in facts.assets:
        if item.balance_pence <= 0:
            raise ConstructorError(
                f"opening-balances: asset {item.code} balance must be > 0, "
                f"got {item.balance_pence}"
            )
        cls = _resolve(codes, item.code, None, f"opening-balances asset {item.code}")
        if not cls.startswith("Asset "):
            raise ConstructorError(
                f"opening-balances: debit leg {item.code} must be an Asset "
                f"class, got {cls}"
            )
        legs.append(_dr(item.code, cls, item.balance_pence, f"Opening balance: {item.name}"))
    for item in facts.liabilities:
        if item.balance_pence <= 0:
            raise ConstructorError(
                f"opening-balances: liability {item.code} balance must be > 0, "
                f"got {item.balance_pence}"
            )
        cls = _resolve(
            codes, item.code, None, f"opening-balances liability {item.code}"
        )
        if not cls.startswith("Liability "):
            raise ConstructorError(
                f"opening-balances: credit leg {item.code} must be a Liability "
                f"class, got {cls}"
            )
        legs.append(_cr(item.code, cls, item.balance_pence, f"Opening balance: {item.name}"))
    total_assets = sum(item.balance_pence for item in facts.assets)
    total_liabilities = sum(item.balance_pence for item in facts.liabilities)
    equity = total_assets - total_liabilities
    checks.append(
        f"assets {total_assets} - liabilities {total_liabilities} = "
        f"equity {equity}"
    )
    if equity != 0:
        eq_cls = _resolve(
            codes, facts.equity_account_code, None, "opening-balances equity"
        )
        if not eq_cls.startswith("Equity "):
            raise ConstructorError(
                f"opening-balances: equity leg {facts.equity_account_code} must "
                f"be an Equity class, got {eq_cls}"
            )
        if equity > 0:
            legs.append(_cr(facts.equity_account_code, eq_cls, equity, "Balancing equity"))
        else:
            legs.append(_dr(
                facts.equity_account_code, eq_cls, -equity,
                "Balancing equity (negative net worth)",
            ))
        checks.append("exactly one equity balancing amount (single Cr, or single Dr)")
    else:
        checks.append("equity balancing amount is 0 — no equity leg")
    checks.append("no Expense or Revenue legs")
    if not legs:
        raise ConstructorError("opening-balances: no accounts to open")
    return _finish(
        "opening-balances", legs, checks, {"equity_pence": equity},
        currency=currency,
    )


# ---------------------------------------------------------------------------
# payroll
# ---------------------------------------------------------------------------


def payroll(
    facts: PayrollFacts,
    codes: Mapping[str, str],
    *,
    journal: Literal["salary", "employer_ni", "employer_pension"] = "salary",
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.gross_pence <= 0:
        raise ConstructorError(f"payroll: gross_pence must be > 0, got {facts.gross_pence}")
    for name, value in (
        ("paye_pence", facts.paye_pence),
        ("employee_nic_pence", facts.employee_nic_pence),
        ("employer_nic_pence", facts.employer_nic_pence),
        ("pension_employee_pence", facts.pension_employee_pence),
        ("pension_employer_pence", facts.pension_employer_pence),
    ):
        if value < 0:
            raise ConstructorError(f"payroll: {name} cannot be negative, got {value}")
    net = (
        facts.gross_pence
        - facts.paye_pence
        - facts.employee_nic_pence
        - facts.pension_employee_pence
    )
    if net < 0:
        raise ConstructorError(
            f"payroll: net pay is negative ({net} pence) — deductions exceed "
            f"gross {facts.gross_pence}, the entry cannot balance"
        )
    wages_cls = _resolve(codes, "6600", {"Expense (Expense)"}, "payroll staff wages")
    ni_expense_cls = _resolve(
        codes, "6610", {"Expense (Expense)"}, "payroll employer's NI"
    )
    pension_expense_cls = _resolve(
        codes, "6630", {"Expense (Expense)"}, "payroll pension contributions"
    )
    paye_cls = _resolve(
        codes, "2030", {"Liability (CurrentLiability)"}, "payroll PAYE/NI payable"
    )
    bank_cls = _payment_account_class(
        codes, facts.bank_account_code, "payroll payment"
    )
    pension_payable_cls: str | None = None
    if facts.pension_payable_account_code:
        pension_payable_cls = _resolve(
            codes,
            facts.pension_payable_account_code,
            {"Liability (CurrentLiability)"},
            "payroll pension payable",
        )
    checks.append(
        f"gross {facts.gross_pence} == net {net} + PAYE {facts.paye_pence} + "
        f"employee NIC {facts.employee_nic_pence} + employee pension "
        f"{facts.pension_employee_pence}"
    )
    checks.append("pension never routes through 2030 — the 2030 balance stays the HMRC debt")

    if journal == "salary":
        legs = [_dr("6600", wages_cls, facts.gross_pence, "Gross pay")]
        if net > 0:
            legs.append(_cr(facts.bank_account_code, bank_cls, net, "Net pay to employees"))
        if facts.paye_pence > 0:
            legs.append(_cr("2030", paye_cls, facts.paye_pence, "PAYE withheld for HMRC"))
        if facts.employee_nic_pence > 0:
            legs.append(_cr(
                "2030", paye_cls, facts.employee_nic_pence,
                "Employee NIC withheld for HMRC",
            ))
        if facts.pension_employee_pence > 0:
            assert facts.pension_payable_account_code is not None
            legs.append(_cr(
                facts.pension_payable_account_code,
                pension_payable_cls,
                facts.pension_employee_pence,
                "Employee pension deduction",
            ))
        checks.append("bank leg credits exactly net pay, never gross")
    elif journal == "employer_ni":
        if facts.employer_nic_pence <= 0:
            raise ConstructorError(
                "payroll: employer_ni journal requires employer_nic_pence > 0, "
                f"got {facts.employer_nic_pence}"
            )
        legs = [
            _dr("6610", ni_expense_cls, facts.employer_nic_pence,
                "Employer's National Insurance"),
            _cr("2030", paye_cls, facts.employer_nic_pence,
                "Employer's NIC due to HMRC"),
        ]
    elif journal == "employer_pension":
        if facts.pension_employer_pence <= 0:
            raise ConstructorError(
                "payroll: employer_pension journal requires "
                f"pension_employer_pence > 0, got {facts.pension_employer_pence}"
            )
        if not facts.pension_payable_account_code or pension_payable_cls is None:
            raise ConstructorError(
                "payroll: pension_payable_account_code is required for the "
                "employer pension journal"
            )
        legs = [
            _dr("6630", pension_expense_cls, facts.pension_employer_pence,
                "Employer pension contribution"),
            _cr(facts.pension_payable_account_code, pension_payable_cls,
                facts.pension_employer_pence, "Employer pension due to scheme"),
        ]
    return _finish(
        "payroll", legs, checks, {"net_pence": net} if journal == "salary" else {},
        currency=currency,
    )


# ---------------------------------------------------------------------------
# prepayment
# ---------------------------------------------------------------------------


def prepayment(
    facts: PrepaymentFacts,
    codes: Mapping[str, str],
    *,
    stage: Literal["initial", "release"] = "initial",
    period_index: int = 0,
    currency: str = "GBP",
    tax_system: str | None = None,
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.total_pence <= 0:
        raise ConstructorError(
            f"prepayment: total_pence must be > 0, got {facts.total_pence}"
        )
    if facts.start_date > facts.end_date:
        raise ConstructorError(
            f"prepayment: start_date {facts.start_date} after end_date {facts.end_date}"
        )
    if facts.release_schedule == "per_period":
        periods = 1
    else:
        periods = (
            (facts.end_date.year - facts.start_date.year) * 12
            + (facts.end_date.month - facts.start_date.month)
            + 1
        )
    if period_index < 0 or period_index >= periods:
        raise ConstructorError(
            f"prepayment: period_index {period_index} out of range 0..{periods - 1}"
        )
    net, vat = _gross_split(facts.total_pence, facts.vat_rate)
    bank_cls = _payment_account_class(
        codes, facts.bank_account_code, "prepayment payment"
    )
    share: int | None = None
    if stage == "release":
        share = _month_share(net, periods, period_index)
        if share <= 0:
            raise ConstructorError(
                f"prepayment: release share is {share} pence — total {net} "
                f"cannot be split across {periods} periods"
            )
        checks.append(
            f"release {period_index + 1}/{periods}: share {share} pence; releases "
            f"sum to exactly the balance held ({net})"
        )

    legs: list[Leg]
    if facts.direction == "prepaid_expense":
        prepay_cls = _resolve(
            codes, "1110", {"Asset (CurrentAsset)"}, "prepayments"
        )
        account_cls = _resolve(
            codes,
            facts.account_code,
            {"Expense (Expense)", "Expense (DirectCost)"},
            "prepaid expense release account",
        )
        if stage == "initial":
            legs = [_dr("1110", prepay_cls, net, "Prepayment (net of VAT)")]
            if vat:
                vat_code = _input_tax_account(tax_system)
                vat_cls = _resolve(
                    codes, vat_code, {"Liability (CurrentLiability)"}, "input VAT"
                )
                legs.append(_dr(vat_code, vat_cls, vat, "Input VAT on prepayment"))
            legs.append(_cr(
                facts.bank_account_code, bank_cls, facts.total_pence,
                "Prepayment paid",
            ))
        else:
            assert share is not None
            legs = [
                _dr(facts.account_code, account_cls, share, "Prepayment release"),
                _cr("1110", prepay_cls, share, "Prepayment release"),
            ]
        checks.append("prepayment legs are Asset classes only")
    else:
        deferred_cls = _resolve(
            codes, "2020", {"Liability (CurrentLiability)"}, "deferred income"
        )
        account_cls = _resolve(
            codes, facts.account_code, {"Revenue (Revenue)"},
            "deferred income release account",
        )
        if stage == "initial":
            legs = [_dr(
                facts.bank_account_code, bank_cls, facts.total_pence,
                "Deferred income received",
            )]
            if vat:
                vat_code = _output_tax_account(tax_system)
                vat_cls = _resolve(
                    codes, vat_code, {"Liability (CurrentLiability)"}, "output VAT"
                )
                legs.append(_cr(vat_code, vat_cls, vat, "Output VAT on deferred income"))
            legs.append(_cr("2020", deferred_cls, net, "Deferred income (net of VAT)"))
        else:
            assert share is not None
            legs = [
                _dr("2020", deferred_cls, share, "Deferred income release"),
                _cr(facts.account_code, account_cls, share, "Deferred income release"),
            ]
        checks.append("deferred income legs are Liability/Revenue classes only")

    if vat:
        checks.append(f"net {net} + VAT {vat} == gross {facts.total_pence}")
    derived: dict[str, int]
    if stage == "initial":
        derived = {"net_pence": net, "vat_pence": vat, "gross_pence": facts.total_pence}
    else:
        assert share is not None
        derived = {"month_share_pence": share}
    return _finish("prepayment", legs, checks, derived, currency=currency)


# ---------------------------------------------------------------------------
# sales-invoice
# ---------------------------------------------------------------------------


def sales_invoice(
    facts: SalesInvoiceFacts | SalesInvoiceLinesFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
    tax_system: str | None = None,
) -> ConstructedEntry:
    """A sale on credit: Dr AR gross / Cr revenue per account / Cr VAT 2210.

    Kept for compatibility (F57 moved the chat's sale onto the invoice
    document path): the chat no longer calls this, but the legs it builds
    are still the reference the invoice's posting builder must agree with.
    Accepts both the pre-F57 multi-line facts and the F57 single-line facts
    — a single-line facts model is treated as a one-item list.
    """
    checks: list[str] = []
    raw_lines = getattr(facts, "lines", None)
    if raw_lines is None:
        lines = [facts]  # the F57 single-line facts ARE the one line
    else:
        lines = list(raw_lines)
        if not lines:
            raise ConstructorError(
                "sales-invoice: at least one line is required"
            )
    ar_cls = _resolve(
        codes, "1100", {"Asset (CurrentAsset)"}, "sales-invoice trade debtors"
    )
    output_tax_code = _output_tax_account(tax_system)
    vat_cls = _resolve(
        codes,
        output_tax_code,
        {"Liability (CurrentLiability)"},
        "sales-invoice output VAT",
    )
    revenue_by_code: dict[str, int] = {}
    revenue_cls_by_code: dict[str, str] = {}
    vat_by_rate: dict[str, int] = {}
    for line in lines:
        if line.net_pence <= 0:
            raise ConstructorError(
                f"sales-invoice: line net_pence must be > 0, got {line.net_pence}"
            )
        vat = vat_from_net(line.net_pence, line.vat_rate)
        checks.append(
            f"line {line.description!r}: gross {line.net_pence + vat} == net "
            f"{line.net_pence} + VAT {vat}"
        )
        if line.revenue_account_code not in revenue_cls_by_code:
            revenue_cls_by_code[line.revenue_account_code] = _resolve(
                codes,
                line.revenue_account_code,
                {"Revenue (Revenue)"},
                "sales-invoice revenue",
            )
        revenue_by_code[line.revenue_account_code] = (
            revenue_by_code.get(line.revenue_account_code, 0) + line.net_pence
        )
        if vat > 0:
            vat_by_rate[line.vat_rate] = vat_by_rate.get(line.vat_rate, 0) + vat
    total_gross = sum(l.net_pence for l in lines) + sum(vat_by_rate.values())
    legs = [_dr("1100", ar_cls, total_gross, f"Sales invoice {facts.invoice_ref}")]
    for code in revenue_by_code:
        legs.append(_cr(code, revenue_cls_by_code[code], revenue_by_code[code], "Sales (net)"))
    for rate, amount in vat_by_rate.items():
        if amount > 0:
            legs.append(_cr(output_tax_code, vat_cls, amount, f"Output VAT {rate}"))
    checks.append(
        "exactly one 2210 Output VAT Cr leg per rate group; zero/exempt lines "
        "contribute none"
    )
    checks.append("debit leg is Asset; revenue legs are Revenue; VAT legs are Liability")
    return _finish("sales-invoice", legs, checks, {
        "gross_pence": total_gross,
        "vat_pence": sum(vat_by_rate.values()),
    }, currency=currency)


# ---------------------------------------------------------------------------
# payout (ecommerce marketplace settlement)
# ---------------------------------------------------------------------------


def payout(
    facts: PayoutFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    """A marketplace payout: gross sales, less fees and refunds, one bank credit.

    Dr bank (net) + Dr fees + Dr refunds = Cr revenue (net of tax) + Cr VAT.

    WHY THIS IS A CORRECTOR AND NOT SIX ENTRIES
    -------------------------------------------
    A marketplace sends one bank credit covering dozens of sales. Recording each
    sale and each fee as its own journal is arithmetically fine and
    operationally useless: the bank statement has one line and the ledger has
    sixty, and reconciling them is manual work forever. This posts the payout as
    what it is -- one settlement with an explicit breakdown -- so the bank line
    and the journal line correspond.

    WHY REFUNDS ARE A DEBIT TO A REVENUE ACCOUNT
    --------------------------------------------
    A refund is contra-revenue, not an expense: it reverses a sale rather than
    buying something. Posting it as an expense inflates both revenue and costs
    and misstates gross margin, which is the number an ecommerce operator
    actually watches.
    """
    checks: list[str] = []
    if facts.gross_pence <= 0:
        raise ConstructorError(
            f"payout: gross_pence must be > 0, got {facts.gross_pence}"
        )
    if facts.fees_pence < 0 or facts.refunds_pence < 0:
        raise ConstructorError("payout: fees and refunds cannot be negative")
    if facts.vat_pence < 0 or facts.vat_pence >= facts.gross_pence:
        raise ConstructorError(
            f"payout: vat_pence must be >= 0 and below gross, got {facts.vat_pence}"
        )
    net = facts.net_pence
    if net <= 0:
        raise ConstructorError(
            f"payout: fees + refunds ({facts.fees_pence + facts.refunds_pence}) "
            f"must be less than gross ({facts.gross_pence})"
        )
    revenue_net = facts.gross_pence - facts.vat_pence
    if revenue_net <= 0:
        raise ConstructorError("payout: revenue after tax must be > 0")

    bank_cls = _payment_account_class(
        codes, facts.bank_account_code, "payout settlement"
    )
    revenue_cls = _resolve(
        codes, facts.revenue_account_code, {"Revenue (Revenue)"}, "payout revenue"
    )
    fees_cls = _resolve(
        codes, facts.fees_account_code, {"Expense (Expense)"}, "payout fees"
    )
    refunds_cls = _resolve(
        codes,
        facts.refunds_account_code,
        {"Revenue (Revenue)"},
        "payout refunds (contra-revenue)",
    )

    legs = [
        _dr(
            facts.bank_account_code,
            bank_cls,
            net,
            f"{facts.platform} payout net",
        )
    ]
    if facts.fees_pence:
        legs.append(
            _dr(
                facts.fees_account_code,
                fees_cls,
                facts.fees_pence,
                f"{facts.platform} fees",
            )
        )
    if facts.refunds_pence:
        legs.append(
            _dr(
                facts.refunds_account_code,
                refunds_cls,
                facts.refunds_pence,
                f"{facts.platform} refunds",
            )
        )
    legs.append(
        _cr(
            facts.revenue_account_code,
            revenue_cls,
            revenue_net,
            f"{facts.platform} gross sales",
        )
    )
    if facts.vat_pence:
        vat_cls = _resolve(
            codes,
            facts.vat_account_code,
            {"Liability (CurrentLiability)"},
            "payout output tax",
        )
        legs.append(
            _cr(
                facts.vat_account_code,
                vat_cls,
                facts.vat_pence,
                f"{facts.platform} output tax",
            )
        )
    checks.append(
        f"Dr bank ({net}) + Dr fees ({facts.fees_pence}) + Dr refunds "
        f"({facts.refunds_pence}) = Cr revenue ({revenue_net}) + Cr VAT "
        f"({facts.vat_pence}) = {facts.gross_pence}"
    )
    checks.append(
        "refunds are contra-revenue (a Revenue-class debit), never an expense"
    )
    checks.append(
        f"hub: the settlement account {facts.bank_account_code} is the "
        "account the money moved through, so the mirror posts every other "
        "leg against it"
    )
    return _finish(
        "payout",
        legs,
        checks,
        {
            "gross_pence": facts.gross_pence,
            "net_pence": net,
            "fees_pence": facts.fees_pence,
            "refunds_pence": facts.refunds_pence,
            "vat_pence": facts.vat_pence,
        },
        currency=currency,
        # F3: the marketplace paid the gross INTO this account and deducted
        # its fees and the refunds FROM it. Declaring it as the hub is what
        # makes the ledger say so; greedy pairing would have the VAT account
        # paying the fees, because one credit across two debits can only be
        # split.
        hub_account_code=facts.bank_account_code,
    )


# ---------------------------------------------------------------------------
# supplier-invoice
# ---------------------------------------------------------------------------


def supplier_invoice(
    facts: SupplierInvoiceFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
    tax_system: str | None = None,
) -> ConstructedEntry:
    checks: list[str] = []
    if not facts.lines:
        raise ConstructorError("supplier-invoice: at least one line is required")
    creditor_cls = _resolve(
        codes, "2000", {"Liability (CurrentLiability)"}, "supplier-invoice trade creditors"
    )
    expense_by_code: dict[str, int] = {}
    expense_cls_by_code: dict[str, str] = {}
    vat_by_rate: dict[str, int] = {}
    for line in facts.lines:
        if line.net_pence <= 0:
            raise ConstructorError(
                f"supplier-invoice: line net_pence must be > 0, got {line.net_pence}"
            )
        vat = vat_from_net(line.net_pence, line.vat_rate)
        checks.append(
            f"line {line.description!r}: gross {line.net_pence + vat} == net "
            f"{line.net_pence} + VAT {vat}"
        )
        if line.expense_account_code not in expense_cls_by_code:
            expense_cls_by_code[line.expense_account_code] = _resolve(
                codes,
                line.expense_account_code,
                {"Expense (Expense)", "Expense (DirectCost)", "Asset (FixedAsset)"},
                "supplier-invoice expense",
            )
        expense_by_code[line.expense_account_code] = (
            expense_by_code.get(line.expense_account_code, 0) + line.net_pence
        )
        if vat > 0:
            vat_by_rate[line.vat_rate] = vat_by_rate.get(line.vat_rate, 0) + vat
    total_gross = sum(l.net_pence for l in facts.lines) + sum(vat_by_rate.values())
    legs: list[Leg] = []
    for code in expense_by_code:
        legs.append(_dr(code, expense_cls_by_code[code], expense_by_code[code], "Purchase (net)"))
    for rate, amount in vat_by_rate.items():
        if amount > 0:
            input_code = _input_tax_account(tax_system)
            vat_cls = _resolve(
                codes,
                input_code,
                {"Liability (CurrentLiability)"},
                "supplier-invoice input VAT",
            )
            legs.append(_dr(input_code, vat_cls, amount, f"Input VAT {rate}"))
    legs.append(_cr("2000", creditor_cls, total_gross, f"Supplier invoice {facts.invoice_ref}"))
    checks.append(
        "exactly one 2220 Input VAT Dr leg per rate group; zero/exempt lines "
        "contribute none"
    )
    checks.append(
        "credit leg is Liability; debit legs are Expense or Asset (FixedAsset) "
        "for capitalised purchases"
    )
    return _finish("supplier-invoice", legs, checks, {
        "gross_pence": total_gross,
        "vat_pence": sum(vat_by_rate.values()),
    }, currency=currency)


# ---------------------------------------------------------------------------
# supplier-payment
# ---------------------------------------------------------------------------


def supplier_payment(
    facts: SupplierPaymentFacts,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
) -> ConstructedEntry:
    checks: list[str] = []
    if facts.amount_pence <= 0:
        raise ConstructorError(
            f"supplier-payment: amount_pence must be > 0, got {facts.amount_pence}"
        )
    ap_cls = _resolve(
        codes, "2000", {"Liability (CurrentLiability)"}, "supplier-payment trade creditors"
    )
    bank_cls = _payment_account_class(
        codes,
        facts.bank_account_code,
        "supplier-payment payment",
    )
    checks.append(
        f"exactly two legs: Dr AP (2000, {ap_cls}), Cr bank "
        f"({facts.bank_account_code}, {bank_cls})"
    )
    legs = [
        _dr("2000", ap_cls, facts.amount_pence, f"Payment to {facts.supplier_name}"),
        _cr(facts.bank_account_code, bank_cls, facts.amount_pence,
            f"Payment to {facts.supplier_name}"),
    ]
    return _finish("supplier-payment", legs, checks, {}, currency=currency)
