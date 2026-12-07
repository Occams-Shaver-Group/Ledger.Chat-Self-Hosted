"""M17 — Open Banking connections are scoped to the caller's entity.

The connections map was keyed by account id alone and the routes passed no
entity scope, so an authenticated caller could connect, sync or disconnect a
bank account owned by another entity.  These tests pin the service boundary
(account must belong to the scope) and the route wiring (the resolved scope is
what the service receives).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.bank_account import BankAccount
from src.services.bank_service import BankAccountNotFoundError
from src.services.open_banking_service import (
    AccountNotConnectedError,
    OpenBankingService,
    _connections,
)
from src.validators.open_banking import ConnectionResponse
from tests.unit.test_open_banking_service import _mock_result

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
ACCOUNT_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clear_connections():
    _connections.clear()
    yield
    _connections.clear()


def _account(entity_id) -> BankAccount:
    now = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)
    return BankAccount(
        id=ACCOUNT_ID,
        entity_id=entity_id,
        name="Account",
        currency="GBP",
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def _db(account) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(return_value=_mock_result(account))
    return db


# ---------------------------------------------------------------------------
# Service: ownership is enforced before anything is connected
# ---------------------------------------------------------------------------


async def test_an_account_owned_by_another_entity_is_not_found() -> None:
    db = _db(_account(ENTITY_A))

    with pytest.raises(BankAccountNotFoundError):
        await OpenBankingService.connect_account(
            db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_B
        )

    assert ACCOUNT_ID not in _connections


async def test_a_scoped_request_cannot_use_a_legacy_null_account() -> None:
    db = _db(_account(None))

    with pytest.raises(BankAccountNotFoundError):
        await OpenBankingService.connect_account(
            db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_A
        )


async def test_a_legacy_scope_cannot_use_an_entity_account() -> None:
    db = _db(_account(ENTITY_A))

    with pytest.raises(BankAccountNotFoundError):
        await OpenBankingService.connect_account(
            db, ACCOUNT_ID, "test", {}, entity_scope=None
        )


async def test_the_owner_can_connect_and_the_key_carries_the_entity() -> None:
    db = _db(_account(ENTITY_A))

    response = await OpenBankingService.connect_account(
        db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_A
    )

    assert response.status == "connected"
    assert _connections.find(ACCOUNT_ID, ENTITY_A) is not None
    # The same account id in another scope is not visible.
    assert _connections.find(ACCOUNT_ID, ENTITY_B) is None
    assert _connections.find(ACCOUNT_ID, None) is None


async def test_sync_through_another_scope_reports_not_connected() -> None:
    db = _db(_account(ENTITY_A))
    await OpenBankingService.connect_account(
        db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_A
    )

    with pytest.raises(AccountNotConnectedError):
        await OpenBankingService.fetch_transactions(
            db, ACCOUNT_ID, entity_scope=ENTITY_B
        )


async def test_disconnect_through_another_scope_reports_not_connected() -> None:
    db = _db(_account(ENTITY_A))
    await OpenBankingService.connect_account(
        db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_A
    )

    with pytest.raises(AccountNotConnectedError):
        await OpenBankingService.disconnect_account(
            db, ACCOUNT_ID, entity_scope=ENTITY_B
        )
    assert _connections.find(ACCOUNT_ID, ENTITY_A)["status"] == "connected"


async def test_status_through_another_scope_reports_not_connected() -> None:
    db = _db(_account(ENTITY_A))
    await OpenBankingService.connect_account(
        db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_A
    )

    with pytest.raises(AccountNotConnectedError):
        await OpenBankingService.get_connection_status(
            db, ACCOUNT_ID, entity_scope=ENTITY_B
        )


async def test_sync_all_does_not_touch_another_entitys_connection() -> None:
    db = _db(_account(ENTITY_A))
    await OpenBankingService.connect_account(
        db, ACCOUNT_ID, "test", {}, entity_scope=ENTITY_A
    )

    result = await OpenBankingService.sync_all(db, entity_scope=ENTITY_B)

    assert result.accounts_synced == 0
    assert result.results == {}
    assert result.total_imported == 0


# ---------------------------------------------------------------------------
# Routes: the resolved scope reaches the service
# ---------------------------------------------------------------------------


def test_connect_passes_the_resolved_entity_scope(client: TestClient) -> None:
    with patch(
        "src.routes.open_banking._resolve_scope",
        AsyncMock(return_value=ENTITY_A),
    ), patch(
        "src.routes.open_banking.OpenBankingService.connect_account",
        new_callable=AsyncMock,
    ) as connect:
        connect.return_value = ConnectionResponse(
            connection_id=uuid.uuid4(),
            bank_account_id=ACCOUNT_ID,
            provider="test",
            status="connected",
            connected_at=datetime.now(timezone.utc),
            last_sync_at=None,
            error_message=None,
        )
        response = client.post(
            "/api/v1/bank/feeds/connect",
            json={
                "bank_account_id": str(ACCOUNT_ID),
                "provider": "test",
                "credentials": {},
            },
        )

    assert response.status_code == 201
    assert connect.await_args.kwargs["entity_scope"] == ENTITY_A


def test_sync_all_passes_the_resolved_entity_scope(client: TestClient) -> None:
    with patch(
        "src.routes.open_banking._resolve_scope",
        AsyncMock(return_value=ENTITY_A),
    ), patch(
        "src.routes.open_banking.OpenBankingService.sync_all",
        new_callable=AsyncMock,
    ) as sync:
        from src.validators.open_banking import SyncAllResponse

        sync.return_value = SyncAllResponse(
            accounts_synced=0, total_imported=0, total_skipped=0, results={}
        )
        response = client.post("/api/v1/bank/feeds/sync-all")

    assert response.status_code == 200
    assert sync.await_args.kwargs["entity_scope"] == ENTITY_A


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)
