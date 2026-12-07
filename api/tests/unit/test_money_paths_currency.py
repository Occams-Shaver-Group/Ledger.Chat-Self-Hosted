"""F3: the three money-writing paths follow the entity's currency (F63-5).

Reconciliation's create-and-match wrote ``currency="GBP"`` for every book;
setup's opening-balance draft was stamped with its entity only AFTER creation,
so it was born GBP; and a recurring transaction template hard-coded GBP while
its invoice sibling resolved the active entity. Each is driven here through the
real service method with a fake session: a USD entity's row is USD, a GBP
entity's is unchanged.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.account import Account
from src.models.bank_account import BankAccount
from src.models.reconciliation import ReconciliationSession
from src.models.transaction import Transaction
from src.services.reconciliation_service import (
    BankTransactionNotFoundError,
    ReconciliationService,
)
from src.services.recurring_service import RecurringService
from src.services.setup_service import _create_opening_draft
from src.validators.entity import SetupOpeningBalances, SetupOpeningBalanceItem
from src.validators.reconciliation import CreateAndMatchRequest

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _result(rows=(), scalar=None) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows)
    if scalar is None and len(rows) == 1:
        scalar = rows[0]
    result.scalar_one_or_none.return_value = scalar
    return result


def _account(code: str, entity_id) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=f"Account {code}",
        category="Asset" if code == "1000" else "Equity",
        type="Bank" if code == "1000" else "Equity",
        is_active=True,
        entity_id=entity_id,
    )


# ---------------------------------------------------------------------------
# 1. Reconciliation create-and-match
# ---------------------------------------------------------------------------


def _bank_tx() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        bank_account_id=uuid.uuid4(),
        date=date(2026, 11, 20),
        description="Card sale",
        amount=5_000,
        status="imported",
        matched_transaction_id=None,
        contact_id=None,
    )


ACCOUNT_UNSET = object()


async def _create_and_match(
    bank_account: BankAccount,
    *,
    entity: SimpleNamespace | None = None,
    session_bank_account_id: object = ACCOUNT_UNSET,
) -> tuple[dict, dict]:
    """Run create_and_match; return the create_transaction call args.

    ``entity`` is what ``db.get(Entity, ...)`` answers: the entity's currency
    must win over the bank account's.

    H13 — a reconciliation session owns ONE bank account, and the service
    correctly refuses a line whose ``bank_account_id`` differs from the
    session's. The default session is therefore scoped to the line's own
    account; ``session_bank_account_id`` lets a test scope it to a DIFFERENT
    account to prove the guard still refuses (it is not weakened).
    """
    from src.models.entity import Entity

    bt = _bank_tx()
    session = ReconciliationSession(
        id=uuid.uuid4(),
        bank_account_id=(
            bt.bank_account_id
            if session_bank_account_id is ACCOUNT_UNSET
            else session_bank_account_id
        ),
        status="open",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
    )
    db = AsyncMock()
    db.add = MagicMock()

    async def _get(model, pk, **kwargs):
        if entity is not None and model is Entity:
            return entity
        return bank_account

    db.get = AsyncMock(side_effect=_get)
    db.execute.side_effect = [
        _result([session]),   # _get_open_session
        _result([bt]),        # _get_bank_transaction
        _result(),            # conditional UPDATE (rowcount ignored by mock)
        _result(scalar=1),    # _update_session_counts: matched
        _result(scalar=0),    # _update_session_counts: unmatched
    ]

    async def _refresh(obj):
        from src.models.reconciliation import ReconciliationMatch

        if isinstance(obj, ReconciliationMatch):
            obj.id = obj.id or uuid.uuid4()
            obj.created_at = obj.created_at or NOW

    db.refresh = _refresh

    created = Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0007",
        description="Card sale",
        currency=bank_account.currency,
        status="posted",
        total_amount=5_000,
        effective_date=bt.date,
        created_at=NOW,
        updated_at=NOW,
    )

    data = CreateAndMatchRequest(
        bank_transaction_id=bt.id,
        description="Card sale",
        debit_account_id=uuid.uuid4(),
        credit_account_id=uuid.uuid4(),
        amount=5_000,
    )

    with patch(
        "src.services.reconciliation_service.TransactionService.create_transaction",
        new_callable=AsyncMock,
        return_value=created,
    ) as mock_create, patch(
        "src.services.reconciliation_service.TransactionService.post_transaction",
        new_callable=AsyncMock,
        return_value=created,
    ), patch(
        # The posting gate is not what these tests exercise; the anonymous
        # service call here would otherwise be refused (F-approval).
        "src.services.orchestrator.ensure_approved",
        new_callable=AsyncMock,
    ) as mock_gate:
        await ReconciliationService.create_and_match(db, session.id, data)

    mock_gate.assert_awaited_once()
    return mock_create.await_args.args[1], mock_create.await_args.kwargs


def _bank_account(entity_id, currency: str) -> BankAccount:
    return BankAccount(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Current",
        currency=currency,
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.asyncio
async def test_reconciliation_uses_the_banks_entity_and_currency() -> None:
    entity_id = uuid.uuid4()
    txn_data, kwargs = await _create_and_match(_bank_account(entity_id, "USD"))

    assert txn_data.currency == "USD"
    assert kwargs["entity_id"] == entity_id


@pytest.mark.asyncio
async def test_reconciliation_without_an_entity_keeps_gbp() -> None:
    txn_data, kwargs = await _create_and_match(_bank_account(None, "GBP"))

    assert txn_data.currency == "GBP"
    assert kwargs["entity_id"] is None


@pytest.mark.asyncio
async def test_a_setup_created_usd_account_reconciles_without_a_refusal() -> None:
    """Setup now creates the account USD; the reconcile creates a USD entry."""
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, currency="USD")
    txn_data, kwargs = await _create_and_match(
        _bank_account(entity_id, entity.currency), entity=entity
    )

    assert txn_data.currency == "USD"
    assert kwargs["entity_id"] == entity_id


@pytest.mark.asyncio
async def test_the_entity_currency_wins_over_a_pre_fix_gbp_bank_account() -> None:
    """Setup used to stamp GBP on a USD entity's account; the entity wins."""
    entity_id = uuid.uuid4()
    txn_data, kwargs = await _create_and_match(
        _bank_account(entity_id, "GBP"),
        entity=SimpleNamespace(id=entity_id, currency="USD"),
    )

    assert txn_data.currency == "USD"
    assert kwargs["entity_id"] == entity_id


