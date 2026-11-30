"""Cash-basis recognition — the settlement view (Contract F64-1).

``entities.accounting_basis = 'cash'`` is a **timing** rule, not a second set of
books. The ledger stays accrual; this module recognises the same postings on the
date their trade balance settles, and never re-classifies anything (the accrual
P&L, trial balance and balance sheet are untouched).

The rule in one paragraph: a sales invoice (a transaction that debits trade
debtors 1100 and credits revenue) is recognised when a receipt (a transaction
that credits 1100 against a bank/cash account) settles it; a bill (credits 2000,
debits expense) is recognised when a payment (debits 2000, credits bank) settles
it. Receipts and payments are allocated FIFO per contact, oldest document first
(*Clayton's Case*, 1816). VAT lives on 2210/2200 and never in the P&L, so cash
revenue is the line net and a gross receipt can never drag VAT into revenue.
Transactions that already carry the cash leg (card purchases, cash sales,
payroll) are recognised at their own date. Everything else — accruals,
depreciation, prepayment releases, write-offs — is not cash: it is excluded and
disclosed.

Authorities: IRC §446(c)(1) / Reg. §1.451-1(a) and §1.461-4 (US cash method);
FRS 105 and ITTOIA 2005 s.25A-25F (UK); *Clayton's Case* (1816) 1 Mer 572 and
*Seymour v Pickett* [1905] 2 KB 715 (appropriation of payments). The named
limits travel in every payload (``LIMITS``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice
from src.models.transaction import Posting, Transaction
from src.validators.report import (
    CashBasisAmounts,
    CashBasisDisclosure,
    CashBasisExclusion,
    CashBasisFxExcluded,
    CashBasisLeg,
    CashBasisSettlement,
    CashBasisUnclassified,
    ProfitAndLossReport,
    ReportRunRequest,
)

AR_CODE = "1100"
AP_CODE = "2000"

_UNAPPLIED_RECEIPTS = SimpleNamespace(
    id=uuid.UUID("00000000-0000-0000-0000-0000000f0641"),
    code="unapplied_customer_receipts",
    name="Unapplied customer receipts",
    category="Revenue",
    type="Revenue",
)
_UNAPPLIED_PAYMENTS = SimpleNamespace(
    id=uuid.UUID("00000000-0000-0000-0000-0000000f0642"),
    code="unapplied_supplier_payments",
    name="Unapplied supplier payments",
    category="Expense",
    type="Expense",
)

LIMITS = [
    "mark_paid is all-or-nothing; partial settlement exists only where a receipt "
    "was recorded.",
    "Items routed through other balance-sheet accounts (prepayments, accruals, "
    "payroll liabilities) are recognised when their P&L leg posts, not when cash "
    "moves, because this ledger does not model their settlement.",
    "Foreign-currency rows posted before FX (no stored rate) are excluded, "
    "never converted; when any are present the report says it is incomplete. "
    "A row with a stored rate is posted in the entity's base currency and is "
    "recognised here like any other (F64-3).",
    "This is a timing view, not statutory accounts: capital purchases stay "
    "capitalised (FRS 105 would deduct them when paid) and depreciation is "
    "excluded (the US cash method allows it). EU statutory accounts are accrual.",
    "A mark_paid with no recorded receipt is a provisional settlement. When the "
    "cash is later recorded, revenue moves to the receipt date and the "
    "declaration settles nothing, so a period that rested on a declaration can "
    "restate.",
    "A foreign invoice settled through the settlement endpoint is recognised "
    "at its receipt, with the realised exchange gain/loss on that date. "
    "Supplier bills settled through the bill settlement endpoint (F64-3b-2) "
    "are recognised the same way; a bill paid at a later rate without an "
    "explicit settlement is still matched by the FIFO, so a difference on it "
    "is not recognised here. Unrealised period-end "
    "revaluations of receivables and payables (F64-3c/3c-2) and their "
    "reversals have no cash effect and are ignored by this view.",
    "Cash received beyond every document for a contact is recognised as income "
    "at the receipt date on the 'Unapplied customer receipts' line; a later "
    "document absorbs the same amount on the same date, moving the line but "
    "never the period total. Unapplied cash is NOT recognised while the report "
    "is incomplete — an unclassified trade movement may be the document it "
    "pays, and booking VAT-only cash as revenue is the error this report exists "
    "to avoid.",
    "Rows with no counterparty are matched within a single 'unknown' bucket per "
    "side. The bucket pools unrelated counterparties, which is a limit of the "
    "data, not an allocation rule: set the contact on the payment and the report "
    "matches it properly.",
]


class CashBasisError(Exception):
    """A cash-basis question the data cannot answer honestly."""

    status_code = 409
    code = "cash_basis_error"

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class ControlAccountMismatchError(CashBasisError):
    """Trade control account exists with the wrong category/type."""

    code = "cash_basis_control_account_mismatch"

    def __init__(self, code: str, expected: str, found: str) -> None:
        super().__init__(
            f"Cash-basis recognition needs account {code} to be {expected}; "
            f"this entity's chart has it as {found}. The trade movement cannot "
            "be classified, so no cash figure is computed."
        )


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass
class Leg:
    """A P&L leg of a document, signed in its own direction.

    Revenue: credit positive. Expense: debit positive. A credit note carries
    negative amounts.
    """

    account_id: uuid.UUID
    code: str
    name: str
    category: str
    type: str
    amount: int


@dataclass
class Recognition:
    """One amount recognised on one date, with its provenance."""

    account: Any
    amount: int
    date: date
    source: str  # receipt | payment | declared_paid | direct_cash | unapplied
    document: Optional["Document"] = None


@dataclass
class Portion:
    date: date
    amount: int
    source: str
    sequence: int


@dataclass
class Document:
    """A trade document on one side, with an absolute gross and a direction.

    ``direction`` is +1 when the transaction increases the trade balance (an
    invoice debits AR, a bill credits AP) and -1 when it reduces it (a credit
    note). Settlements carry the opposite sign of the documents they settle, so
    a receipt (which credits AR) never settles a credit note.
    """

    kind: str  # sales_invoice | sales_credit_note | bill | supplier_credit_note
    side: str  # AR | AP
    direction: int
    transaction_id: uuid.UUID
    date: date
    created_at: datetime
    contact_id: Optional[uuid.UUID]
    contact_name: Optional[str]
    reference: Optional[str]
    gross: int
    net_total: int
    legs: list[Leg]
    invoice_id: Optional[uuid.UUID] = None
    is_paid: bool = False
    paid_at: Optional[date] = None
    outstanding: int = 0
    portions: list[Portion] = field(default_factory=list)
    recognitions: list[Recognition] = field(default_factory=list)


@dataclass
class Settlement:
    kind: str  # receipt | payment | refund
    side: str
    direction: int  # -1 receipt/payment (reduces the balance), +1 refund
    transaction_id: uuid.UUID
    date: date
    created_at: datetime
    contact_id: Optional[uuid.UUID]
    contact_name: Optional[str]
    reference: Optional[str]
    amount: int
    remaining: int = 0
    # F64-3b — the invoice this settlement EXPLICITLY clears (None = the
    # ordinary contact/amount FIFO applies).
    invoice_id: Optional[uuid.UUID] = None
    # F64-3b-2 — the bill (a transaction) this payment explicitly clears.
    bill_transaction_id: Optional[uuid.UUID] = None


@dataclass
class Exclusion:
    account_code: str
    account_name: str
    amount: int
    count: int
    reason: str


@dataclass
class Unclassified:
    transaction_id: uuid.UUID
    reference: Optional[str]
    date: date
    ar_net: int
    ap_net: int
    reason: str


@dataclass
class CashBasisResult:
    transactions: list[Transaction]
    recognitions: list[Recognition]
    documents: list[Document]
    exclusions: list[Exclusion]
    unclassified: list[Unclassified]
    fx_excluded: list[CashBasisFxExcluded]
    unapplied: list[Recognition]
    complete: bool


# ---------------------------------------------------------------------------
# Integer arithmetic
# ---------------------------------------------------------------------------


def _half_up(numerator: int, denominator: int) -> int:
    """``round(numerator / denominator)`` half-up; denominator > 0, numerator >= 0."""
    return (2 * numerator + denominator) // (2 * denominator)


def _spread(delta: int, legs: list[Leg]) -> list[int]:
    """Spread ``delta`` over ``legs`` pro-rata to ``|amount|``, largest remainder.

    The returned amounts sum to exactly ``delta`` — no penny is created or lost —
    and ties break on the account code so two runs never disagree.
    """
    weights = [abs(leg.amount) for leg in legs]
    total = sum(weights)
    if total == 0:
        return [0 for _ in legs]
    raw = [weight * delta for weight in weights]
    base = [value // total for value in raw]
    remainders = [value - b * total for value, b in zip(raw, base)]
    units = delta - sum(base)
    order = sorted(range(len(legs)), key=lambda i: (-remainders[i], legs[i].code))
    for index in order[:units]:
        base[index] += 1
    return base


def _sign(value: int) -> int:
    return -1 if value < 0 else 1


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class CashBasisService:
    """The settlement-view engine (Contract F64-1)."""

    # -- loading -------------------------------------------------------

    @staticmethod
    async def _control_account(
        db: AsyncSession,
        entity: Entity,
        code: str,
        category: str,
        expected: set[str],
    ) -> Optional[Account]:
        result = await db.execute(
            select(Account).where(
                Account.entity_id == entity.id, Account.code == code
            )
        )
        account = result.scalars().first()
        if account is None:
            return None
        found = f"{account.category} ({account.type})"
        if account.category != category or account.type not in expected:
            raise ControlAccountMismatchError(
                code, f"{category} ({' / '.join(sorted(expected))})", found
            )
        return account

    @staticmethod
    async def _load_transactions(
        db: AsyncSession, entity_id: uuid.UUID, as_of: date
    ) -> list[Transaction]:
        stmt = (
            select(Transaction)
            .options(selectinload(Transaction.postings).selectinload(Posting.account))
            .where(
                Transaction.status.in_(("posted", "reversed")),
                func.coalesce(
                    Transaction.effective_date, func.date(Transaction.recorded_at)
                )
                <= as_of,
            )
            .order_by(
                func.coalesce(
                    Transaction.effective_date, func.date(Transaction.recorded_at)
                ),
                Transaction.created_at,
                Transaction.id,
            )
        )
        if entity_id is not None:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def _load_invoices(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> dict[uuid.UUID, Invoice]:
        stmt = (
            select(Invoice)
            .options(selectinload(Invoice.contact))
            .where(
                # A legacy invoice (entity NULL) settled under this entity
                # still has its journal scoped to the entity; including it
                # lets the allocation pin find its document. Its journal is
                # only iterated inside this entity's transaction set.
                or_(
                    Invoice.entity_id == entity_id,
                    Invoice.entity_id.is_(None),
                )
            )
        )
        invoices = list((await db.execute(stmt)).scalars().all())
        return {inv.transaction_id: inv for inv in invoices if inv.transaction_id}

    @staticmethod
    async def _load_contact_names(db: AsyncSession) -> dict[uuid.UUID, str]:
        result = await db.execute(select(Contact.id, Contact.name))
        return {
            row[0]: row[1]
            for row in result.all()
            if row[0] is not None and isinstance(row[1], str) and row[1].strip()
        }

    @staticmethod
    def _txn_date(txn: Transaction) -> date:
        if txn.effective_date is not None:
            return txn.effective_date
        return txn.recorded_at.date()

    # -- classification ------------------------------------------------

    @staticmethod
    def _legs(postings: list[Posting], category: str) -> list[Leg]:
        signed: dict[uuid.UUID, Leg] = {}
        for posting in postings:
            account = posting.account
            if account is None or account.category != category:
                continue
            if category == "Revenue":
                amount = posting.credit_amount - posting.debit_amount
            else:
                amount = posting.debit_amount - posting.credit_amount
            existing = signed.get(account.id)
            if existing is None:
                signed[account.id] = Leg(
                    account_id=account.id,
                    code=account.code,
                    name=account.name,
                    category=account.category,
                    type=account.type,
                    amount=amount,
                )
            else:
                existing.amount += amount
        return [leg for leg in signed.values() if leg.amount != 0]

    @staticmethod
    def _control_net(postings: list[Posting], account_id: Optional[uuid.UUID]) -> int:
        if account_id is None:
            return 0
        total = 0
        for posting in postings:
            if posting.account_id == account_id:
                total += posting.credit_amount - posting.debit_amount
        return total

    @classmethod
    def _classify(
        cls,
        txn: Transaction,
        ar_id: Optional[uuid.UUID],
        ap_id: Optional[uuid.UUID],
        invoices: dict[uuid.UUID, Invoice],
        contact_names: dict[uuid.UUID, str],
        allocations: Optional[dict[uuid.UUID, uuid.UUID]] = None,
        bill_allocations: Optional[dict[uuid.UUID, uuid.UUID]] = None,
    ) -> tuple[str, Any]:
        postings = list(txn.postings)
        ar_net = cls._control_net(postings, ar_id)
        ap_net = cls._control_net(postings, ap_id)
        has_cash = any(
            posting.account is not None and posting.account.type == "Bank"
            for posting in postings
        )
        revenue_legs = cls._legs(postings, "Revenue")
        expense_legs = cls._legs(postings, "Expense")
        revenue_net = sum(leg.amount for leg in revenue_legs)
        expense_net = sum(leg.amount for leg in expense_legs)
        txn_date = cls._txn_date(txn)
        invoice = invoices.get(txn.id)
        contact_name = (
            contact_names.get(txn.contact_id)
            if txn.contact_id is not None
            else None
        )

        def make_document(
            kind: str, side: str, direction: int, gross: int, legs: list[Leg]
        ) -> Document:
            paid = bool(
                invoice is not None
                and invoice.status == "paid"
                and invoice.paid_at is not None
            )
            doc = Document(
                kind=kind,
                side=side,
                direction=direction,
                transaction_id=txn.id,
                date=txn_date,
                created_at=txn.created_at,
                contact_id=txn.contact_id,
                contact_name=(
                    invoice.contact.name
                    if invoice is not None and invoice.contact is not None
                    else contact_name
                ),
                reference=(
                    invoice.reference
                    if invoice is not None and invoice.reference
                    else txn.reference
                ),
                gross=gross,
                net_total=sum(leg.amount for leg in legs),
                legs=legs,
                invoice_id=invoice.id if invoice is not None else None,
                is_paid=paid,
                paid_at=invoice.paid_at.date() if paid and invoice.paid_at else None,
            )
            doc.outstanding = doc.gross
            return doc

        def make_settlement(kind: str, side: str, direction: int, amount: int) -> Settlement:
            return Settlement(
                kind=kind,
                side=side,
                direction=direction,
                transaction_id=txn.id,
                date=txn_date,
                created_at=txn.created_at,
                contact_id=txn.contact_id,
                contact_name=contact_name,
                reference=txn.reference,
                amount=amount,
            )

        # F64-3b — an explicit allocation PINS this transaction to its
        # invoice. Its AR leg is the carrying amount being cleared; its own
        # P&L legs are the realised exchange difference, recognised on the
        # settlement date. This runs before FIFO: a receipt carrying a gain
        # leg looks like "cash + P&L" and would otherwise be unclassified.
        pinned_invoice_id = allocations.get(txn.id) if allocations else None
        if pinned_invoice_id is not None and ar_net != 0:
            trade = -ar_net
            if trade < 0:
                settlement = make_settlement("receipt", "AR", -1, -trade)
            else:
                settlement = make_settlement("refund", "AR", +1, trade)
            settlement.invoice_id = pinned_invoice_id
            return "pinned_settlement", (
                settlement,
                revenue_legs + expense_legs,
            )

        # F64-3b-2 — the AP mirror: an explicit bill allocation pins this
        # payment to its bill, so a base amount that differs from the
        # payable's carrying amount leaves no phantom unapplied remainder.
        pinned_bill_id = (
            bill_allocations.get(txn.id) if bill_allocations else None
        )
        if pinned_bill_id is not None and ap_net != 0:
            trade = ap_net
            if trade < 0:
                settlement = make_settlement("payment", "AP", -1, -trade)
            else:
                settlement = make_settlement("refund", "AP", +1, trade)
            settlement.bill_transaction_id = pinned_bill_id
            return "pinned_settlement", (
                settlement,
                revenue_legs + expense_legs,
            )

        # AR: trade = debit - credit  (an invoice debits AR).
        if ar_net != 0 and ap_net != 0:
            return "unclassified", (txn, ar_net, ap_net, "both AR and AP move")
        if ar_net != 0:
            trade = -ar_net
            if has_cash and not (revenue_legs or expense_legs):
                if trade < 0:
                    return "settlement", make_settlement("receipt", "AR", -1, -trade)
                return "settlement", make_settlement("refund", "AR", +1, trade)
            if not has_cash:
                if trade > 0 and revenue_legs and not expense_legs and revenue_net > 0:
                    doc = make_document("sales_invoice", "AR", +1, trade, revenue_legs)
                    if doc.net_total == 0:
                        return "unclassified", (
                            txn, ar_net, ap_net,
                            "a document with no net P&L leg (VAT only)",
                        )
                    return "document", doc
                if trade < 0 and revenue_legs and not expense_legs and revenue_net < 0:
                    doc = make_document(
                        "sales_credit_note", "AR", -1, -trade, revenue_legs
                    )
                    if doc.net_total == 0:
                        return "unclassified", (
                            txn, ar_net, ap_net,
                            "a document with no net P&L leg (VAT only)",
                        )
                    return "document", doc
                if trade < 0 and expense_legs and not revenue_legs:
                    return "write_off", (txn, expense_legs)
            return "unclassified", (
                txn,
                ar_net,
                ap_net,
                "AR movement with no cash leg and no unambiguous P&L leg",
            )
        # AP: trade = credit - debit  (a bill credits AP).
        if ap_net != 0:
            trade = ap_net
            if has_cash and not (revenue_legs or expense_legs):
                if trade < 0:
                    return "settlement", make_settlement("payment", "AP", -1, -trade)
                return "settlement", make_settlement("refund", "AP", +1, trade)
            if not has_cash:
                if trade > 0 and expense_legs and not revenue_legs and expense_net > 0:
                    doc = make_document("bill", "AP", +1, trade, expense_legs)
                    if doc.net_total == 0:
                        return "unclassified", (
                            txn, ar_net, ap_net,
                            "a document with no net P&L leg (VAT only)",
                        )
                    return "document", doc
                if trade < 0 and expense_legs and not revenue_legs and expense_net < 0:
                    doc = make_document(
                        "supplier_credit_note", "AP", -1, -trade, expense_legs
                    )
                    if doc.net_total == 0:
                        return "unclassified", (
                            txn, ar_net, ap_net,
                            "a document with no net P&L leg (VAT only)",
                        )
                    return "document", doc
            return "unclassified", (
                txn,
                ar_net,
                ap_net,
                "AP movement with no cash leg and no unambiguous P&L leg",
            )
        # No trade movement.
        if has_cash and (revenue_legs or expense_legs):
            return "direct_cash", (txn, revenue_legs + expense_legs)
        if revenue_legs or expense_legs:
            return "non_cash", (txn, revenue_legs + expense_legs)
        return "ignored", None

    # -- the whole derivation ------------------------------------------

    @classmethod
    async def recognise(
        cls,
        db: AsyncSession,
        entity: Entity,
        as_of: date,
    ) -> CashBasisResult:
        """Load the entity's rows and derive the settlement view."""
        ar = await cls._control_account(
            db, entity, AR_CODE, "Asset", {"CurrentAsset"}
        )
        ap = await cls._control_account(
            db, entity, AP_CODE, "Liability", {"CurrentLiability"}
        )
        transactions = await cls._load_transactions(db, entity.id, as_of)
        invoices = await cls._load_invoices(db, entity.id)
        contact_names = await cls._load_contact_names(db)
        allocations = await cls._load_settlement_allocations(db, entity.id)
        bill_allocations = await cls._load_bill_allocations(db, entity.id)
        ignored = await cls._load_revaluation_transaction_ids(db, entity.id)
        # Drop the unrealised pair from the rows the report carries too: the
        # disclosure's accrual column must not add an unrealised gain that
        # the cash recognitions deliberately exclude.
        transactions = [t for t in transactions if t.id not in ignored]
        return cls.derive(
            transactions=transactions,
            invoices=invoices,
            contact_names=contact_names,
            ar_id=ar.id if ar is not None else None,
            ap_id=ap.id if ap is not None else None,
            entity_currency=(getattr(entity, "currency", None) or "GBP").upper(),
            allocations=allocations,
            bill_allocations=bill_allocations,
            ignored_transaction_ids=ignored,
        )

    @staticmethod
    async def _load_revaluation_transaction_ids(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> set[uuid.UUID]:
        """F64-3c/3c-2 — the revaluation pairs have no cash effect (skip both).

        Both sides load: an AR pair (1100) and an AP pair (2000). An AP loss
        journal (DR 5910 / CR AP) would otherwise classify as a bill document
        and its reversal as a payment.
        """
        from src.models.bill_fx_revaluation import BillFxRevaluation
        from src.models.fx_revaluation import FxRevaluation

        ignored: set[uuid.UUID] = set()
        for model in (FxRevaluation, BillFxRevaluation):
            rows = (
                await db.execute(
                    select(model).where(
                        or_(
                            model.entity_id == entity_id,
                            model.entity_id.is_(None),
                        )
                    )
                )
            ).scalars().all()
            for row in rows:
                ignored.add(row.revaluation_transaction_id)
                ignored.add(row.reversal_transaction_id)
        return ignored

    @staticmethod
    async def _load_settlement_allocations(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> dict[uuid.UUID, uuid.UUID]:
        """F64-3b — receipt transaction → the invoice it explicitly clears."""
        from src.models.invoice import InvoiceSettlement

        rows = (
            await db.execute(
                select(InvoiceSettlement).where(
                    InvoiceSettlement.entity_id == entity_id
                )
            )
        ).scalars().all()
        return {row.transaction_id: row.invoice_id for row in rows}

    @staticmethod
    async def _load_bill_allocations(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> dict[uuid.UUID, uuid.UUID]:
        """F64-3b-2 — payment transaction → the bill it explicitly clears."""
        from src.models.bill_settlement import BillSettlement

        rows = (
            await db.execute(
                select(BillSettlement).where(
                    BillSettlement.entity_id == entity_id
                )
            )
        ).scalars().all()
        return {row.payment_transaction_id: row.bill_transaction_id for row in rows}

    @classmethod
    def derive(
        cls,
        *,
        transactions: list[Transaction],
        invoices: dict[uuid.UUID, Invoice],
        contact_names: dict[uuid.UUID, str],
        ar_id: Optional[uuid.UUID],
        ap_id: Optional[uuid.UUID],
        entity_currency: str,
        allocations: Optional[dict[uuid.UUID, uuid.UUID]] = None,
        bill_allocations: Optional[dict[uuid.UUID, uuid.UUID]] = None,
        ignored_transaction_ids: Optional[set[uuid.UUID]] = None,
    ) -> CashBasisResult:
        """The derivation itself — a pure function of rows (Contract F64-1 A).

        ``allocations`` (F64-3b) maps a receipt transaction to the invoice it
        explicitly settles; those receipts are pinned to that invoice instead
        of the contact/amount FIFO. ``bill_allocations`` (F64-3b-2) is the AP
        mirror: a payment transaction → the bill transaction it explicitly
        clears. ``ignored_transaction_ids`` (F64-3c) are
        entries with no cash effect at all — a period-end revaluation and its
        reversal — which a timing view neither recognises nor reports.
        """
        entity_currency = (entity_currency or "GBP").upper()
        fx_excluded: list[CashBasisFxExcluded] = []
        documents: list[Document] = []
        settlements: list[Settlement] = []
        direct_cash: list[Recognition] = []
        fx_realised: list[Recognition] = []
        exclusions: dict[tuple[str, str], Exclusion] = {}
        unclassified: list[Unclassified] = []

        for txn in transactions:
            if ignored_transaction_ids and txn.id in ignored_transaction_ids:
                # An unrealised revaluation (and its reversal) moved AR
                # against P&L with no cash: outside a settlement view.
                continue
            # F64-3: a foreign row is recognised when it carries a rate —
            # its postings are base, so the settlement view can read them.
            # Only a foreign row with NO rate (pre-FX legacy, or a document
            # that bypassed the gate) is excluded and disclosed.
            if (txn.currency or entity_currency).upper() != entity_currency and not getattr(
                txn, "exchange_rate_e8", None
            ):
                fx_excluded.append(
                    CashBasisFxExcluded(
                        kind="transaction",
                        id=txn.id,
                        reference=txn.reference,
                        currency=(txn.currency or "").upper(),
                        amount=txn.total_amount or 0,
                    )
                )
                continue
            kind, payload = cls._classify(
                txn,
                ar_id,
                ap_id,
                invoices,
                contact_names,
                allocations,
                bill_allocations,
            )
            if kind == "document":
                documents.append(payload)
            elif kind == "settlement":
                settlements.append(payload)
            elif kind == "pinned_settlement":
                settlement, pnl_legs = payload
                settlements.append(settlement)
                for leg in pnl_legs:
                    fx_realised.append(
                        Recognition(
                            account=SimpleNamespace(
                                id=leg.account_id,
                                code=leg.code,
                                name=leg.name,
                                category=leg.category,
                                type=leg.type,
                            ),
                            amount=leg.amount,
                            date=cls._txn_date(txn),
                            source="fx_realised",
                        )
                    )
            elif kind == "direct_cash":
                for leg in payload[1]:
                    direct_cash.append(
                        Recognition(
                            account=SimpleNamespace(
                                id=leg.account_id,
                                code=leg.code,
                                name=leg.name,
                                category=leg.category,
                                type=leg.type,
                            ),
                            amount=leg.amount,
                            date=cls._txn_date(txn),
                            source="direct_cash",
                        )
                    )
            elif kind in {"non_cash", "write_off"}:
                reason = "non_cash_journal" if kind == "non_cash" else "write_off"
                per_account: dict[str, tuple[str, int]] = {}
                for leg in payload[1]:
                    name, amount = per_account.get(leg.code, (leg.name, 0))
                    per_account[leg.code] = (
                        name,
                        amount + (leg.amount if kind == "non_cash" else abs(leg.amount)),
                    )
                for code, (name, amount) in per_account.items():
                    key = (code, reason)
                    entry = exclusions.get(key)
                    if entry is None:
                        exclusions[key] = Exclusion(
                            account_code=code,
                            account_name=name,
                            amount=amount,
                            count=1,
                            reason=reason,
                        )
                    else:
                        entry.amount += amount
                        entry.count += 1
            elif kind == "unclassified":
                txn_row, ar_net, ap_net, reason = payload
                unclassified.append(
                    Unclassified(
                        transaction_id=txn_row.id,
                        reference=txn_row.reference,
                        date=cls._txn_date(txn_row),
                        ar_net=ar_net,
                        ap_net=ap_net,
                        reason=reason,
                    )
                )

        recognitions = cls._allocate(documents, settlements)
        # F64-3b — a realised exchange difference is income/expense on the
        # day the cash moved, whether or not the report is complete.
        recognitions.extend(fx_realised)
        recognitions.extend(direct_cash)
        # Unapplied cash is cash received (receipts) or paid (refunds and
        # supplier refunds) beyond every document. It is income/expense only
        # when the report is COMPLETE: an unclassified trade movement may be
        # the document it pays, and booking VAT-only cash as revenue is the
        # error this report exists to avoid. A refund is the opposite sign of
        # a receipt — cash paid out must never become revenue.
        complete = not unclassified and not fx_excluded
        unapplied: list[Recognition] = []
        for settlement in settlements:
            if settlement.remaining <= 0:
                continue
            account = (
                _UNAPPLIED_RECEIPTS
                if settlement.side == "AR"
                else _UNAPPLIED_PAYMENTS
            )
            amount = -settlement.direction * settlement.remaining
            if amount == 0:
                continue
            recognition = Recognition(
                account=account,
                amount=amount,
                date=settlement.date,
                source="unapplied",
            )
            unapplied.append(recognition)
            if complete:
                recognitions.append(recognition)

        return CashBasisResult(
            transactions=transactions,
            recognitions=recognitions,
            documents=documents,
            exclusions=sorted(
                exclusions.values(), key=lambda e: (e.reason, e.account_code)
            ),
            unclassified=unclassified,
            fx_excluded=fx_excluded,
            unapplied=unapplied,
            complete=complete,
        )

    @classmethod
    def _allocate(
        cls, documents: list[Document], settlements: list[Settlement]
    ) -> list[Recognition]:
        """FIFO per (contact, side); receipts before declarations."""
        buckets: dict[tuple[Any, str], list[Document]] = {}
        for doc in documents:
            buckets.setdefault((doc.contact_id, doc.side), []).append(doc)
        settlements_by_key: dict[tuple[Any, str], list[Settlement]] = {}
        for settlement in settlements:
            settlements_by_key.setdefault(
                (settlement.contact_id, settlement.side), []
            ).append(settlement)

        for key in set(buckets) | set(settlements_by_key):
            docs = buckets.get(key, [])
            docs.sort(key=lambda d: (d.date, d.created_at, d.transaction_id))
            for settlement in sorted(
                settlements_by_key.get(key, []),
                key=lambda s: (s.date, s.created_at, s.transaction_id),
            ):
                # Only a document on the opposite side of the balance can be
                # settled: a receipt (which credits AR) settles an invoice, a
                # refund (which debits AR) settles a credit note.
                targets = [d for d in docs if d.direction == -settlement.direction]
                settlement.remaining = settlement.amount
                if settlement.invoice_id is not None:
                    # F64-3b — pinned: clear THIS invoice by its carrying
                    # amount, never by FIFO across the contact's documents.
                    pinned = next(
                        (
                            d
                            for d in targets
                            if d.invoice_id == settlement.invoice_id
                        ),
                        None,
                    )
                    if pinned is not None and pinned.outstanding > 0:
                        applied = min(settlement.remaining, pinned.outstanding)
                        pinned.portions.append(
                            Portion(
                                date=settlement.date,
                                amount=applied,
                                source=settlement.kind,
                                sequence=len(pinned.portions),
                            )
                        )
                        pinned.outstanding -= applied
                        settlement.remaining -= applied
                    continue
                if settlement.bill_transaction_id is not None:
                    # F64-3b-2 — the AP mirror: clear THIS bill by its
                    # carrying amount, never by FIFO across the contact's
                    # documents.
                    pinned = next(
                        (
                            d
                            for d in targets
                            if d.transaction_id == settlement.bill_transaction_id
                        ),
                        None,
                    )
                    if pinned is not None and pinned.outstanding > 0:
                        applied = min(settlement.remaining, pinned.outstanding)
                        pinned.portions.append(
                            Portion(
                                date=settlement.date,
                                amount=applied,
                                source=settlement.kind,
                                sequence=len(pinned.portions),
                            )
                        )
                        pinned.outstanding -= applied
                        settlement.remaining -= applied
                    continue
                for doc in targets:
                    if settlement.remaining <= 0:
                        break
                    if doc.outstanding <= 0 or doc.date > settlement.date:
                        continue
                    applied = min(settlement.remaining, doc.outstanding)
                    doc.portions.append(
                        Portion(
                            date=settlement.date,
                            amount=applied,
                            source=settlement.kind,
                            sequence=len(doc.portions),
                        )
                    )
                    doc.outstanding -= applied
                    settlement.remaining -= applied
                # Pass 2 — a receipt dated before the debt may settle it (a
                # deposit). Reached only when no older debt is outstanding.
                if settlement.remaining > 0:
                    for doc in targets:
                        if settlement.remaining <= 0:
                            break
                        if doc.outstanding <= 0 or doc.date <= settlement.date:
                            continue
                        applied = min(settlement.remaining, doc.outstanding)
                        doc.portions.append(
                            Portion(
                                date=settlement.date,
                                amount=applied,
                                source=settlement.kind,
                                sequence=len(doc.portions),
                            )
                        )
                        doc.outstanding -= applied
                        settlement.remaining -= applied
            # Declarations last: a receipt always wins over a status flip.
            for doc in docs:
                if doc.outstanding > 0 and doc.is_paid and doc.paid_at is not None:
                    doc.portions.append(
                        Portion(
                            date=doc.paid_at,
                            amount=doc.outstanding,
                            source="declared_paid",
                            sequence=len(doc.portions),
                        )
                    )
                    doc.outstanding = 0

        recognitions: list[Recognition] = []
        for docs in buckets.values():
            for doc in docs:
                recognitions.extend(cls._recognise_document(doc))
        return recognitions

    @classmethod
    def _recognise_document(cls, doc: Document) -> list[Recognition]:
        if doc.gross <= 0 or doc.net_total == 0:
            return []
        portions = sorted(doc.portions, key=lambda p: (p.date, p.sequence))
        net_abs = abs(doc.net_total)
        overall_sign = _sign(doc.net_total)
        cumulative = 0
        recognised = 0
        out: list[Recognition] = []
        for portion in portions:
            cumulative += portion.amount
            target = overall_sign * _half_up(net_abs * cumulative, doc.gross)
            delta = target - recognised
            if delta == 0:
                continue
            spread = _spread(delta, doc.legs)
            for leg, amount in zip(doc.legs, spread):
                if amount == 0:
                    continue
                recognition = Recognition(
                    account=SimpleNamespace(
                        id=leg.account_id,
                        code=leg.code,
                        name=leg.name,
                        category=leg.category,
                        type=leg.type,
                    ),
                    amount=amount,
                    date=portion.date,
                    source=portion.source,
                    document=doc,
                )
                out.append(recognition)
                doc.recognitions.append(recognition)
            recognised = target
        return out

    # -- the P&L -------------------------------------------------------

    @classmethod
    async def build_pl(
        cls,
        db: AsyncSession,
        data: ReportRunRequest,
        entity: Entity,
        framework: str,
        labels: dict[str, str],
    ) -> ProfitAndLossReport:
        from src.services.report_service import _assemble_pl

        result = await cls.recognise(db, entity, data.end_date)
        current = cls._totals(
            result, data.start_date, data.end_date
        )
        previous: dict[uuid.UUID, tuple[Any, int]] = {}
        if data.comparison:
            delta = data.end_date - data.start_date
            previous = cls._totals(
                result,
                data.start_date - delta - timedelta(days=1),
                data.start_date - timedelta(days=1),
            )
        disclosure = cls._disclosure(result, data)
        return _assemble_pl(
            current,
            previous,
            data=data,
            labels=labels,
            basis="cash",
            framework=framework,
            disclosure=disclosure,
        )

    @classmethod
    def _totals(
        cls, result: CashBasisResult, start: date, end: date
    ) -> dict[uuid.UUID, tuple[Any, int]]:
        totals: dict[uuid.UUID, tuple[Any, int]] = {}
        for recognition in result.recognitions:
            if not (start <= recognition.date <= end):
                continue
            account = recognition.account
            sign = 1 if account.category == "Revenue" else -1
            existing = totals.get(account.id)
            if existing is None:
                totals[account.id] = (account, sign * recognition.amount)
            else:
                totals[account.id] = (
                    existing[0],
                    existing[1] + sign * recognition.amount,
                )
        return totals

    # -- disclosure ----------------------------------------------------

    @classmethod
    def _accrual_amounts(
        cls, transactions: list[Transaction], start: date, end: date
    ) -> CashBasisAmounts:
        revenue = direct = expenses = 0
        for txn in transactions:
            txn_date = cls._txn_date(txn)
            if not (start <= txn_date <= end):
                continue
            for posting in txn.postings:
                account = posting.account
                if account is None:
                    continue
                if account.category == "Revenue":
                    revenue += posting.credit_amount - posting.debit_amount
                elif account.category == "Expense":
                    amount = posting.debit_amount - posting.credit_amount
                    if account.type == "DirectCost":
                        direct += amount
                    else:
                        expenses += amount
        return CashBasisAmounts(
            revenue=revenue,
            direct_costs=direct,
            expenses=expenses,
            net_profit=revenue - direct - expenses,
        )

    @classmethod
    def _sum_amounts(cls, recognitions: list[Recognition]) -> CashBasisAmounts:
        revenue = direct = expenses = 0
        for recognition in recognitions:
            if recognition.account.category == "Revenue":
                revenue += recognition.amount
            elif recognition.account.type == "DirectCost":
                direct += recognition.amount
            else:
                expenses += recognition.amount
        return CashBasisAmounts(
            revenue=revenue,
            direct_costs=direct,
            expenses=expenses,
            net_profit=revenue - direct - expenses,
        )

    @classmethod
    def _disclosure(
        cls, result: CashBasisResult, data: ReportRunRequest
    ) -> CashBasisDisclosure:
        start, end = data.start_date, data.end_date
        in_window = [r for r in result.recognitions if start <= r.date <= end]
        cash = cls._sum_amounts(in_window)
        accrual = cls._accrual_amounts(result.transactions, start, end)

        settlements: list[CashBasisSettlement] = []
        for doc in result.documents:
            legs = [
                CashBasisLeg(
                    account_code=recognition.account.code,
                    account_name=recognition.account.name,
                    amount=recognition.amount,
                )
                for recognition in doc.recognitions
                if start <= recognition.date <= end
            ]
            if not legs:
                continue
            sources = {
                portion.source
                for portion in doc.portions
                if start <= portion.date <= end
            }
            if len(sources) > 1:
                settled_by = "mixed"
            elif sources == {"declared_paid"}:
                settled_by = "declared_paid"
            elif sources == {"receipt"}:
                settled_by = "receipt"
            elif sources == {"payment"}:
                settled_by = "payment"
            elif sources == {"refund"}:
                settled_by = "refund"
            else:
                settled_by = "mixed"
            settlements.append(
                CashBasisSettlement(
                    document_kind=doc.kind,
                    document_id=doc.invoice_id,
                    reference=doc.reference,
                    document_date=doc.date,
                    contact_name=doc.contact_name,
                    gross=doc.gross,
                    settled=sum(
                        portion.amount
                        for portion in doc.portions
                        if portion.date <= end
                    ),
                    settled_by=settled_by,
                    recognised=sum(leg.amount for leg in legs),
                    legs=legs,
                )
            )
        settlements.sort(key=lambda s: (s.document_date, s.reference or ""))

        direct_cash: dict[str, CashBasisLeg] = {}
        for recognition in in_window:
            if recognition.source != "direct_cash":
                continue
            existing = direct_cash.get(recognition.account.code)
            if existing is None:
                direct_cash[recognition.account.code] = CashBasisLeg(
                    account_code=recognition.account.code,
                    account_name=recognition.account.name,
                    amount=recognition.amount,
                )
            else:
                existing.amount += recognition.amount

        unapplied = [r for r in result.unapplied if start <= r.date <= end]
        return CashBasisDisclosure(
            complete=result.complete,
            accrual=accrual,
            cash=cash,
            adjustment=CashBasisAmounts(
                revenue=cash.revenue - accrual.revenue,
                direct_costs=cash.direct_costs - accrual.direct_costs,
                expenses=cash.expenses - accrual.expenses,
                net_profit=cash.net_profit - accrual.net_profit,
            ),
            unapplied_receipts=cls._sum_amounts(
                [r for r in unapplied if r.account.category == "Revenue"]
            ),
            unapplied_payments=cls._sum_amounts(
                [r for r in unapplied if r.account.category == "Expense"]
            ),
            declared_paid=cls._sum_amounts(
                [r for r in in_window if r.source == "declared_paid"]
            ),
            settlements=settlements,
            direct_cash=sorted(direct_cash.values(), key=lambda leg: leg.account_code),
            exclusions=[
                CashBasisExclusion(**exclusion.__dict__)
                for exclusion in result.exclusions
            ],
            unclassified=[
                CashBasisUnclassified(**row.__dict__) for row in result.unclassified
            ],
            fx_excluded=result.fx_excluded,
            limits=LIMITS,
        )
