"""Business logic for Core General Ledger — TransactionService."""

from __future__ import annotations

import logging
import os
import asyncio
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.contact import Contact
from src.models.transaction import Posting, Transaction, VATLine
from src.services.entity_service import get_ledger_for_entity
from src.services.formance_client import formance_client, FormanceClient
from src.validators.transaction import (
    ASSET_PATTERN,
    PostingCreate,
    PostingResponse,
    TransactionCreate,
    TransactionResponse,
    VATLineResponse,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class TransactionServiceError(Exception):
    """Base exception for transaction service errors.

    ``error_type`` is the stable refusal name the API/chat surfaces where a
    caller needs to act on it (``fx_rate_required``, say); it stays ``None``
    for errors that are only a message.
    """

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: str | None = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


class EntityScopeMismatchError(TransactionServiceError):
    """The transaction belongs to a different entity than the caller's scope."""

    def __init__(self, transaction_id: uuid.UUID) -> None:
        super().__init__(
            f"transaction {transaction_id} is outside the requested entity scope",
            status_code=403,
        )


class UnbalancedTransactionError(TransactionServiceError):
    """Debits do not equal credits — globally, or within one asset.

    A multi-asset entry is balanced per asset, so the failure names the
    offending asset and both of ITS totals; pence and dollars are never
    added together to decide "balanced".
    """

    def __init__(
        self,
        total_debits: int = 0,
        total_credits: int = 0,
        asset: str | None = None,
    ) -> None:
        if asset is None:
            message = (
                f"Transaction unbalanced: total debits {total_debits} != "
                f"total credits {total_credits} (in pence)"
            )
        else:
            message = (
                f"Transaction unbalanced: asset {asset} debits "
                f"{total_debits} != credits {total_credits} (minor units)"
            )
        super().__init__(message, status_code=422)


class AccountNotFoundError(TransactionServiceError):
    """Referenced account does not exist."""

    def __init__(self, account_id: uuid.UUID) -> None:
        super().__init__(
            f"Account '{account_id}' not found or is inactive",
            status_code=404,
        )


class EntityMismatchError(TransactionServiceError):
    """A posting references an account owned by a different entity."""

    def __init__(self, account_id: uuid.UUID) -> None:
        super().__init__(
            f"Account '{account_id}' belongs to a different entity",
            status_code=422,
        )
        self.error_type = "entity_mismatch"


class TransactionNotFoundError(TransactionServiceError):
    """Referenced transaction does not exist."""

    def __init__(self, transaction_id: uuid.UUID) -> None:
        super().__init__(
            f"Transaction '{transaction_id}' not found",
            status_code=404,
        )


class TransactionNotDraftError(TransactionServiceError):
    """Transaction is not in draft status — cannot be modified."""

    def __init__(self, transaction_id: uuid.UUID, current_status: str) -> None:
        super().__init__(
            f"Transaction '{transaction_id}' has status '{current_status}', "
            f"expected 'draft'",
            status_code=422,
        )


class TransactionOwnedByInvoiceError(TransactionServiceError):
    """The draft is an invoice's journal — the invoice owns its lifecycle.

    F55: an invoice's journal is created as a draft while approval is
    pending, so it appears in the generic pending list. The chat's Reject
    must not discard it: deleting it would either violate the invoice's
    ``ON DELETE RESTRICT`` link (PostgreSQL) or leave ``invoices.transaction_id``
    dangling (SQLite without FK enforcement). Refuse with a typed 422 that
    names the invoice and says where the decision belongs.
    """

    def __init__(self, transaction_id: uuid.UUID, invoice_id: uuid.UUID) -> None:
        self.invoice_id = invoice_id
        super().__init__(
            f"Transaction '{transaction_id}' is the journal of invoice "
            f"{invoice_id}; the invoice owns it. Reject or cancel the invoice "
            "(its card, or POST /api/v1/invoices/{id}/reject or /cancel) — a "
            "generic draft discard must not delete an invoice's journal.",
            status_code=422,
        )
        self.error_type = "transaction_owned_by_invoice"


class IdempotencyConflictError(TransactionServiceError):
    """Duplicate idempotency key detected."""

    def __init__(self, idempotency_key: uuid.UUID, existing_transaction_id: uuid.UUID) -> None:
        self.existing_transaction_id = existing_transaction_id
        super().__init__(
            f"Idempotency key '{idempotency_key}' already used by "
            f"transaction '{existing_transaction_id}'",
            status_code=409,
        )


# ---------------------------------------------------------------------------
# Formance mirroring helpers
# ---------------------------------------------------------------------------

def _pence_to_major(pence: int) -> str:
    """Convert integer pence to an exact major-unit decimal string.

    e.g. 5000 -> "50.00", 123 -> "1.23", 1 -> "0.01".
    Pure decimal arithmetic — no binary floating point.
    """
    return str(Decimal(pence).scaleb(-2))


def _minor_to_major(amount: int, precision: int) -> str:
    """Convert integer minor units to an exact major-unit string.

    The general form of :func:`_pence_to_major`: ``(5000, 2)`` -> "50.00",
    ``(100, 0)`` -> "100", ``(1, 8)`` -> "0.00000001".  ``Decimal.scaleb``
    keeps the arithmetic exact; ``format(..., "f")`` forces plain notation
    because ``str()`` would render 1e-8 as ``1E-8``, which Formance does not
    read as an amount.
    """
    return format(Decimal(amount).scaleb(-precision), "f")


#: The asset grammar (also the API's validator): ``<CODE>/<precision>``.
_ASSET_RE = re.compile(ASSET_PATTERN)


def _asset_precision(asset: str) -> int:
    """The decimal precision of an asset string (``GBP/2`` -> 2).

    A malformed asset cannot be converted exactly.  It is refused here
    rather than guessed at: silently rounding a minor unit into the wrong
    scale would misstate the ledger by orders of magnitude.
    """
    if not _ASSET_RE.fullmatch(asset):
        raise ValueError(
            f"asset {asset!r} is not '<CODE>/<precision>'; refusing to "
            "guess its scale"
        )
    return int(asset.rsplit("/", 1)[1])


def posting_asset(posting: Any, currency: str = "GBP") -> str:
    """The Formance asset of ONE leg: its own ``asset``, else ``<currency>/2``.

    NULL is what every pre-multi-asset row means, so a legacy posting keeps
    exactly the asset the mirror always gave it.  Duck-typed like the
    encoder: an object without an ``asset`` attribute (a test leg, an older
    caller) derives from the currency.
    """
    asset = getattr(posting, "asset", None)
    return asset or f"{currency}/2"


def _asset_totals(
    postings: Iterable[Any], currency: str = "GBP"
) -> tuple[dict[str, int], dict[str, int]]:
    """Debit and credit totals PER asset, in first-appearance order.

    A multi-asset entry balances within each asset: adding pence to dollars
    would call Dr GBP 100 / Cr USD 100 "balanced".  Both mappings carry
    every asset either side appears in, so a one-sided asset shows as
    ``0`` on the missing side rather than vanishing.
    """
    debits: dict[str, int] = {}
    credits: dict[str, int] = {}
    for posting in postings:
        asset = posting_asset(posting, currency)
        debits.setdefault(asset, 0)
        credits.setdefault(asset, 0)
        debits[asset] += posting.debit_amount
        credits[asset] += posting.credit_amount
    return debits, credits


def validate_one_asset_per_account(
    postings: Iterable[Any], currency: str = "GBP"
) -> None:
    """Refuse one account appearing with two assets in a single entry.

    An account's balance is a sum in ONE unit.  Letting 1000 hold both GBP
    pence and USD cents in one journal makes that balance meaningless the
    moment it is read, so the entry is refused before it is stored or
    posted — naming the account and both assets, because the fix is a
    separate account (or a clearing account, as ``fx-conversion`` uses).

    Raises :class:`TransactionServiceError` (422 ``account_asset_conflict``).
    """
    seen: dict[uuid.UUID, str] = {}
    for posting in postings:
        asset = posting_asset(posting, currency)
        account_id = posting.account_id
        first = seen.get(account_id)
        if first is None:
            seen[account_id] = asset
        elif first != asset:
            raise TransactionServiceError(
                f"account {account_id} appears with two assets in one "
                f"transaction: {first} and {asset} — an account holds "
                "exactly one asset per entry",
                status_code=422,
                error_type="account_asset_conflict",
            )


def nominal_debit_total(postings: Iterable[Any], currency: str) -> int:
    """Sum of debit legs denominated in ``currency`` (any precision of it).

    ``total_amount`` for a multi-asset entry is this, never the sum of
    every debit: pence and dollars are not addends.  A single-asset entry
    is unaffected — every leg is in the nominal currency.
    """
    total = 0
    for posting in postings:
        if posting_asset(posting, currency).rsplit("/", 1)[0] == currency:
            total += posting.debit_amount
    return total


def _hub_formance_postings(
    postings: list[PostingCreate],
    currency: str,
    code_of: Callable[[Any], str],
    hub_code: str,
) -> list[dict[str, str]]:
    """One Formance posting per non-hub leg, all against ``hub_code`` (F3).

    WHY A HUB, AND NOT BETTER ORDERING
    ---------------------------------
    Greedy pairing answers "which credit funded which debit" by posting
    order, so for a marketplace payout it splits one credit across two
    debits and the leftover funds whatever comes next: the VAT account
    ends up "paying" the fees and the refunds. Every balance is right and
    the story is false. No ordering fixes it — revenue + VAT against
    settlement + fees + refunds exhausts a credit across two debits whatever
    the order. The account the money actually moved through is a fact the
    caller knows and the encoder cannot guess, so it is declared: each leg
    then records the flow that really happened (a debit leg is the hub
    paying that account; a credit leg is that account paying into the hub),
    no leg is split, and no balance changes.

    The hub's own leg emits nothing — it is the counterparty of every other
    leg. The flows into the hub minus the flows out of it must equal the
    hub's posted ``debit - credit``. That follows from the entry balancing
    per asset; it is asserted here because a hub on an entry that does not
    route through it would silently invent or lose money, and a ValueError
    naming the asset is the only honest outcome.

    Order: credits INTO the hub first (in posting order), then the hub's
    payments out — the order a settlement reads in, and the order the live
    ledger's four sends are quoted in.
    """
    present = {code_of(posting) for posting in postings}
    if hub_code not in present:
        raise ValueError(
            f"hub account {hub_code!r} is not among the postings' accounts "
            f"{sorted(present)}; a hub names the account the money actually "
            "moved through, so it must be one of the entry's own legs"
        )

    # Group per asset in first-appearance order (the greedy path's order),
    # carrying the hub's own posted net as debit - credit.
    legs: dict[str, tuple[list[tuple[str, int]], list[tuple[str, int]]]] = {}
    hub_net: dict[str, int] = {}
    for posting in postings:
        asset = posting_asset(posting, currency)
        debit_legs, credit_legs = legs.setdefault(asset, ([], []))
        code = code_of(posting)
        if posting.debit_amount:
            debit_legs.append((code, posting.debit_amount))
            if code == hub_code:
                hub_net[asset] = hub_net.get(asset, 0) + posting.debit_amount
        if posting.credit_amount:
            credit_legs.append((code, posting.credit_amount))
            if code == hub_code:
                hub_net[asset] = hub_net.get(asset, 0) - posting.credit_amount

    formance_postings: list[dict[str, str]] = []
    for asset, (debit_legs, credit_legs) in legs.items():
        precision = _asset_precision(asset)
        received = paid = 0
        for code, amount in credit_legs:
            if code == hub_code:
                continue
            formance_postings.append({
                "source": code,
                "destination": hub_code,
                "amount": _minor_to_major(amount, precision),
                "asset": asset,
            })
            received += amount
        for code, amount in debit_legs:
            if code == hub_code:
                continue
            formance_postings.append({
                "source": hub_code,
                "destination": code,
                "amount": _minor_to_major(amount, precision),
                "asset": asset,
            })
            paid += amount
        if received - paid != hub_net.get(asset, 0):
            raise ValueError(
                f"hub account {hub_code!r} cannot be the counterparty for "
                f"asset {asset}: the flows into it ({received}) less the "
                f"flows out of it ({paid}) do not equal its posted "
                f"debit - credit ({hub_net.get(asset, 0)})"
            )
    return formance_postings


def build_formance_postings(
    postings: list[PostingCreate],
    currency: str = "GBP",
    codes: Optional[Mapping[uuid.UUID, str]] = None,
    hub_code: Optional[str] = None,
) -> list[dict[str, str]]:
    """Build paired double-entry Formance postings from journal postings.

    Each leg is mirrored in ITS OWN asset (``posting.asset``, else
    ``<currency>/2``) and its amount is converted from minor units at that
    asset's precision — ``BTC/8`` minor 1 is "0.00000001", ``JPY/0`` minor
    100 is "100" — so no leg is silently restated at two decimal places.

    Debit legs are paired with credit legs greedily WITHIN each asset: walk
    both lists, pair min(remaining_dr, remaining_cr) chunks, and emit one
    Formance posting per chunk whose source is the credit account and
    destination is the debit account.  Pairing per asset is what keeps a
    conversion honest — its GBP legs never net against its USD legs — and
    every asset's debits must equal that asset's credits or the entry is
    refused, naming the asset and both totals.

    ``hub_code`` declares the account the money actually moved through (F3).
    When it is given, the greedy pairing is NOT used: every non-hub leg
    becomes exactly one posting against the hub — a debit leg as
    ``hub -> account``, a credit leg as ``account -> hub`` — in the leg's
    own asset and precision, and the hub's leg itself emits nothing. That is
    what makes a multi-leg marketplace payout narrate truthfully instead of
    letting the VAT account "pay" the fees. ``None`` keeps the historical
    greedy output byte-for-byte, including posting order, so every pre-F3
    caller and every existing mirror is untouched. A hub that is not one of
    the postings' own accounts is a ValueError naming it.

    ``postings`` items are duck-typed: any object exposing ``account_id``,
    ``debit_amount`` and ``credit_amount`` (PostingCreate or the ORM
    Posting model) works, plus an optional ``asset``.  ``codes`` optionally
    maps account_id -> account code; when missing, ``str(account_id)`` is
    used.
    """
    code_map = codes or {}

    def code_of(posting: Any) -> str:
        return code_map.get(posting.account_id) or str(posting.account_id)

    debits, credits = _asset_totals(postings, currency)
    for asset, debit in debits.items():
        credit = credits.get(asset, 0)
        if debit != credit:
            raise ValueError(
                f"Unbalanced postings for asset {asset}: debits {debit} != "
                f"credits {credit}"
            )

    if hub_code is not None:
        return _hub_formance_postings(postings, currency, code_of, hub_code)

    # Group the legs by asset, preserving each list's posting order.
    legs: dict[str, tuple[list[tuple[str, int]], list[tuple[str, int]]]] = {
        asset: ([], []) for asset in debits
    }
    for posting in postings:
        debit_legs, credit_legs = legs[posting_asset(posting, currency)]
        if posting.debit_amount:
            debit_legs.append((code_of(posting), posting.debit_amount))
        if posting.credit_amount:
            credit_legs.append((code_of(posting), posting.credit_amount))

    formance_postings: list[dict[str, str]] = []
    for asset, (debit_legs, credit_legs) in legs.items():
        precision = _asset_precision(asset)
        i, j = 0, 0
        remaining_dr = remaining_cr = 0
        while i < len(debit_legs) and j < len(credit_legs):
            if remaining_dr == 0:
                remaining_dr = debit_legs[i][1]
            if remaining_cr == 0:
                remaining_cr = credit_legs[j][1]
            chunk = min(remaining_dr, remaining_cr)
            if chunk > 0:
                formance_postings.append({
                    "source": credit_legs[j][0],
                    "destination": debit_legs[i][0],
                    "amount": _minor_to_major(chunk, precision),
                    "asset": asset,
                })
            remaining_dr -= chunk
            remaining_cr -= chunk
            if remaining_dr == 0:
                i += 1
            if remaining_cr == 0:
                j += 1

    return formance_postings


# ---------------------------------------------------------------------------
# TransactionService
# ---------------------------------------------------------------------------

class TransactionService:
    """Stateless service for Transaction CRUD and lifecycle operations."""

    # ------------------------------------------------------------------
    # Response mapping helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _posting_to_response(posting: Posting) -> PostingResponse:
        """Map an ORM Posting to a PostingResponse."""
        return PostingResponse(
            id=posting.id,
            transaction_id=posting.transaction_id,
            account_id=posting.account_id,
            account_code=posting.account.code if posting.account else None,
            account_name=posting.account.name if posting.account else None,
            asset=posting.asset,
            debit_amount=posting.debit_amount,
            credit_amount=posting.credit_amount,
            description=posting.description,
            vat_lines=[
                VATLineResponse(
                    id=vl.id,
                    posting_id=vl.posting_id,
                    vat_rate=vl.vat_rate,
                    vat_amount=vl.vat_amount,
                    net_amount=vl.net_amount,
                    vat_type=vl.vat_type,
                )
                for vl in (posting.vat_lines or [])
            ],
            created_at=posting.created_at,
        )

    @staticmethod
    def _transaction_to_response(transaction: Transaction) -> TransactionResponse:
        """Map an ORM Transaction to a TransactionResponse."""
        return TransactionResponse(
            id=transaction.id,
            reference=transaction.reference,
            description=transaction.description,
            contact_id=transaction.contact_id,
            total_amount=transaction.total_amount,
            currency=transaction.currency,
            status=transaction.status,
            effective_date=transaction.effective_date,
            idempotency_key=transaction.idempotency_key,
            recorded_at=transaction.recorded_at,
            postings=[
                TransactionService._posting_to_response(p)
                for p in (transaction.postings or [])
            ],
            created_at=transaction.created_at,
            updated_at=transaction.updated_at,
        )

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_postings(
        postings: list[PostingCreate], currency: str = "GBP"
    ) -> None:
        """Validate double-entry PER ASSET: each asset's debits == credits.

        ``currency`` names the transaction's nominal asset: a leg without
        its own ``asset`` is denominated ``<currency>/2``.  A conversion
        keeps its GBP legs balanced in pence and its USD legs balanced in
        cents; Dr GBP 100 / Cr USD 100 is NOT balanced, which a global sum
        would have accepted.  A transaction with no positive amount at all
        is refused too.

        Raises ValueError if validation fails (the service layer types it
        as a 422, so a bare one never escapes as a 500).
        """
        total_debits = sum(p.debit_amount for p in postings)
        total_credits = sum(p.credit_amount for p in postings)

        if total_debits == 0 and total_credits == 0:
            raise ValueError("Transaction must have at least one positive amount")

        debits, credits = _asset_totals(postings, currency)
        for asset, debit in debits.items():
            credit = credits.get(asset, 0)
            if debit != credit:
                raise ValueError(
                    f"Transaction unbalanced: asset {asset} debits {debit} != "
                    f"credits {credit} (minor units)"
                )

    @staticmethod
    async def _validate_accounts(
        db: AsyncSession,
        account_ids: set[uuid.UUID],
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> dict[uuid.UUID, Account]:
        """Verify all referenced accounts exist, are active, and are owned.

        Returns the loaded accounts so the caller can attach them to the
        postings. Without that, ``_transaction_to_response`` reads
        ``posting.account.code`` after the commit and the real async session
        raises ``MissingGreenlet`` (the sandbox seed exposed this).

        Raises AccountNotFoundError if any account is missing or inactive.
        When the transaction carries ``entity_id`` (Contract F19), every
        posting's account must belong to the SAME entity — or be
        NULL-scoped legacy — else :class:`EntityMismatchError` (422).
        ``entity_id=None`` keeps the legacy global validation unchanged.
        """
        if not account_ids:
            return {}

        stmt = select(Account).where(Account.id.in_(account_ids))
        result = await db.execute(stmt)
        found = {a.id: a for a in result.scalars().all()}

        for account_id in account_ids:
            account = found.get(account_id)
            if account is None:
                raise AccountNotFoundError(account_id)
            if not account.is_active:
                raise AccountNotFoundError(account_id)
            if entity_id is not None and account.entity_id not in (None, entity_id):
                raise EntityMismatchError(account_id)
        return found

    @staticmethod
    async def _generate_je_reference(
        db: AsyncSession,
        effective_date: date,
    ) -> str:
        """Generate next JE-YYYY-NNNN reference for the given year.

        Sequential numbers reset each calendar year.  Uses a SELECT FOR
        UPDATE-style approach with advisory locks left to the DB.
        """
        year = effective_date.year if effective_date else date.today().year

        # Highest NNNN for this year. ORDER BY the numeric suffix, not the
        # string: "JE-2026-9999" sorts above "JE-2026-10000" lexicographically
        # and would freeze posting at 9,999 (review finding 24).
        prefix = f"JE-{year}-"
        stmt = (
            select(Transaction.reference)
            .where(
                Transaction.reference.like(f"{prefix}%"),
            )
            .order_by(
                func.length(Transaction.reference).desc(),
                Transaction.reference.desc(),
            )
            .limit(1)
        )
        result = await db.execute(stmt)
        last_ref = result.scalar_one_or_none()

        if last_ref:
            try:
                last_seq = int(last_ref[len(prefix):])
                next_seq = last_seq + 1
            except (ValueError, IndexError):
                next_seq = 1
        else:
            next_seq = 1

        return f"{prefix}{next_seq:04d}"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    async def create_transaction(
        db: AsyncSession,
        data: TransactionCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
        postings_in_base: bool = False,
        rate_e8: Optional[int] = None,
        document_total: Optional[int] = None,
    ) -> Transaction:
        """Create a new transaction in Draft status.

        ``entity_id`` stamps the row with its owning entity (NULL = the
        legacy/global scope).  Checks idempotency — if the idempotency_key
        already exists, returns the existing transaction (or raises if the
        caller prefers to handle it differently).

        F64-3: a document in another currency is accepted only with an
        explicit ``exchange_rate`` (never defaulted, cached or guessed) and
        its postings are stored in the entity's BASE currency. The given
        postings are then the document's amounts and are translated here —
        one arithmetic for every path — so the journal balances to the
        penny. ``postings_in_base`` is the invoice path's flag: its builder
        already translated (the preview shows exactly those legs), so only
        the row's rate/currency metadata is set.
        """
        # ---- Idempotency check ----
        existing = await db.execute(
            select(Transaction).where(
                Transaction.idempotency_key == data.idempotency_key
            )
        )
        existing_tx = existing.scalar_one_or_none()
        if existing_tx is not None:
            raise IdempotencyConflictError(
                data.idempotency_key,
                existing_tx.id,
            )

        # ---- Validate accounts (entity-ownership checked when stamped) ----
        account_ids = {p.account_id for p in data.postings}
        accounts = (
            await TransactionService._validate_accounts(
                db, account_ids, entity_id=entity_id
            )
        ) or {}

        # ---- Resolve the document currency against the entity's base ----
        from src.models.entity import Entity
        from src.services import fx

        entity = await db.get(Entity, entity_id) if entity_id is not None else None
        # Only a real string is a currency: a stubbed/absent entity must not
        # turn the base into a Mock (the F63-5 rule).
        stored_currency = (
            getattr(entity, "currency", None) if entity is not None else None
        )
        entity_currency = (
            stored_currency.strip().upper()
            if isinstance(stored_currency, str) and stored_currency.strip()
            else None
        )
        requested = (data.currency or "").strip().upper() or None
        if entity_currency is None:
            # Legacy/global scope: the request stands and is the base.
            base_currency = requested or "GBP"
            tx_currency = base_currency
        else:
            base_currency = entity_currency
            tx_currency = requested or base_currency
        foreign = tx_currency != base_currency

        if rate_e8 is None:
            try:
                rate_e8 = fx.parse_rate_e8(getattr(data, "exchange_rate", None))
            except fx.FxRateError as exc:
                raise TransactionServiceError(
                    f"exchange rate {getattr(data, 'exchange_rate', None)!r} "
                    f"is not usable: {exc.message}",
                    status_code=422,
                    error_type=fx.FxRateError.code,
                ) from None
        if rate_e8 is not None and rate_e8 <= 0:
            # A private caller may pass a stored rate; a non-positive one is
            # a corrupted row, never a usable translation.
            raise TransactionServiceError(
                f"stored exchange rate {rate_e8} is not usable: it must be "
                "greater than zero",
                status_code=422,
                error_type="fx_rate_invalid",
            )
        if foreign:
            if rate_e8 is None:
                entity_name = (
                    getattr(entity, "name", None) or "the entity"
                )
                raise TransactionServiceError(
                    f"transaction currency {tx_currency} differs from "
                    f"{entity_name}'s currency {base_currency}: supply "
                    "'exchange_rate' (base minor units per document minor, "
                    "e.g. 0.85 for £0.85/€) — a foreign document is never "
                    "translated at a guessed rate.",
                    status_code=422,
                    error_type="fx_rate_required",
                )
        else:
            if rate_e8 is not None and rate_e8 != fx.RATE_SCALE:
                raise TransactionServiceError(
                    f"transaction currency {tx_currency} is already the "
                    f"entity's currency, so its rate is 1; the supplied rate "
                    f"{getattr(data, 'exchange_rate', None)!r} would restate "
                    "a same-currency entry.",
                    status_code=422,
                    error_type="fx_rate_invalid",
                )
            rate_e8 = fx.RATE_SCALE

        # ---- Validate the entry per asset (never as one global total) ----
        # A conversion's GBP legs balance among themselves and its USD legs
        # among themselves; a global debit==credit sum would accept
        # Dr GBP / Cr USD and refuse nothing real. The account check sits
        # beside it because an account that holds two assets in one entry
        # has no single-unit balance to compare. ValueError is typed here:
        # the route turns a bare one into a 500.
        try:
            TransactionService._validate_postings(
                data.postings, currency=tx_currency
            )
        except ValueError as exc:
            raise TransactionServiceError(
                str(exc),
                status_code=422,
                error_type="transaction_unbalanced",
            ) from None
        validate_one_asset_per_account(data.postings, currency=tx_currency)

        # ---- Translate the document postings into base when needed ----
        postings = list(data.postings)
        # The document's own total, captured BEFORE translation: the row's
        # ``total_amount`` stays in the document currency (F64-3), while the
        # postings are base. A base-posting caller (the invoice builder)
        # passes it explicitly. A MULTI-ASSET entry has no single document
        # total: its total is the debit side of the nominal asset, never the
        # sum of pence and dollars.
        nominal_total: Optional[int] = None
        if len({posting_asset(p, tx_currency) for p in postings}) > 1:
            nominal_total = nominal_debit_total(postings, base_currency)
        doc_total = (
            document_total
            if document_total is not None
            else (
                nominal_total
                if nominal_total is not None
                else sum(p.debit_amount for p in data.postings)
            )
        )
        if not postings_in_base and rate_e8 != fx.RATE_SCALE:
            if any(getattr(p, "asset", None) for p in postings):
                # Translation restates every leg in the base currency; a
                # per-leg asset would then name a different scale than the
                # amount stored. A conversion is its own entry, not a
                # foreign document.
                raise TransactionServiceError(
                    "a foreign document translates every leg into the base "
                    "currency, so it cannot name per-leg assets; post the "
                    "conversion without an exchange_rate",
                    status_code=422,
                    error_type="fx_multi_asset",
                )
            debit_indexes = [
                i for i, p in enumerate(postings) if p.debit_amount
            ]
            credit_indexes = [
                i for i, p in enumerate(postings) if p.credit_amount
            ]
            try:
                base_debits, base_credits = fx.translate_entry(
                    [postings[i].debit_amount for i in debit_indexes],
                    [postings[i].credit_amount for i in credit_indexes],
                    rate_e8,
                )
            except ValueError as exc:
                raise TransactionServiceError(
                    f"transaction postings cannot be translated: {exc}",
                    status_code=422,
                    error_type="transaction_unbalanced",
                ) from None
            base_amounts: dict[int, int] = {}
            for index, amount in zip(debit_indexes, base_debits):
                base_amounts[index] = amount
            for index, amount in zip(credit_indexes, base_credits):
                base_amounts[index] = amount
            # A leg whose base amount rounds to zero cannot be a posting
            # (the schema requires one positive side); refusing by name
            # beats a ValidationError 500 or a silently dropped account.
            for index in debit_indexes + credit_indexes:
                if base_amounts[index] == 0:
                    raise TransactionServiceError(
                        "transaction postings: line "
                        f"{postings[index].description or postings[index].account_id!r} "
                        "translates to zero at this rate — the amount is too "
                        "small for the supplied rate to express.",
                        status_code=422,
                        error_type="fx_amount_too_small",
                    )
            postings = [
                PostingCreate(
                    account_id=p.account_id,
                    debit_amount=base_amounts[i] if p.debit_amount else 0,
                    credit_amount=base_amounts[i] if p.credit_amount else 0,
                    description=p.description,
                )
                for i, p in enumerate(postings)
            ]

        # ---- Create transaction ----
        total_amount = doc_total

        transaction = Transaction(
            entity_id=entity_id,
            description=data.description,
            contact_id=data.contact_id,
            currency=tx_currency,
            exchange_rate_e8=rate_e8 if foreign else None,
            base_currency=base_currency,
            status="draft",
            effective_date=data.effective_date,
            idempotency_key=data.idempotency_key,
            total_amount=total_amount,
            counterparty_required=bool(
                getattr(data, "counterparty_required", False)
            ),
            document_reference=getattr(data, "document_reference", None),
            # F3: the declared hub travels with the row, not with the
            # caller's request, so every later mirror of this entry (the
            # posting, a parity check) reads the same account the entry was
            # created with. NULL keeps the greedy pairing.
            mirror_hub_account_code=getattr(
                data, "mirror_hub_account_code", None
            ),
        )
        db.add(transaction)
        await db.flush()  # Get transaction.id for postings

        # ---- Create postings ----
        for p_data in postings:
            posting = Posting(
                transaction_id=transaction.id,
                # A posting is an EntityScoped row: written NULL-scoped, the
                # tenancy loader criteria filters it out of the transaction
                # that owns it (post_transaction then sees zero legs and
                # refuses with "unbalanced 0 != 0"). Stamp the transaction's
                # own resolved entity so the row is visible in its scope.
                entity_id=entity_id,
                account_id=p_data.account_id,
                # Attach the account now: _transaction_to_response reads its
                # code/name, and a lazy load after the commit fails in the
                # real async session.
                account=accounts.get(p_data.account_id),
                # A new posting has no VAT lines yet; marking the collection
                # loaded prevents the same MissingGreenlet on the response.
                vat_lines=[],
                # The leg's own asset must survive the constructor: with
                # NULL the mirror defaults every leg to <currency>/2, which
                # would post a USD leg as GBP at the same number.
                asset=p_data.asset,
                debit_amount=p_data.debit_amount,
                credit_amount=p_data.credit_amount,
                description=p_data.description,
            )
            db.add(posting)

        await db.commit()
        await db.refresh(transaction, attribute_names=["postings"])
        return transaction

    @staticmethod
    async def post_transaction(
        db: AsyncSession,
        transaction_id: uuid.UUID,
        ledger: str | None = None,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Transaction:
        """Post a Draft transaction — validates, assigns JE ref, sets status.

        The Formance mirror ledger is resolved from the TRANSACTION's own
        ``entity_id`` via :func:`get_ledger_for_entity` (the entity's
        ledger, or ``"main"`` for NULL-scoped legacy rows) — never a
        global guess.  An explicit ``ledger`` argument remains as an
        OVERRIDE only, for callers that resolve the ledger themselves
        (e.g. the orchestrator).

        Raises TransactionNotFoundError, TransactionNotDraftError,
        or UnbalancedTransactionError.
        """
        # ---- Load transaction with postings ----
        stmt = (
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.postings).selectinload(Posting.vat_lines),
            )
            .with_for_update()
        )
        result = await db.execute(stmt)
        transaction = result.scalar_one_or_none()

        if transaction is None:
            raise TransactionNotFoundError(transaction_id)

        if transaction.status != "draft":
            raise TransactionNotDraftError(transaction_id, transaction.status)

        # Entity authorisation (review finding 5): a caller scoped to entity A
        # must not post entity B's draft.
        if entity_id is not None and transaction.entity_id != entity_id:
            raise EntityScopeMismatchError(transaction_id)

        # ---- Validate postings (per asset, then one asset per account) ----
        # The nominal asset is the same one the mirror falls back to, so a
        # legacy NULL asset is compared as "<base or currency>/2" here and
        # in Formance without a second rule.
        currency = transaction.base_currency or transaction.currency or "GBP"
        total_debits = sum(p.debit_amount for p in transaction.postings)
        total_credits = sum(p.credit_amount for p in transaction.postings)

        if total_debits == 0 and total_credits == 0:
            raise UnbalancedTransactionError(total_debits, total_credits)
        debits_by_asset, credits_by_asset = _asset_totals(
            transaction.postings, currency
        )
        for asset, debit in debits_by_asset.items():
            credit = credits_by_asset.get(asset, 0)
            if debit != credit:
                raise UnbalancedTransactionError(debit, credit, asset=asset)
        validate_one_asset_per_account(transaction.postings, currency)

        # ---- Assign JE reference (row is locked above) ----
        # post_transaction loaded the row with FOR UPDATE, so a concurrent
        # poster blocks until this commit and then sees status != draft
        # (review finding 18).
        effective = transaction.effective_date or date.today()
        reference = await TransactionService._generate_je_reference(db, effective)

        transaction.reference = reference
        transaction.status = "posted"
        transaction.recorded_at = datetime.now(timezone.utc)
        if transaction.total_amount is None:
            # The row was created without a document total (legacy/hand-made
            # rows); stamp the posting sum. A row that already carries one —
            # a foreign document's base-currency equivalent, or a settlement
            # receipt whose cash differs from its debits by a realised FX
            # loss — keeps its own truth. A MULTI-ASSET row's stamp is the
            # nominal asset's debit side only, never a cross-asset sum.
            if len(
                {posting_asset(p, currency) for p in transaction.postings}
            ) > 1:
                transaction.total_amount = nominal_debit_total(
                    transaction.postings, currency
                )
            else:
                transaction.total_amount = total_debits

        await db.commit()
        await db.refresh(transaction, attribute_names=["postings"])

        # Post to Formance Ledger if available — the ledger follows the
        # transaction's own entity (NULL entity -> "main"), unless the
        # caller supplied an explicit override.
        await TransactionService._post_to_formance(
            db, transaction, ledger=ledger or await get_ledger_for_entity(
                db, transaction.entity_id
            )
        )

        return transaction

    @staticmethod
    async def discard_draft(
        db: AsyncSession,
        transaction_id: uuid.UUID,
    ) -> None:
        """Delete a Draft transaction — the only state a transaction may ever
        be deleted in.  Posted/reversed rows are append-only.

        F55 fix: an invoice's journal is a draft while approval is pending,
        but the invoice owns it. Discarding it here would 500 on PostgreSQL
        (the invoice FK is ON DELETE RESTRICT) or leave ``invoices.transaction_id``
        dangling where SQLite FKs are off, so it is refused up front.

        Raises TransactionNotFoundError if the transaction does not exist,
        TransactionNotDraftError if it is not in draft status, or
        TransactionOwnedByInvoiceError (422 ``transaction_owned_by_invoice``)
        if an invoice links it.
        """
        stmt = select(Transaction).where(Transaction.id == transaction_id)
        result = await db.execute(stmt)
        transaction = result.scalar_one_or_none()

        if transaction is None:
            raise TransactionNotFoundError(transaction_id)
        if transaction.status != "draft":
            raise TransactionNotDraftError(transaction_id, transaction.status)

        from src.models.invoice import Invoice

        owner_id = (
            await db.execute(
                select(Invoice.id).where(
                    Invoice.transaction_id == transaction_id
                )
            )
        ).scalar_one_or_none()
        if owner_id is not None:
            raise TransactionOwnedByInvoiceError(transaction_id, owner_id)

        await db.delete(transaction)
        await db.commit()

    @staticmethod
    async def get_transaction(
        db: AsyncSession,
        transaction_id: uuid.UUID,
    ) -> Optional[Transaction]:
        """Get a transaction by ID, including postings and their account details."""
        stmt = (
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .options(
                selectinload(Transaction.postings)
                .selectinload(Posting.account),
                selectinload(Transaction.postings)
                .selectinload(Posting.vat_lines),
            )
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    async def list_transactions(
        db: AsyncSession,
        *,
        status: Optional[str] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        contact_id: Optional[uuid.UUID] = None,
        entity_id: Optional[uuid.UUID] = None,
        exclude_invoice_linked: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Transaction], int]:
        """List transactions with optional filters. Returns (items, total_count).

        ``entity_id`` scopes the listing to one entity's transactions;
        ``None`` keeps the legacy global listing (Contract F18).

        ``exclude_invoice_linked`` drops transactions an invoice owns (F55
        fix): an invoice's journal is a draft while approval is pending, but
        the generic pending list / chat must never offer it — the invoice's
        own approve/reject/cancel path owns it.
        """
        stmt = (
            select(Transaction)
            .options(
                selectinload(Transaction.postings)
                .selectinload(Posting.account),
                selectinload(Transaction.postings)
                .selectinload(Posting.vat_lines),
            )
        )

        # ---- Filters ----
        if status:
            stmt = stmt.where(Transaction.status == status)
        if date_from:
            stmt = stmt.where(Transaction.effective_date >= date_from)
        if date_to:
            stmt = stmt.where(Transaction.effective_date <= date_to)
        if contact_id:
            stmt = stmt.where(Transaction.contact_id == contact_id)
        if entity_id is not None:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        if exclude_invoice_linked:
            from src.models.invoice import Invoice

            stmt = stmt.where(
                Transaction.id.notin_(
                    select(Invoice.transaction_id).where(
                        Invoice.transaction_id.isnot(None)
                    )
                )
            )

        # ---- Count ----
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # ---- Fetch ----
        stmt = stmt.order_by(Transaction.created_at.desc()).offset(offset).limit(limit)
        result = await db.execute(stmt)
        transactions = list(result.scalars().all())

        return transactions, total

    @staticmethod
    async def list_for_account(
        db: AsyncSession,
        code: str,
        *,
        entity_id: Optional[uuid.UUID] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        limit: int = 100,
    ) -> Optional[dict[str, Any]]:
        """Contract F37 — one account's transactions with a running balance.

        Reads the posted + reversed scope (the F2 discipline) for the
        account identified by ``code``, entity-scoped like every other
        entity read: a transaction belongs when it is in scope and has a
        posting to this account.

        Returns ``None`` when the code is unknown (or the account is
        inactive / outside the requested entity) — the route answers 404.
        Otherwise returns ``{code, name, items, running_balance_pence,
        count}``:

        - ``items`` are newest-first (effective_date DESC, id DESC); each
          carries THIS account's ``debit_pence`` / ``credit_pence`` legs,
          the transaction fields, ``contact_name`` (Contract F42 — the
          counterparty joined on ``Transaction.contact_id``; ``None`` when
          the transaction is unstamped or the contact is unknown) and
          ``balance_pence`` — the cumulative Σ debits − Σ credits from the
          oldest in-scope transaction through that row (a true running
          balance, not a window total).
        - ``running_balance_pence`` is the ENDING balance over the full
          in-scope history (independent of the date window and ``limit``).
        - ``count`` is the number of items returned.
        """
        # Imported locally: ledger_parity imports this module, so a
        # module-level import would be circular.
        from src.services.ledger_parity import IN_SCOPE_STATUSES

        account_stmt = select(Account).where(Account.code == code)
        if entity_id is not None:
            account_stmt = account_stmt.where(Account.entity_id == entity_id)
        account = (await db.execute(account_stmt)).scalars().first()
        if account is None or not account.is_active:
            return None

        stmt = (
            select(Transaction)
            .where(Transaction.status.in_(IN_SCOPE_STATUSES))
            .where(
                Transaction.id.in_(
                    select(Posting.transaction_id).where(
                        Posting.account_id == account.id
                    )
                )
            )
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.postings).selectinload(Posting.vat_lines),
            )
        )
        if entity_id is not None:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        transactions = list((await db.execute(stmt)).scalars().all())

        # ---- Contract F42: counterparty names (join on contact_id) ----
        # One batched lookup keyed on the loaded rows' contact_ids; a
        # missing / unknown contact (or an unstamped transaction) yields
        # None — a broken contact link never fails the drill-down.
        contact_ids = {tx.contact_id for tx in transactions if tx.contact_id is not None}
        contact_names: dict[uuid.UUID, str] = {}
        if contact_ids:
            name_rows = await db.execute(
                select(Contact.id, Contact.name).where(Contact.id.in_(contact_ids))
            )
            contact_names = {row.id: row.name for row in name_rows}

        ordered = sorted(
            transactions,
            key=lambda tx: (
                tx.effective_date is None,
                tx.effective_date or date.min,
                str(tx.id),
            ),
        )

        rows: list[dict[str, Any]] = []
        running = 0
        for tx in ordered:
            debit = sum(
                p.debit_amount
                for p in (tx.postings or [])
                if p.account_id == account.id
            )
            credit = sum(
                p.credit_amount
                for p in (tx.postings or [])
                if p.account_id == account.id
            )
            if debit == 0 and credit == 0:
                continue
            running += debit - credit
            rows.append(
                {
                    "transaction_id": str(tx.id),
                    "reference": tx.reference,
                    "description": tx.description,
                    "effective_date": tx.effective_date,
                    "debit_pence": debit,
                    "credit_pence": credit,
                    "status": tx.status,
                    "contact_name": contact_names.get(tx.contact_id),
                    "balance_pence": running,
                }
            )

        def in_window(row: dict[str, Any]) -> bool:
            effective = row["effective_date"]
            if effective is None:
                return date_from is None and date_to is None
            if date_from is not None and effective < date_from:
                return False
            if date_to is not None and effective > date_to:
                return False
            return True

        window = [row for row in rows if in_window(row)]
        items = window[-limit:][::-1] if limit > 0 else []

        return {
            "code": account.code,
            "name": account.name,
            "items": items,
            "running_balance_pence": running,
            "count": len(items),
        }

    @staticmethod
    async def reverse_transaction(
        db: AsyncSession,
        transaction_id: uuid.UUID,
        ledger: str | None = None,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Transaction:
        """Create a reversing (compensating) entry for a Posted transaction.

        The original transaction is set to 'reversed' status, and a new
        transaction is created with debits/credits swapped.  The new
        transaction is automatically posted, inherits the original's
        ``entity_id``, and mirrors to the ledger resolved from that entity
        (``"main"`` for NULL-scoped legacy rows) — an explicit ``ledger``
        argument remains an OVERRIDE only.
        """
        # ---- Load original ----
        stmt = (
            select(Transaction)
            .where(Transaction.id == transaction_id)
            .options(
                selectinload(Transaction.postings).selectinload(Posting.account),
                selectinload(Transaction.postings).selectinload(Posting.vat_lines),
            )
            .with_for_update()
        )
        result = await db.execute(stmt)
        original = result.scalar_one_or_none()

        if original is None:
            raise TransactionNotFoundError(transaction_id)

        if original.status != "posted":
            raise TransactionNotDraftError(transaction_id, original.status)

        if entity_id is not None and original.entity_id != entity_id:
            raise EntityScopeMismatchError(transaction_id)

        # ---- Build compensating postings ----
        reversed_postings: list[PostingCreate] = []
        for p in original.postings:
            reversed_postings.append(
                PostingCreate(
                    account_id=p.account_id,
                    # The leg's asset is part of its meaning: a reversed
                    # USD leg must stay USD, or the mirror would restate it
                    # in the base currency at two decimals.
                    asset=getattr(p, "asset", None),
                    debit_amount=p.credit_amount,  # swapped
                    credit_amount=p.debit_amount,  # swapped
                    description=f"Reversal of {p.description or 'posting'}",
                )
            )

        # ---- Create new reversing transaction (inherits the entity) ----
        nominal = original.base_currency or original.currency or "GBP"
        total = sum(pp.debit_amount for pp in reversed_postings)
        if len({posting_asset(p, nominal) for p in reversed_postings}) > 1:
            # A multi-asset reversal carries the nominal asset's debit side,
            # never the cross-asset sum.
            total = nominal_debit_total(reversed_postings, nominal)
        reversing_tx = Transaction(
            entity_id=original.entity_id,
            description=f"Reversal of {original.reference or original.id}",
            contact_id=original.contact_id,
            currency=original.currency,
            # F64-3: the reversal carries the original's rate and base so
            # the cash-basis view treats both rows alike (otherwise the
            # reversal is a "foreign row with no rate" and is excluded
            # while the entry it cancels still counts).
            exchange_rate_e8=getattr(original, "exchange_rate_e8", None),
            base_currency=getattr(original, "base_currency", None),
            # F3: a reversal is the same story backwards. The swapped legs
            # only narrate truthfully against the SAME hub; without it the
            # reversal falls back to greedy pairing and the VAT account
            # "pays" the fees and refunds again — silently. NULL stays NULL.
            mirror_hub_account_code=getattr(
                original, "mirror_hub_account_code", None
            ),
            status="posted",
            effective_date=date.today(),
            total_amount=(
                original.total_amount
                if getattr(original, "exchange_rate_e8", None)
                else total
            ),
            reference=None,
        )
        db.add(reversing_tx)
        await db.flush()

        # Generate JE reference for the reversing entry
        effective = reversing_tx.effective_date or date.today()
        reference = await TransactionService._generate_je_reference(db, effective)
        reversing_tx.reference = reference
        reversing_tx.recorded_at = datetime.now(timezone.utc)

        # Add postings
        for rp in reversed_postings:
            db.add(
                Posting(
                    transaction_id=reversing_tx.id,
                    # The reversal owns its entity, and a Posting written
                    # NULL-scoped is invisible to every scoped read of the
                    # transaction that owns it (the tenancy loader filters
                    # it out), so the reversal would come back with no
                    # legs. Stamp the reversing transaction's own entity:
                    # a NULL/global original keeps NULL.
                    entity_id=reversing_tx.entity_id,
                    account_id=rp.account_id,
                    asset=rp.asset,
                    debit_amount=rp.debit_amount,
                    credit_amount=rp.credit_amount,
                    description=rp.description,
                )
            )

        # ---- Update original ----
        original.status = "reversed"

        await db.commit()
        await db.refresh(reversing_tx, attribute_names=["postings"])

        # Mirror the reversing entry to Formance with the same pairing logic —
        # the ledger follows the ORIGINAL transaction's entity (the reversal
        # inherits it), unless an explicit override was supplied.
        await TransactionService._post_to_formance(
            db, reversing_tx, ledger=ledger or await get_ledger_for_entity(
                db, reversing_tx.entity_id
            )
        )

        return reversing_tx

    @staticmethod
    async def _post_to_formance(
        db: AsyncSession,
        transaction: Transaction,
        ledger: str = "main",
    ) -> Optional[dict[str, Any]]:
        """Mirror a transaction to the Formance Ledger as paired postings.

        Each Formance posting pairs a credit account (source) with a debit
        account (destination) — no ``world`` contra account — and carries
        the amount as an exact major-unit decimal string.  Returns None
        gracefully when Formance is not configured or unreachable.
        """
        if not os.getenv("FORNANCE_LEDGER_URL"):
            return None

        payload: Optional[dict[str, Any]] = None
        try:
            # Resolve account codes via a bulk query (no lazy loading).
            account_ids = {p.account_id for p in transaction.postings}
            codes: dict[uuid.UUID, str] = {}
            if account_ids:
                stmt = select(Account).where(Account.id.in_(account_ids))
                result = await db.execute(stmt)
                codes = {a.id: a.code for a in result.scalars().all()}

            formance_postings = build_formance_postings(
                transaction.postings,
                # F64-3: the postings are base, so the mirror is base too —
                # never the document's currency label on base amounts.
                currency=transaction.base_currency
                or transaction.currency
                or "GBP",
                codes=codes,
                # F3: an entry that declared the account its money actually
                # moved through is narrated one flow per leg against it;
                # NULL keeps the greedy pairing every pre-F3 row used.
                hub_code=getattr(
                    transaction, "mirror_hub_account_code", None
                ),
            )
            if not formance_postings:
                return None

            # Transient outage protection: the durable outbox is still a
            # follow-up, but a short retry keeps a mirror from being dropped
            # on one failed request (review finding 17).
            payload = dict(
                ledger=ledger,
                postings=formance_postings,
                reference=transaction.reference or str(transaction.id),
                timestamp=(
                    f"{transaction.effective_date.isoformat()}T00:00:00Z"
                    if transaction.effective_date
                    else None
                ),
                metadata={
                    "transaction_id": str(transaction.id),
                    "description": transaction.description or "",
                },
            )
            result = None
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    result = await formance_client.create_transaction(**payload)
                    break
                except Exception as exc:  # noqa: BLE001 — retried below
                    last_exc = exc
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (2**attempt))
            if result is None and last_exc is not None:
                raise last_exc
            logger.info(
                "Posted transaction %s to Formance Ledger (txid=%s)",
                transaction.reference or transaction.id,
                result.get("txid"),
            )
            return result
        except Exception as exc:
            logger.warning(
                "Failed to post transaction %s to Formance Ledger: %s",
                transaction.reference or transaction.id,
                exc,
            )
            if payload is not None:
                await TransactionService._enqueue_failed_mirror(
                    db,
                    transaction=transaction,
                    ledger=ledger,
                    payload=payload,
                    error=exc,
                )
            return None

    @staticmethod
    async def _enqueue_failed_mirror(
        db: AsyncSession,
        *,
        transaction: Transaction,
        ledger: str,
        payload: dict[str, Any],
        error: BaseException,
    ) -> None:
        """Record a failed mirror in the durable outbox (Finding 17).

        Never raises: the posting has already been committed to Postgres,
        and a broken outbox must not turn a booked transaction into an
        error response. A failure here is logged at ERROR because the
        mirror is then genuinely lost.
        """
        try:
            from src.services.ledger_outbox import LedgerOutboxService

            await LedgerOutboxService.enqueue(
                db,
                transaction=transaction,
                ledger=ledger,
                payload=payload,
                error=error,
            )
            logger.warning(
                "Queued the Formance mirror of %s for replay",
                transaction.reference or transaction.id,
            )
        except Exception as outbox_exc:  # noqa: BLE001 — mirrors are best effort
            logger.error(
                "Could not queue the Formance mirror of %s: %s",
                transaction.reference or transaction.id,
                outbox_exc,
            )
