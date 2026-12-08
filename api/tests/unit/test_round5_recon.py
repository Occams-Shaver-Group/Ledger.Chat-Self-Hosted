"""Round-5 regressions: reconciliation session scope, match agreement, coa.list.

Findings covered:
  c0132cc4  reconciliation session operations had no entity scope in the
            service, so the chat tool could reach another company's session
  d7b47b51  match_one_to_one/one_to_many marked a bank line reconciled without
            checking currency or direction
  fa263106  coa.list returned every entity's chart of accounts
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.bank_account import BankAccount, BankTransaction
from src.models.reconciliation import ReconciliationMatch, ReconciliationSession
from src.models.transaction import Transaction
from src.services import tool_executor as tools
from src.services.reconciliation_service import (
    BankAccountNotFoundError,
    ReconciliationService,
    ReconciliationServiceError,
    SessionNotFoundError,
)
from src.validators.reconciliation import StartReconciliation

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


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


def _bank_account(entity_id: uuid.UUID | None, currency: str = "GBP") -> BankAccount:
    return BankAccount(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Current Account",
        currency=currency,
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
    account: BankAccount, amount: int = 250000
) -> BankTransaction:
    return BankTransaction(
        id=uuid.uuid4(),
        bank_account_id=account.id,
        date=date(2026, 6, 15),
        description="Customer Payment",
        amount=amount,
        reference="REF001",
        type="CR",
        status="imported",
        created_at=NOW,
    )


def _ledger_transaction(
    entity_id: uuid.UUID | None,
    amount: int = 250000,
    *,
    currency: str = "GBP",
) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0001",
        description="Customer Invoice Payment",
        currency=currency,
        status="posted",
        total_amount=amount,
        effective_date=date(2026, 6, 15),
        entity_id=entity_id,
        created_at=NOW,
        updated_at=NOW,
    )


def _db(account: BankAccount | None = None) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    if account is not None:
        db.get.return_value = account
    return db


def _refresh_match(db: AsyncMock) -> None:
    async def _refresh(obj: object) -> None:
        if isinstance(obj, ReconciliationMatch):
            if obj.id is None:
                obj.id = uuid.uuid4()
            if obj.created_at is None:
                obj.created_at = NOW

    db.refresh = _refresh


def _refresh_session(db: AsyncMock) -> None:
    async def _refresh(obj: object) -> None:
        if isinstance(obj, ReconciliationSession):
            if obj.id is None:
                obj.id = uuid.uuid4()
            if obj.created_at is None:
                obj.created_at = NOW

    db.refresh = _refresh


# ---------------------------------------------------------------------------
# c0132cc4 — session operations stay inside the caller's book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_one_to_one_refuses_another_entitys_session() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)
    ledger = _ledger_transaction(ENTITY_A)

    db = _db(account)
    db.execute.side_effect = [_result(session)]

    with pytest.raises(SessionNotFoundError):
        await ReconciliationService.match_one_to_one(
            db,
            session_id=session.id,
            bank_transaction_id=line.id,
            transaction_id=ledger.id,
            entity_id=ENTITY_B,
        )

    db.add.assert_not_called()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_match_one_to_one_in_the_owners_scope_still_matches() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account)
    ledger = _ledger_transaction(ENTITY_A)

    db = _db(account)
    _refresh_match(db)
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
        entity_id=ENTITY_A,
    )

    assert match.match_type == "one_to_one"
    assert line.status == "reconciled"


@pytest.mark.asyncio
async def test_an_explicit_none_scope_is_the_legacy_null_book() -> None:
    """None never means "any company": an entity-owned session is a 404."""
    account = _bank_account(ENTITY_A)
    session = _session(account)

    db = _db(account)
    db.execute.side_effect = [_result(session)]

    with pytest.raises(SessionNotFoundError):
        await ReconciliationService.close_session(db, session.id, entity_id=None)


@pytest.mark.asyncio
async def test_a_legacy_null_scoped_session_still_closes_with_none() -> None:
    account = _bank_account(None)
    session = _session(account)

    db = _db(account)
    db.execute.side_effect = [_result(session), _count(0), _count(1)]

    closed = await ReconciliationService.close_session(db, session.id, entity_id=None)

    assert closed.status == "closed"
    assert session.status == "closed"


@pytest.mark.asyncio
async def test_get_session_status_refuses_another_entitys_session() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)

    db = _db(account)
    db.execute.side_effect = [_result(session)]

    with pytest.raises(SessionNotFoundError):
        await ReconciliationService.get_session_status(
            db, session.id, entity_id=ENTITY_B
        )


@pytest.mark.asyncio
async def test_generate_report_refuses_another_entitys_session() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)

    db = _db(account)
    db.execute.side_effect = [_result(session)]

    with pytest.raises(SessionNotFoundError):
        await ReconciliationService.generate_report(
            db, session.id, entity_id=ENTITY_B
        )


@pytest.mark.asyncio
async def test_close_session_refuses_another_entitys_session() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)

    db = _db(account)
    db.execute.side_effect = [_result(session)]

    with pytest.raises(SessionNotFoundError):
        await ReconciliationService.close_session(
            db, session.id, entity_id=ENTITY_B
        )


@pytest.mark.asyncio
async def test_start_session_refuses_a_foreign_account_and_allows_null_book() -> None:
    owned = _bank_account(ENTITY_A)
    request = StartReconciliation(
        bank_account_id=owned.id,
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 30),
        opening_balance=0,
        closing_balance=0,
    )

    db = _db()
    db.execute.side_effect = [_result(owned)]
    with pytest.raises(BankAccountNotFoundError):
        await ReconciliationService.start_session(db, request, entity_id=ENTITY_B)

    legacy = _bank_account(None)
    legacy_request = request.model_copy(update={"bank_account_id": legacy.id})
    db = _db()
    _refresh_session(db)
    db.execute.side_effect = [_result(legacy), _count(3), _count(2)]
    opened = await ReconciliationService.start_session(
        db, legacy_request, entity_id=None
    )
    assert opened.bank_account_id == legacy.id


# ---------------------------------------------------------------------------
# d7b47b51 — a match must agree on magnitude, currency and direction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_match_refuses_an_opposite_direction_at_the_same_magnitude() -> None:
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account, amount=-250000)  # money out
    # A receipt of the same magnitude: debits the bank (money in).
    receipt = SimpleNamespace(
        id=uuid.uuid4(),
        entity_id=ENTITY_A,
        currency="GBP",
        total_amount=250000,
        postings=[
            SimpleNamespace(
                debit_amount=250000,
                credit_amount=0,
                account=SimpleNamespace(type="Bank", category="Asset"),
            )
        ],
    )

    db = _db(account)
    db.execute.side_effect = [_result(session), _result(line), _result(receipt)]

    with pytest.raises(ReconciliationServiceError) as exc_info:
        await ReconciliationService.match_one_to_one(
            db,
            session_id=session.id,
            bank_transaction_id=line.id,
            transaction_id=receipt.id,
        )

    assert exc_info.value.status_code == 422
    assert "direction" in exc_info.value.message
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    assert line.status == "imported"


@pytest.mark.asyncio
async def test_match_refuses_a_foreign_currency_at_the_same_magnitude() -> None:
    account = _bank_account(ENTITY_A, currency="GBP")
    session = _session(account)
    line = _bank_transaction(account, amount=250000)
    euro_entry = _ledger_transaction(ENTITY_A, amount=250000, currency="EUR")

    db = _db(account)
    db.execute.side_effect = [_result(session), _result(line), _result(euro_entry)]

    with pytest.raises(ReconciliationServiceError) as exc_info:
        await ReconciliationService.match_one_to_one(
            db,
            session_id=session.id,
            bank_transaction_id=line.id,
            transaction_id=euro_entry.id,
        )

    assert exc_info.value.status_code == 422
    assert "currency" in exc_info.value.message
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_direction_comes_from_the_entrys_bank_posting() -> None:
    """A money-out journal has a positive document total; its bank credit says out."""
    account = _bank_account(ENTITY_A)
    session = _session(account)
    line = _bank_transaction(account, amount=-5000)

    posting = SimpleNamespace(
        debit_amount=0,
        credit_amount=5000,
        account=SimpleNamespace(type="Bank", category="Asset"),
    )
    payment = SimpleNamespace(
        id=uuid.uuid4(),
        entity_id=ENTITY_A,
        currency="GBP",
        total_amount=5000,
        postings=[posting],
    )

    db = _db(account)
    _refresh_match(db)
    db.execute.side_effect = [
        _result(session),
        _result(line),
        _result(payment),
        _count(1),
        _count(0),
    ]

    match = await ReconciliationService.match_one_to_one(
        db,
        session_id=session.id,
        bank_transaction_id=line.id,
        transaction_id=payment.id,
    )

    assert match.match_type == "one_to_one"
    assert line.status == "reconciled"


@pytest.mark.asyncio
async def test_match_many_refuses_one_entry_in_another_currency() -> None:
    account = _bank_account(ENTITY_A, currency="GBP")
    session = _session(account)
    line = _bank_transaction(account, amount=350000)
    first = _ledger_transaction(ENTITY_A, amount=250000)
    second = _ledger_transaction(ENTITY_A, amount=100000, currency="EUR")

    db = _db(account)
    db.execute.side_effect = [
        _result(session),
        _result(line),
        _result([first, second]),
    ]

    with pytest.raises(ReconciliationServiceError) as exc_info:
        await ReconciliationService.match_one_to_many(
            db,
            session_id=session.id,
            bank_transaction_id=line.id,
            transaction_ids=[first.id, second.id],
        )

    assert exc_info.value.status_code == 422
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_the_match_route_passes_the_resolved_scope() -> None:
    """The route is a door to the same scoped service call, not a bypass."""
    from httpx import ASGITransport, AsyncClient

    from src.config.database import get_db
    from src.index import app
    from src.middleware.auth import get_current_user
    from src.validators.reconciliation import ReconciliationMatchResponse

    account = _bank_account(ENTITY_A)
    session = _session(account)
    match = ReconciliationMatchResponse(
        id=uuid.uuid4(),
        session_id=session.id,
        bank_transaction_id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        match_type="one_to_one",
        amount_difference=0,
        created_at=NOW,
    )
    fake_db = AsyncMock()

    async def _get(model, pk, **kwargs):
        if model is ReconciliationSession:
            return session
        return account

    fake_db.get = _get
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="accountant", is_active=True
    )
    app.dependency_overrides[get_db] = lambda: fake_db
    try:
        with patch(
            "src.routes.reconciliation.ReconciliationService.match_one_to_one",
            new_callable=AsyncMock,
            return_value=match,
        ) as matching:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    f"/api/v1/reconciliation/{session.id}/match",
                    params={"entity_id": str(ENTITY_A)},
                    json={
                        "bank_transaction_id": str(match.bank_transaction_id),
                        "transaction_ids": [str(match.transaction_id)],
                    },
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200, response.text
    assert matching.await_args.kwargs["entity_id"] == ENTITY_A


# ---------------------------------------------------------------------------
# fa263106 — coa.list is one company's chart, not the deployment's
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_coa_list_passes_the_resolved_entity_scope() -> None:
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ), patch(
        "src.services.coa_service.CoaService.list_accounts",
        AsyncMock(return_value=[]),
    ) as listing:
        result = await tools._coa_list(AsyncMock(), {})

    assert listing.await_args.kwargs["entity_id"] == ENTITY_A
    assert result["count"] == 0


# ---------------------------------------------------------------------------
# recon tool handlers — the service's request object and the resolved scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recon_start_builds_the_request_and_passes_the_scope() -> None:
    account_id = uuid.uuid4()
    session = MagicMock()
    session.model_dump.return_value = {"id": str(uuid.uuid4())}

    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ), patch(
        "src.services.reconciliation_service.ReconciliationService.start_session",
        AsyncMock(return_value=session),
    ) as start:
        result = await tools._recon_start(
            AsyncMock(),
            {
                "bank_account_id": str(account_id),
                "start_date": "2026-06-01",
                "statement_date": "2026-06-30",
                "opening_balance": 0,
                "statement_balance": 500000,
            },
        )

    data = start.await_args.args[1]
    assert isinstance(data, StartReconciliation)
    assert data.bank_account_id == account_id
    assert data.start_date == date(2026, 6, 1)
    assert data.end_date == date(2026, 6, 30)
    assert data.closing_balance == 500000
    assert start.await_args.kwargs["entity_id"] == ENTITY_A
    assert result == {"id": session.model_dump.return_value["id"]}


@pytest.mark.asyncio
async def test_recon_start_refuses_without_a_period() -> None:
    with pytest.raises(tools.ToolExecutorError):
        await tools._recon_start(
            AsyncMock(), {"bank_account_id": str(uuid.uuid4())}
        )


@pytest.mark.asyncio
async def test_recon_handlers_pass_the_resolved_scope() -> None:
    match = MagicMock()
    match.model_dump.return_value = {"id": str(uuid.uuid4())}
    status = MagicMock()
    status.model_dump.return_value = {"status": "open"}
    report = MagicMock()
    report.model_dump.return_value = {"session_id": str(uuid.uuid4())}

    params = {
        "reconciliation_id": str(uuid.uuid4()),
        "bank_transaction_id": str(uuid.uuid4()),
        "transaction_id": str(uuid.uuid4()),
    }
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ), patch(
        "src.services.reconciliation_service.ReconciliationService.match_one_to_one",
        AsyncMock(return_value=match),
    ) as matching, patch(
        "src.services.reconciliation_service.ReconciliationService.get_session_status",
        AsyncMock(return_value=status),
    ) as reading, patch(
        "src.services.reconciliation_service.ReconciliationService.generate_report",
        AsyncMock(return_value=report),
    ) as reporting:
        await tools._recon_match(AsyncMock(), params)
        await tools._recon_status(AsyncMock(), params)
        await tools._recon_report(AsyncMock(), params)

    assert matching.await_args.kwargs["entity_id"] == ENTITY_A
    assert reading.await_args.kwargs["entity_id"] == ENTITY_A
    assert reporting.await_args.kwargs["entity_id"] == ENTITY_A
