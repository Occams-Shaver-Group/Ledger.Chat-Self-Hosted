"""Initial-ledger setup — entity → COA → bank accounts → ledger → opening drafts.

Contract F11/F12: creates the initial ledger for a new accounting entity.

Order of operations:
  1. Refuse only when the entity's ``setup_state`` is already ``complete``
     (idempotency = refusal for finished setups, resume for partial ones).
  2. Mark ``setup_state='in_progress'`` and COMMIT before any heavy step so
     a mid-setup failure persists the state and a re-run RESUMEES instead of
     being refused.
  3. Load the COA template via ``CoaService.load_template`` (fuzzy match) —
     skipped when accounts already exist (resume).
  4. Create bank accounts via ``BankService`` — skipped when any bank
     account already exists (resume).
  5. Ensure the Formance ledger exists via ``formance_client.create_ledger``
     (tolerated; ALWAYS attempted — idempotent on the Formance side).
  6. Build the F4 ``opening-balances`` constructor facts from the request,
     run the REAL constructor, resolve codes via ``CoaService``, and create a
     DRAFT transaction via ``TransactionService.create_transaction`` — never
     posted here.  Skipped when a draft transaction already exists (resume).
     Approval happens through the orchestrator approve route.

On success ``setup_state='complete'`` is committed.  Partial data is never
deleted on failure.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Optional, Union

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import MultipleResultsFound

from src.constructors import CONSTRUCTORS, ConstructorError, resolve_from_coa
from src.constructors.facts import OpeningBalanceItem, OpeningBalancesFacts
from src.models.account import Account
from src.models.bank_account import BankAccount
from src.models.transaction import Transaction
from src.services.bank_service import BankService
from src.services.coa_service import CoaService
from src.services.entity_service import EntityNotFoundError, EntityService
from src.services.formance_client import formance_client
from src.services.ledger_parity import verify_parity
from src.services.transaction_service import TransactionService
from src.validators.bank import BankAccountCreate
from src.validators.entity import (
    EntityResponse,
    EntityStatus,
    SetupBankAccount,
    SetupOpeningBalanceItem,
    SetupOpeningBalances,
    SetupResult,
)
from src.validators.transaction import PostingCreate, TransactionCreate

logger = logging.getLogger(__name__)


class SetupError(Exception):
    """Base exception for setup errors (defaults to 409 conflict)."""

    def __init__(self, message: str, status_code: int = 409) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


async def _account_count(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID] = None,
) -> int:
    """Number of rows in the chart of accounts (scoped to ``entity_id``).

    ``None`` keeps the legacy global count (unfiltered).
    """
    stmt = select(func.count()).select_from(Account)
    if entity_id is not None:
        stmt = stmt.where(Account.entity_id == entity_id)
    result = await db.execute(stmt)
    return int(result.scalar_one_or_none() or 0)


async def _bank_count(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID] = None,
) -> int:
    """Number of bank account rows (any row, active or not; entity-scoped)."""
    stmt = select(func.count()).select_from(BankAccount)
    if entity_id is not None:
        stmt = stmt.where(BankAccount.entity_id == entity_id)
    result = await db.execute(stmt)
    return int(result.scalar_one_or_none() or 0)


async def _draft_count(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID] = None,
) -> int:
    """Number of draft transactions (entity-scoped)."""
    stmt = (
        select(func.count())
        .select_from(Transaction)
        .where(Transaction.status == "draft")
    )
    if entity_id is not None:
        stmt = stmt.where(Transaction.entity_id == entity_id)
    result = await db.execute(stmt)
    return int(result.scalar_one_or_none() or 0)


async def _resolve_leg_account(
    db: AsyncSession,
    code: str,
    by_code: dict[str, Account],
    *,
    entity_id: Optional[uuid.UUID] = None,
) -> Optional[Any]:
    """Resolve a constructor leg's account code.

    The unscoped lookup keeps the plain ``(db, code)`` service call for
    single-entity/legacy compatibility, but when ``entity_id`` is set the
    returned row must belong to THIS entity (or be a NULL-scoped legacy
    row, which F19 treats as shared). A row owned by another company is
    discarded and the entity's own COA map (``by_code``) decides — the
    ``equity_account_code`` case especially, where the code is caller-
    supplied and may exist only in another company's chart (review finding
    28). A miss is a miss; it must never fall through to another book.

    ``entity_id=None`` keeps the historic global resolution unchanged.
    """
    if entity_id is not None:
        # The scoped map holds this entity's rows.  A legacy NULL-scoped
        # row is shared (F19), so fall back to that book only — never to
        # another company's account with the same code.
        account = by_code.get(code)
        if account is not None:
            return account
        result = await db.execute(
            select(Account).where(
                Account.code == code, Account.entity_id.is_(None)
            )
        )
        return result.scalars().first()

    # Legacy unscoped call: keep the historic global resolution unchanged.
    try:
        return await CoaService.get_account_by_code(db, code)
    except MultipleResultsFound:
        return by_code.get(code)


async def _create_opening_draft(
    db: AsyncSession,
    ob: SetupOpeningBalances,
    *,
    entity_id: Optional[uuid.UUID] = None,
) -> Transaction:
    """Build the F4 opening-balances facts, run the constructor, create a draft.

    All resolution is scoped to ``entity_id`` (its COA only) so an entity's
    opening draft can never reference another entity's accounts even when
    codes collide across entities.  ``None`` keeps the legacy global scope.
    """
    # The entity's COA -> the constructor's code -> canonical class resolver.
    coa_stmt = select(Account)
    if entity_id is not None:
        coa_stmt = coa_stmt.where(Account.entity_id == entity_id)
    result = await db.execute(coa_stmt)
    orm_accounts: list[Account] = list(result.scalars().all())
    codes = resolve_from_coa(orm_accounts)

    by_code = {a.code: a for a in orm_accounts}

    def to_item(item: SetupOpeningBalanceItem) -> OpeningBalanceItem:
        name = item.name
        if not name:
            acct = by_code.get(item.code)
            name = acct.name if acct is not None else item.code
        return OpeningBalanceItem(
            code=item.code,
            name=name,
            balance_pence=item.balance_pence,
        )

    facts = OpeningBalancesFacts(
        opening_date=ob.opening_date,
        assets=[to_item(i) for i in ob.assets],
        liabilities=[to_item(i) for i in ob.liabilities],
        equity_account_code=ob.equity_account_code,
    )

    try:
        entry = CONSTRUCTORS["opening-balances"](facts, codes)
    except ConstructorError as exc:
        raise SetupError(str(exc), status_code=422) from exc

    postings: list[PostingCreate] = []
    for leg in entry.legs:
        account = await _resolve_leg_account(
            db, leg.account, by_code, entity_id=entity_id
        )
        if account is None:
            raise SetupError(
                f"Account code '{leg.account}' not found in the COA",
                status_code=404,
            )
        # Belt and braces (review finding 28): the F19 account-ownership
        # rule create_transaction applies when it is given an entity. The
        # plain (db, data) call is kept for wrapper compatibility, so the
        # same check is made here — no leg may point at another book.
        if entity_id is not None:
            account_entity = getattr(account, "entity_id", None)
            if account_entity not in (None, entity_id):
                raise SetupError(
                    f"Account code '{leg.account}' belongs to a different "
                    "entity",
                    status_code=422,
                )
        postings.append(
            PostingCreate(
                account_id=account.id,
                debit_amount=leg.debit_amount,
                credit_amount=leg.credit_amount,
                description=leg.description,
            )
        )

    # The opening entry is written in the entity's own currency (F63-5): a
    # USD company's opening draft must be USD, not the legacy default. One
    # lookup; no entity keeps GBP.
    entry_currency = "GBP"
    if entity_id is not None:
        entity = await EntityService.get_entity(db, entity_id)
        stored = getattr(entity, "currency", None)
        if isinstance(stored, str) and stored.strip():
            entry_currency = stored

    tx_data = TransactionCreate(
        description=f"Opening balances as at {ob.opening_date.isoformat()}",
        currency=entry_currency,
        effective_date=ob.opening_date,
        idempotency_key=uuid.uuid4(),
        postings=postings,
    )
    # Draft only — never posted here. Approval is the orchestrator's job.
    # The entity is passed INTO creation so create_transaction's F19
    # account-ownership validation runs on this book; stamping it afterwards
    # skipped that check entirely (Kolega finding 28).
    transaction = await TransactionService.create_transaction(
        db, tx_data, entity_id=entity_id
    )
    await db.commit()
    return transaction


async def setup_entity(
    db: AsyncSession,
    entity_id: uuid.UUID,
    template_name: str,
    bank_accounts: Optional[list[SetupBankAccount]] = None,
    opening_balances: Optional[
        Union[SetupOpeningBalances, list[SetupOpeningBalances]]
    ] = None,
) -> SetupResult:
    """Set up the initial ledger for an entity — resumable after failure.

    Raises EntityNotFoundError (404) for unknown entities and SetupError
    (409) when the entity is already fully set up.  On any mid-setup failure
    the state remains ``in_progress``: a re-run resumes (COA / bank /
    opening-balance steps skip cleanly) instead of being refused.  Partial
    data is never deleted.
    """
    entity = await EntityService.get_entity(db, entity_id)
    if entity is None:
        raise EntityNotFoundError(entity_id)

    # GUARD — refuse only a COMPLETED setup; partial setups resume.
    if entity.setup_state == "complete":
        raise SetupError(f"Entity '{entity_id}' is already set up")

    # Mark in-progress and COMMIT before any heavy step so a failure below
    # leaves 'in_progress' persisted (the resume entry point).
    if entity.setup_state != "in_progress":
        entity.setup_state = "in_progress"
        await db.commit()

    # 2. Chart of accounts (fuzzy *_vat / *_no_vat match inside CoaService).
    #    Skipped on resume when accounts already exist (entity-scoped).
    coa_accounts: list = []
    if await _account_count(db, entity_id=entity.id) == 0:
        coa_accounts = await CoaService.load_template(
            db, template_name, entity_id=entity.id
        )

    # 3. Bank accounts — skipped on resume when any bank account exists
    #    (entity-scoped).  Created via the plain (db, data) call and
    #    stamped with the entity afterwards, so callers that wrap
    #    create_account with a strict (db, data) signature keep working.
    #    The account is BORN in the entity's currency: the validator
    #    defaults to GBP, and a USD entity's account stamped GBP afterwards
    #    made every reconciliation refuse it (F63-5 verification).
    bank_account_ids: list[uuid.UUID] = []
    if await _bank_count(db, entity_id=entity.id) == 0:
        for ba in bank_accounts or []:
            created = await BankService.create_account(
                db,
                BankAccountCreate(
                    name=ba.name,
                    sort_code=ba.sort_code,
                    account_number=ba.account_number,
                    currency=getattr(entity, "currency", None) or "GBP",
                    opening_balance=ba.opening_balance,
                ),
            )
            bank_account_ids.append(created.id)
        if bank_account_ids:
            await db.execute(
                update(BankAccount)
                .where(BankAccount.id.in_(bank_account_ids))
                .values(entity_id=entity.id)
            )
            await db.commit()

    # 4. Formance ledger — ALWAYS attempted (idempotent on Formance's side);
    #    tolerated; Formance may be started later.
    await formance_client.create_ledger(entity.ledger_name)

    # 5. Opening balances -> F4 constructor -> DRAFT transaction(s).
    #    Skipped on resume when a draft transaction already exists
    #    (entity-scoped).
    opening_ids: list[uuid.UUID] = []
    draft_total = 0
    if opening_balances is not None and await _draft_count(db, entity_id=entity.id) == 0:
        sets = (
            opening_balances
            if isinstance(opening_balances, list)
            else [opening_balances]
        )
        for ob in sets:
            transaction = await _create_opening_draft(
                db, ob, entity_id=entity.id
            )
            opening_ids.append(transaction.id)
            draft_total += sum(p.debit_amount for p in transaction.postings)

    entity.setup_state = "complete"
    await db.commit()

    return SetupResult(
        entity_id=entity_id,
        coa_count=len(coa_accounts),
        bank_account_ids=bank_account_ids,
        ledger_name=entity.ledger_name,
        opening_transaction_ids=opening_ids,
        opening_draft_total_pence=draft_total,
    )


async def get_entity_status(db: AsyncSession, entity_id: uuid.UUID) -> EntityStatus:
    """Status snapshot for an entity: COA, bank accounts, drafts, ledger, parity.

    Raises EntityNotFoundError (404) for unknown entities.
    """
    entity = await EntityService.get_entity(db, entity_id)
    if entity is None:
        raise EntityNotFoundError(entity_id)

    account_count = await _account_count(db, entity_id=entity.id)
    bank_accounts = await BankService.list_accounts(db, entity_id=entity.id)
    pending, _total = await TransactionService.list_transactions(
        db, status="draft", entity_id=entity.id, limit=500
    )
    pending_responses = [
        TransactionService._transaction_to_response(t) for t in pending
    ]

    if not os.getenv("FORNANCE_LEDGER_URL"):
        formance_status, parity = "not_configured", "na"
    else:
        reachable = await formance_client.health_check()
        if not reachable:
            formance_status, parity = "unreachable", "na"
        else:
            formance_status = "reachable"
            report = await verify_parity(
                db, ledger=entity.ledger_name, entity_id=entity.id
            )
            parity = "ok" if report.ok else "drift"

    return EntityStatus(
        entity=EntityResponse.model_validate(entity),
        has_coa=account_count > 0,
        account_count=account_count,
        bank_accounts=bank_accounts,
        pending_opening_transactions=pending_responses,
        ledger_name=entity.ledger_name,
        formance=formance_status,
        parity=parity,
    )
