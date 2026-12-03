"""Contract F4 — deterministic entry constructors (facts -> DR/CR legs).

One constructor per transaction-catalog skill (see ``CONSTRUCTORS``): each
turns a pydantic facts model (``src.constructors.facts``) into a balanced
``ConstructedEntry``. Constructors are pure — account resolution goes
through a ``codes`` mapping of account CODE -> canonical class string
(``"Asset (Bank)"``, ``"Expense (Expense)"``, ...), built from a company's
real chart of accounts by :func:`resolve_from_coa` using the canonical
``"{category} ({type})"`` classes the COA templates define. A code that is
missing from the resolver, or that has the wrong class, raises
``ConstructorError`` — never an unbalanced entry.

Role accounts (the depreciation pair, and any future role) are resolved by
NAME from the book's own COA via :func:`role_account_code`: the shipped
templates keep Accumulated Depreciation at 1330/1340/1350/1360, so a
constructor must never assume one template's code for every book.

The ``formance_postings`` of a ``ConstructedEntry`` are produced by the
REAL ``src.services.transaction_service.build_formance_postings`` (F1)
with deterministic UUIDs keyed by account code — never reimplemented.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

__all__ = [
    "ConstructorError",
    "Leg",
    "ConstructedEntry",
    "CoaResolver",
    "ROLE_ACCOUNT_NAMES",
    "canonical_class",
    "construct",
    "resolve_from_coa",
    "role_account_code",
    "CONSTRUCTORS",
]


class ConstructorError(Exception):
    """Raised when facts cannot be represented as a balanced entry."""


#: Role accounts every shipped COA template defines, under DIFFERENT codes
#: (Accumulated Depreciation is 1330, 1340, 1350 or 1360 depending on the
#: template; a book may use its own numbering entirely). The names are what
#: the book MEANS, so constructors resolve such an account by role rather
#: than by one template's literal code. Order is preference: the most
#: specific name first.
ROLE_ACCOUNT_NAMES: dict[str, tuple[str, ...]] = {
    "depreciation_expense": ("depreciation expense", "depreciation"),
    "accumulated_depreciation": ("accumulated depreciation",),
}

#: The canonical class each role account must have. A same-named account in
#: another class is not the role (and is never silently posted to).
ROLE_ACCOUNT_CLASSES: dict[str, frozenset[str]] = {
    "depreciation_expense": frozenset({"Expense (Expense)"}),
    "accumulated_depreciation": frozenset({"Asset (FixedAsset)"}),
}


def _normalise_account_name(name: Any) -> str:
    """Case/whitespace/punctuation-insensitive name for role matching.

    ``"Accumulated Depreciation - Equipment"`` and
    ``"accumulated depreciation: equipment"`` both normalise to
    ``"accumulated depreciation equipment"``; the role phrase is then a
    prefix.
    """
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


class CoaResolver(dict[str, str]):
    """``code -> canonical class`` — the constructors' ``codes`` contract.

    A plain ``dict`` in every respect (``get``, indexing, ``update``,
    equality and iteration all behave exactly as before), with the book's
    account names kept alongside so :meth:`role_code` can answer "which code
    in THIS book plays this role?" — a question a fixed code cannot answer,
    because the shipped templates put e.g. Accumulated Depreciation at 1330,
    1340, 1350 or 1360, and a client book may number it differently.
    """

    def __init__(
        self,
        classes: Mapping[str, str],
        accounts: Iterable[tuple[str, str, str]],
    ) -> None:
        super().__init__(classes)
        # (code, normalised name, canonical class)
        self._role_rows: tuple[tuple[str, str, str], ...] = tuple(
            (str(code), _normalise_account_name(name), account_class)
            for code, name, account_class in accounts
        )

    def name_for(self, code: str) -> str | None:
        """The book's normalised name for ``code``, or ``None`` when unknown.

        Payment legs use this to distinguish a cash account ("Cash on Hand",
        "Petty Cash") from another current asset such as trade debtors: the
        class alone cannot tell them apart.
        """
        for row_code, name, _account_class in self._role_rows:
            if row_code == code:
                return name
        return None

    def role_code(self, role: str) -> str | None:
        """The book's code for ``role``, or ``None`` when it has no such account.

        Only accounts whose class matches the role can answer (a Revenue
        account named "Depreciation" is not the depreciation expense).
        An exact role name wins over a qualified one — "Accumulated
        Depreciation" before "Accumulated Depreciation - Equipment" — and
        ties break on the lowest code, so the result is deterministic.
        """
        names = ROLE_ACCOUNT_NAMES.get(role, ())
        classes = ROLE_ACCOUNT_CLASSES.get(role)
        rows = [
            (code, name)
            for code, name, account_class in self._role_rows
            if classes is None or account_class in classes
        ]
        for wanted in names:
            exact = sorted(code for code, name in rows if name == wanted)
            if exact:
                return exact[0]
        for wanted in names:
            qualified = sorted(
                code for code, name in rows if name.startswith(f"{wanted} ")
            )
            if qualified:
                return qualified[0]
        return None


@dataclass(frozen=True)
class Leg:
    """One side of a journal entry.

    Exactly one of ``debit_amount`` / ``credit_amount`` is non-zero.
    ``asset`` names THIS leg's Formance asset (``GBP/2``, ``JPY/0``,
    ``BTC/8``); ``None`` keeps the historical behavior — the entry's
    currency at two decimals — so every pre-multi-asset constructor is
    byte-identical.
    """

    account: str          # account CODE resolved from the company COA
    account_class: str    # canonical class from the skill's DR/CR table
    debit_amount: int     # pence, 0 for credit legs
    credit_amount: int    # pence, 0 for debit legs
    description: str
    asset: str | None = None  # per-leg Formance asset, None = <currency>/2


@dataclass(frozen=True)
class ConstructedEntry:
    skill_id: str
    legs: list[Leg]                     # exactly one of debit/credit > 0 per leg
    formance_postings: list[dict]       # via build_formance_postings (F1)
    derived: dict[str, int]             # vat_pence, gross_pence, ... derived values
    checks: list[str]                   # verification checks executed + results
    # F3: the account the money actually moved through, when the entry has
    # one (a marketplace payout's settlement account). The mirror then
    # records one flow per non-hub leg against it instead of pairing legs
    # greedily; None keeps every existing constructor's mirror unchanged.
    hub_account_code: str | None = None


def canonical_class(category: str, account_type: str) -> str:
    """Canonical account class string: ``"{category} ({type})"``."""
    return f"{category} ({account_type})"


def _account_attr(account: Any, name: str) -> Any:
    """Read ``name`` from an ORM account object or a plain dict."""
    try:
        return getattr(account, name)
    except AttributeError:
        return account[name]


def _account_attr_or_none(account: Any, name: str) -> Any:
    """Read an OPTIONAL attribute (a partial COA row has no ``name``)."""
    try:
        return getattr(account, name)
    except AttributeError:
        pass
    try:
        return account[name]
    except (KeyError, TypeError):
        return None


def resolve_from_coa(coa_accounts: Any) -> dict[str, str]:
    """Build the constructor ``codes`` resolver from COA account objects.

    Maps every account CODE to its canonical class string (``"Asset (Bank)"``,
    ``"Liability (CurrentLiability)"``, ...) using the category/type scheme the
    COA templates define. Accepts ORM account objects (attributes) or plain
    dicts with ``code`` / ``category`` / ``type`` keys (and optionally
    ``name``).

    The mapping is keyed by code (not class) so that classes with several
    accounts — e.g. two bank accounts, three payroll expense accounts — stay
    representable; constructors validate that each fact-carried or
    skill-canonical code exists here with the class the skill requires.

    The returned :class:`CoaResolver` is also a plain ``dict``; when the rows
    carry names it additionally answers :func:`role_account_code`, so a
    constructor can find the book's own Accumulated Depreciation account
    whatever code it uses (issue #18).
    """
    codes: dict[str, str] = {}
    rows: list[tuple[str, str, str]] = []
    for account in coa_accounts:
        code = str(_account_attr(account, "code"))
        category = _account_attr(account, "category")
        account_type = _account_attr(account, "type")
        account_class = canonical_class(str(category), str(account_type))
        codes[code] = account_class
        rows.append((code, _account_attr_or_none(account, "name") or "", account_class))
    return CoaResolver(codes, rows)


def role_account_code(
    codes: Mapping[str, str],
    role: str,
    canonical: str,
    *,
    context: str,
) -> str:
    """The book's own code for a role account, else its ``canonical`` code.

    ``resolve_from_coa`` returns a :class:`CoaResolver` that knows the book's
    account names, so the answer comes from the COA itself — a US book's
    Accumulated Depreciation is 1340, the UK VAT template's is 1360, and a
    client's book may use anything. A plain ``codes`` mapping (tests, legacy
    callers) has no names: it keeps the canonical code exactly as before.

    When a named resolver has neither the role account nor the canonical
    code, the error names the account to add, not a code the user never
    chose.
    """
    finder = getattr(codes, "role_code", None)
    if callable(finder):
        found = finder(role)
        if isinstance(found, str):
            return found
        if canonical in codes:
            return canonical
        wanted = ROLE_ACCOUNT_NAMES[role][0].title()
        raise ConstructorError(
            f"{context}: this book has no account named {wanted!r}; add one "
            "in the chart of accounts and retry"
        )
    return canonical


from . import entry_constructors as _entry  # noqa: E402  (import after definitions)

CONSTRUCTORS: dict[str, Any] = {
    "bank-transfer": _entry.bank_transfer,
    "card-purchase": _entry.card_purchase,
    "customer-receipt": _entry.customer_receipt,
    "depreciation": _entry.depreciation,
    "fx-conversion": _entry.fx_conversion,
    "journal-accrual": _entry.journal_accrual,
    "opening-balances": _entry.opening_balances,
    "payout": _entry.payout,
    "payroll": _entry.payroll,
    "prepayment": _entry.prepayment,
    "sales-invoice": _entry.sales_invoice,
    "supplier-invoice": _entry.supplier_invoice,
    "supplier-payment": _entry.supplier_payment,
}


def construct(
    skill_id: str,
    facts: Any,
    codes: Mapping[str, str],
    *,
    currency: str = "GBP",
    tax_system: str | None = None,
) -> ConstructedEntry:
    """Dispatch by skill id, forwarding the entity currency (F63-5).

    One dispatcher so a caller cannot forget the currency: the preview's
    Formance postings must name the entity's currency, not a fixed GBP. The
    default keeps every pre-F63 caller byte-identical. ``tax_system`` is
    forwarded to the constructors that post a tax line, so a US sales invoice
    credits ``2200 Sales Tax Payable`` rather than the UK VAT account.
    """
    constructor = CONSTRUCTORS.get(skill_id)
    if constructor is None:
        raise ConstructorError(f"unknown skill id {skill_id!r}")
    if skill_id in {"card-purchase", "prepayment", "sales-invoice", "supplier-invoice"}:
        return constructor(
            facts, codes, currency=currency, tax_system=tax_system
        )
    return constructor(facts, codes, currency=currency)