@pytest.mark.asyncio
async def test_without_an_entity_the_accounts_own_currency_is_used() -> None:
    txn_data, kwargs = await _create_and_match(_bank_account(None, "EUR"))

    assert txn_data.currency == "EUR"
    assert kwargs["entity_id"] is None


@pytest.mark.asyncio
async def test_without_an_entity_or_a_currency_it_is_gbp() -> None:
    txn_data, kwargs = await _create_and_match(_bank_account(None, ""))

    assert txn_data.currency == "GBP"
    assert kwargs["entity_id"] is None


@pytest.mark.asyncio
async def test_a_session_still_refuses_a_line_from_another_account() -> None:
    """H13 — scoping the fixture must not weaken the guard it exists for.

    The session owns a DIFFERENT bank account than the line: create_and_match
    must answer like a missing line (404) before it creates or posts anything.
    """
    bank_account = _bank_account(uuid.uuid4(), "GBP")

    with pytest.raises(BankTransactionNotFoundError):
        await _create_and_match(
            bank_account, session_bank_account_id=uuid.uuid4()
        )


# ---------------------------------------------------------------------------
# 2. Setup opening-balance draft
# ---------------------------------------------------------------------------

OPENING = SetupOpeningBalances(
    opening_date=date(2026, 4, 6),
    equity_account_code="3000",
    assets=[SetupOpeningBalanceItem(code="1000", balance_pence=1_000_00)],
)


async def _opening_transaction(entity_currency: str) -> tuple[Transaction, object]:
    entity_id = uuid.uuid4()
    bank = _account("1000", entity_id)
    equity = _account("3000", entity_id)
    db = AsyncMock()
    db.execute.return_value = _result([bank, equity])
    captured: dict = {}

    async def _fake_create(db_, data, **kwargs):
        captured["data"] = data
        tx = MagicMock()
        tx.id = uuid.uuid4()
        tx.entity_id = kwargs.get("entity_id")
        return tx

    entity = SimpleNamespace(id=entity_id, currency=entity_currency)
    with patch(
        "src.services.setup_service.EntityService.get_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.setup_service.CoaService.get_account_by_code",
        AsyncMock(side_effect=lambda _db, code: {"1000": bank, "3000": equity}.get(code)),
    ), patch(
        "src.services.setup_service.TransactionService.create_transaction",
        AsyncMock(side_effect=_fake_create),
    ):
        tx = await _create_opening_draft(db, OPENING, entity_id=entity_id)

    return tx, captured["data"]


@pytest.mark.asyncio
async def test_setup_opening_draft_is_in_the_entity_currency() -> None:
    tx, data = await _opening_transaction("USD")

    assert data.currency == "USD"
    assert tx.entity_id is not None


@pytest.mark.asyncio
async def test_setup_opening_draft_for_gbp_is_unchanged() -> None:
    _, data = await _opening_transaction("GBP")

    assert data.currency == "GBP"


# ---------------------------------------------------------------------------
# 3. Recurring transaction template
# ---------------------------------------------------------------------------


def _recurring_objects():
    template = SimpleNamespace(next_run_date=date(2026, 11, 20))
    detail = SimpleNamespace(
        description="Rent",
        contact_id=None,
        debit_account_id=uuid.uuid4(),
        credit_account_id=uuid.uuid4(),
        amount_pence=80_000,
    )
    return template, detail


async def _recurring_transaction(entity) -> Transaction:
    template, detail = _recurring_objects()
    db = AsyncMock()
    db.execute.return_value = _result([entity] if entity is not None else [])
    added: list = []
    db.add = lambda obj: added.append(obj)
    db.flush = AsyncMock()

    with patch(
        "src.services.transaction_service.TransactionService._generate_je_reference",
        new_callable=AsyncMock,
        return_value="JE-2026-0009",
    ):
        await RecurringService._create_transaction_from_template(db, template, detail)

    return next(obj for obj in added if isinstance(obj, Transaction))


@pytest.mark.asyncio
async def test_recurring_transaction_uses_the_active_entity_currency() -> None:
    entity_id = uuid.uuid4()
    tx = await _recurring_transaction(
        SimpleNamespace(id=entity_id, currency="USD")
    )

    assert tx.currency == "USD"
    assert tx.entity_id == entity_id


@pytest.mark.asyncio
async def test_recurring_transaction_with_no_entity_keeps_gbp() -> None:
    tx = await _recurring_transaction(None)

    assert tx.currency == "GBP"
    assert tx.entity_id is None
