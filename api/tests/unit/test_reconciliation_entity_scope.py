"""Regression tests for Kolega H13 — reconciliation stays inside one book.

At HEAD ``_get_bank_transaction`` selected by id only and the three match
operations never compared the line's ``bank_account_id`` with the session's,
nor the ledger transaction's entity with the bank account's.  A session on
company A could therefore reconcile and mark a line from company B.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.bank_account import BankAccount, BankTransaction
from src.models.reconciliation import ReconciliationMatch, ReconciliationSession
from src.models.transaction import Transaction
from src.services.orchestrator import ApprovalRequiredError
from src.services.reconciliation_service import (
    BankTransactionNotFoundError,
    ReconciliationService,
    ReconciliationServiceError,
    SessionNotFoundError,
    TransactionNotFoundError,
)
from src.validators.reconciliation import (
    CreateAndMatchRequest,
    ReconciliationMatchResponse,
)

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
USER_ID = uuid.uuid4()
NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)


def _bank_account(entity_id: uuid.UUID | None) -> BankAccount:
    return BankAccount(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Current Account",
        currency="GBP",
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _session(account: BankAccount) -> ReconciliationSession:
    return ReconciliationSession(
        id=uuid.uuid4(),
        bank_account_id=account.id,
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 30),
        opening_balance=0,
        closing_balance=250000,
        status="open",
        matched_count=0,
        unmatched_count=1,
        total_bank_lines=1,
        created_at=NOW,
    )


def _bank_transaction(
    account: BankAccount, day: date = date(2026, 6, 15)
) -> BankTransaction:
    return BankTransaction(
        id=uuid.uuid4(),
        bank_account_id=account.id,
        date=day,
        description="Customer Payment",
        amount=250000,
        reference="REF001",
        type="CR",
        status="imported",
        created_at=NOW,
    )


def _ledger_transaction(
    entity_id: uuid.UUID | None, amount: int = 250000
) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0001",
        description="Customer Invoice Payment",
        currency="GBP",
        status="posted",
        total_amount=amount,
        effective_date=date(2026, 6, 15),
        entity_id=entity_id,
        created_at=NOW,
        updated_at=NOW,
    )


def _result(value: object) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = (
        value if isinstance(value, list) else [value]
    )
    return result


def _count(value: int) -> MagicMock:
    result = MagicMock()
    result.scalar_one.return_value = value
    return result


# ---------------------------------------------------------------------------
# The bank line and the session must name the same bank account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_one_to_one_refuses_a_line_from_another_bank_account() -> None:
    session = _session(_bank_account(ENTITY_A))
    foreign_line = _bank_transaction(_bank_account(ENTITY_B))

    db = AsyncMock()
    db.execute.side_effect = [_result(session), _result(foreign_line)]

    with pytest.raises(BankTransactionNotFoundError):
        await ReconciliationService.match_one_to_one(
            db,
            session_id=session.id,
            bank_transaction_id=foreign_line.id,
            transaction_id=uuid.uuid4(),
        )


@pytest.mark.asyncio
async def test_match_one_to_many_refuses_a_line_from_another_bank_account() -> None:
    session = _session(_bank_account(ENTITY_A))
    foreign_line = _bank_transaction(_bank_account(ENTITY_B))

    db = AsyncMock()
    db.execute.side_effect = [_result(session), _result(foreign_line)]

    with pytest.raises(BankTransactionNotFoundError):
        await ReconciliationService.match_one_to_many(
            db,
            session_id=session.id,
            bank_transaction_id=foreign_line.id,
            transaction_ids=[uuid.uuid4()],
        )


@pytest.mark.asyncio
async def test_create_and_match_refuses_a_line_from_another_bank_account() -> None:
    session = _session(_bank_account(ENTITY_A))
    foreign_line = _bank_transaction(_bank_account(ENTITY_B))
    data = CreateAndMatchRequest(
        bank_transaction_id=foreign_line.id,
        description="Office Supplies",
        debit_account_id=uuid.uuid4(),
        credit_account_id=uuid.uuid4(),
        amount=5000,
    )

    db = AsyncMock()
    db.execute.side_effect = [_result(session), _result(foreign_line)]

    with pytest.raises(BankTransactionNotFoundError):
        await ReconciliationService.create_and_match(db, session.id, data)


# ---------------------------------------------------------------------------
# The line must fall inside the session's date window
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_refuses_a_line_outside_the_session_window() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)
    late_line = _bank_transaction(account, day=date(2026, 7, 1))
    ledger = _ledger_transaction(ENTITY_A)

    db = AsyncMock()
    db.get.return_value = account
    db.execute.side_effect = [
        _result(session),
        _result(late_line),
        _result(ledger),
        _count(1),
        _count(0),
    ]

    with pytest.raises(ReconciliationServiceError) as exc_info:
        await ReconciliationService.match_one_to_one(
            db,
            session_id=session.id,
            bank_transaction_id=late_line.id,
            transaction_id=ledger.id,
        )

    assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# The ledger transaction must belong to the bank account's company
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_one_to_one_refuses_another_entitys_ledger_entry() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)
    foreign_ledger = _ledger_transaction(ENTITY_B)

    db = AsyncMock()
    db.get.return_value = account
    db.execute.side_effect = [
        _result(session),
        _result(line),
        _result(foreign_ledger),
        _count(1),
        _count(0),
    ]

    with pytest.raises(TransactionNotFoundError):
        await ReconciliationService.match_one_to_one(
            db,
            session_id=session.id,
            bank_transaction_id=line.id,
            transaction_id=foreign_ledger.id,
        )


@pytest.mark.asyncio
async def test_match_one_to_many_refuses_another_entitys_ledger_entry() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)
    foreign_ledger = _ledger_transaction(ENTITY_B)

    db = AsyncMock()
    db.get.return_value = account
    db.execute.side_effect = [
        _result(session),
        _result(line),
        _result([foreign_ledger]),
        _count(1),
        _count(0),
    ]

    with pytest.raises(TransactionNotFoundError):
        await ReconciliationService.match_one_to_many(
            db,
            session_id=session.id,
            bank_transaction_id=line.id,
            transaction_ids=[foreign_ledger.id],
        )


@pytest.mark.asyncio
async def test_match_within_one_book_still_succeeds() -> None:
    """The guard must not break the legitimate same-company match."""
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)
    ledger = _ledger_transaction(ENTITY_A)
    match_id = uuid.uuid4()

    db = AsyncMock()
    db.get.return_value = account
    db.commit = AsyncMock()
    db.add = MagicMock()

    async def _refresh(obj: object) -> None:
        if isinstance(obj, ReconciliationMatch):
            if obj.id is None:
                obj.id = match_id
            if obj.created_at is None:
                obj.created_at = NOW

    db.refresh = _refresh
    db.execute.side_effect = [
        _result(session),
        _result(line),
        _result(ledger),
        _count(1),
        _count(0),
    ]

    match = await ReconciliationService.match_one_to_one(
        db,
        session_id=session.id,
        bank_transaction_id=line.id,
        transaction_id=ledger.id,
    )

    assert match.match_type == "one_to_one"
    assert match.transaction_id == ledger.id
    assert line.status == "reconciled"


# ---------------------------------------------------------------------------
# create_and_match — request scope + the posting gate (financial-idor-approval)
# ---------------------------------------------------------------------------


def _create_data(line: BankTransaction) -> CreateAndMatchRequest:
    return CreateAndMatchRequest(
        bank_transaction_id=line.id,
        description="Office supplies",
        debit_account_id=uuid.uuid4(),
        credit_account_id=uuid.uuid4(),
        amount=5_000,
    )


@pytest.mark.asyncio
async def test_create_and_match_refuses_a_session_from_another_entity() -> None:
    """A session on company A's bank account is a 404 under company B's scope."""
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)

    db = AsyncMock()
    db.get.return_value = account
    db.execute.side_effect = [_result(session), _result(line)]

    with pytest.raises(SessionNotFoundError):
        await ReconciliationService.create_and_match(
            db, session.id, _create_data(line), entity_id=ENTITY_B
        )


@pytest.mark.asyncio
async def test_create_and_match_runs_the_posting_gate_before_posting() -> None:
    """The entry a reconciliation creates is still a ledger posting.

    At ef29aa0 create_and_match called ``post_transaction`` directly: a bank
    line above the approval threshold produced a posted journal with no
    approval request at all. The gate now runs with the authenticated actor.
    """
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)
    created = SimpleNamespace(id=uuid.uuid4())
    approval_id = uuid.uuid4()

    db = AsyncMock()
    db.get.side_effect = lambda model, pk, **kwargs: (
        account if model is BankAccount else SimpleNamespace(currency="GBP")
    )
    db.execute.side_effect = [_result(session), _result(line)]

    with patch(
        "src.services.reconciliation_service.TransactionService.create_transaction",
        new_callable=AsyncMock,
        return_value=created,
    ) as creating, patch(
        "src.services.orchestrator.ensure_approved",
        new_callable=AsyncMock,
        side_effect=ApprovalRequiredError(approval_id),
    ) as gate, patch(
        "src.services.reconciliation_service.TransactionService.post_transaction",
        new_callable=AsyncMock,
    ) as posting:
        with pytest.raises(ReconciliationServiceError) as exc_info:
            await ReconciliationService.create_and_match(
                db, session.id, _create_data(line), user_id=USER_ID
            )

    assert exc_info.value.status_code == 409
    # The draft is created but never posted without the decision.
    assert creating.await_args.kwargs["commit"] is False
    assert gate.await_args.args[1] == created.id
    assert gate.await_args.args[2] == USER_ID
    posting.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_create_and_match_route_passes_actor_and_entity() -> None:
    from httpx import ASGITransport, AsyncClient

    from src.config.database import get_db
    from src.index import app
    from src.middleware.auth import get_current_user

    match = ReconciliationMatchResponse(
        id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        bank_transaction_id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        match_type="new_entry",
        amount_difference=0,
        created_at=NOW,
    )
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, role="bookkeeper", is_active=True
    )
    app.dependency_overrides[get_db] = lambda: SimpleNamespace()
    try:
        with patch.object(
            ReconciliationService,
            "create_and_match",
            new_callable=AsyncMock,
            return_value=match,
        ) as calling:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    f"/api/v1/reconciliation/{match.session_id}/create-and-match",
                    params={"entity_id": str(ENTITY_A)},
                    json={
                        "bank_transaction_id": str(match.bank_transaction_id),
                        "description": "Office supplies",
                        "debit_account_id": str(uuid.uuid4()),
                        "credit_account_id": str(uuid.uuid4()),
                        "amount": 5_000,
                    },
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 201
    assert calling.await_args.kwargs["user_id"] == USER_ID
    assert calling.await_args.kwargs["entity_id"] == ENTITY_A
