"""Round 4 regressions: bank and recurring cross-entity scope.

Findings 1, 2, 4, 9 and 10 of the round-4 scan.  Finding 3 is already
enforced at the bank-rules routes and is covered by the route tests that
ship with those routes; no code there was changed.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/test_db",
)

from src.index import app
from src.models.bank_account import BankAccount, BankTransaction
from src.models.contact import Contact
from src.models.recurring import RecurringTemplate
from src.routes._entity_scope import entity_scope
from src.services.bank_service import (
    BankAccountNotFoundError,
    BankService,
    BankServiceError,
    BankTransactionNotFoundError,
)
from src.services.recurring_service import (
    RecurringService,
    RecurringServiceError,
    TemplateNotFoundError,
)
from src.services.tool_executor import (
    ToolExecutorError,
    _bank_list_accounts,
    _bank_transactions,
)
from src.validators.bank import BankImportResult, BankTransactionResponse
from src.validators.recurring import RecurringTemplateCreate, RecurringTemplateResponse

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=UTC)
TODAY = date(2026, 6, 27)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.delete = AsyncMock()
    return db


def _mock_result(return_value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = return_value
    result.scalar_one.return_value = 1
    result.scalars.return_value.all.return_value = (
        return_value if isinstance(return_value, list) else [return_value]
    )
    return result


def _account(entity_id, *, account_id=None) -> BankAccount:
    return BankAccount(
        id=account_id or uuid.uuid4(),
        entity_id=entity_id,
        name="Current account",
        sort_code="20-00-00",
        account_number="12345678",
        currency="GBP",
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _transaction(account: BankAccount) -> BankTransaction:
    return BankTransaction(
        id=uuid.uuid4(),
        bank_account_id=account.id,
        date=TODAY,
        description="Card payment",
        amount=-500,
        status="imported",
        created_at=NOW,
    )


def _contact(entity_id) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        entity_id=entity_id,
        type="supplier",
        name="Supplier",
        country="GB",
        payment_terms="Net 30",
        currency="GBP",
        created_at=NOW,
        updated_at=NOW,
    )


def _template(entity_id) -> RecurringTemplate:
    return RecurringTemplate(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Monthly rent",
        template_type="transaction",
        frequency="monthly",
        next_run_date=TODAY,
        end_type="never",
        is_active=True,
        run_count=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _update_body(*, entity_id=None) -> RecurringTemplateCreate:
    return RecurringTemplateCreate(
        name="Updated rent",
        template_type="transaction",
        frequency="monthly",
        next_run_date=TODAY,
        end_type="never",
        entity_id=entity_id,
        transaction_detail={
            "description": "Rent",
            "debit_account_id": uuid.uuid4(),
            "credit_account_id": uuid.uuid4(),
            "amount_pence": 100_000,
        },
    )


def _transaction_response(tx: BankTransaction) -> BankTransactionResponse:
    return BankTransactionResponse(
        id=tx.id,
        bank_account_id=tx.bank_account_id,
        bank_account_name="Current account",
        date=tx.date,
        description=tx.description,
        amount=tx.amount,
        reference=None,
        type=None,
        fitid=None,
        import_hash=None,
        status=tx.status,
        matched_transaction_id=None,
        contact_id=tx.contact_id,
        category=tx.category,
        created_at=tx.created_at,
    )


def _template_response(entity_id) -> RecurringTemplateResponse:
    return RecurringTemplateResponse(
        id=uuid.uuid4(),
        name="Monthly rent",
        template_type="transaction",
        frequency="monthly",
        next_run_date=TODAY,
        end_type="never",
        is_active=True,
        entity_id=entity_id,
        run_count=0,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def scope_a():
    """Resolve every request in this test to ENTITY_A."""
    app.dependency_overrides[entity_scope] = lambda: ENTITY_A
    try:
        yield ENTITY_A
    finally:
        app.dependency_overrides.pop(entity_scope, None)


# ===========================================================================
# Finding 1 — statement import routes are entity-scoped
# ===========================================================================


@pytest.mark.asyncio
async def test_import_csv_service_refuses_another_entities_account(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_B)
    mock_db.execute.return_value = _mock_result(account)

    with pytest.raises(BankAccountNotFoundError):
        await BankService.import_csv(
            mock_db,
            account_id=account.id,
            file_content=b"Date,Description,Amount\n01/06/2026,Test,100\n",
            entity_id=ENTITY_A,
        )

    stmt = mock_db.execute.await_args.args[0]
    assert "bank_accounts.entity_id" in str(stmt)
    assert ENTITY_A in stmt.compile().params.values()
    mock_db.add.assert_not_called()
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_import_csv_service_accepts_an_account_in_scope(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_A)
    mock_db.execute.side_effect = [
        _mock_result(account),  # account lookup
        _mock_result([]),  # existing hashes
    ]

    result = await BankService.import_csv(
        mock_db,
        account_id=account.id,
        file_content=b"Date,Description,Amount\n01/06/2026,Test,-5.00\n",
        entity_id=ENTITY_A,
    )

    assert result.imported_count == 1


@pytest.mark.asyncio
async def test_import_ofx_service_refuses_another_entities_account(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_B)
    mock_db.execute.return_value = _mock_result(account)

    with pytest.raises(BankAccountNotFoundError):
        await BankService.import_ofx(
            mock_db,
            account_id=account.id,
            file_content=b"not parsed",
            entity_id=ENTITY_A,
        )


@pytest.mark.asyncio
async def test_import_csv_route_threads_the_resolved_scope(
    client: TestClient, scope_a
) -> None:
    account_id = uuid.uuid4()
    with patch(
        "src.routes.bank.BankService.import_csv", new_callable=AsyncMock
    ) as import_csv:
        import_csv.return_value = BankImportResult(imported_count=1)
        response = client.post(
            f"/api/v1/bank/import/csv?account_id={account_id}",
            files={
                "file": (
                    "statement.csv",
                    b"Date,Description,Amount\n01/06/2026,Test,100\n",
                    "text/csv",
                )
            },
        )

    assert response.status_code == 200
    assert import_csv.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_import_ofx_route_threads_the_resolved_scope(
    client: TestClient, scope_a
) -> None:
    account_id = uuid.uuid4()
    with patch(
        "src.routes.bank.BankService.import_ofx", new_callable=AsyncMock
    ) as import_ofx:
        import_ofx.return_value = BankImportResult(imported_count=1)
        response = client.post(
            f"/api/v1/bank/import/ofx?account_id={account_id}",
            files={"file": ("statement.ofx", b"OFXHEADER:100\n", "application/x-ofx")},
        )

    assert response.status_code == 200
    assert import_ofx.await_args.kwargs["entity_id"] == ENTITY_A


# ===========================================================================
# Finding 4 — list / categorize are scoped and contacts checked
# ===========================================================================


@pytest.mark.asyncio
async def test_list_transactions_refuses_another_entities_account(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_B)
    mock_db.execute.return_value = _mock_result(account)

    with pytest.raises(BankAccountNotFoundError):
        await BankService.list_transactions(
            mock_db, account_id=account.id, entity_id=ENTITY_A
        )


@pytest.mark.asyncio
async def test_list_transactions_route_maps_a_scope_miss_to_404(
    client: TestClient, scope_a
) -> None:
    account_id = uuid.uuid4()
    with patch(
        "src.routes.bank.BankService.list_transactions", new_callable=AsyncMock
    ) as list_transactions:
        list_transactions.side_effect = BankAccountNotFoundError(str(account_id))
        response = client.get(
            f"/api/v1/bank/transactions?account_id={account_id}"
        )

    assert response.status_code == 404
    assert list_transactions.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_categorize_refuses_a_transaction_on_another_entities_account(
    mock_db: AsyncMock,
) -> None:
    foreign_account = _account(ENTITY_B)
    tx = _transaction(foreign_account)
    mock_db.execute.return_value = _mock_result(tx)
    mock_db.get = AsyncMock(return_value=foreign_account)

    with pytest.raises(BankTransactionNotFoundError):
        await BankService.categorize_transaction(
            mock_db,
            transaction_id=tx.id,
            category="Office costs",
            entity_id=ENTITY_A,
        )

    assert tx.category is None
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_categorize_refuses_another_entities_contact(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_A)
    tx = _transaction(account)
    foreign_contact = _contact(ENTITY_B)
    mock_db.execute.return_value = _mock_result(tx)

    async def _get(model, identifier, **kwargs):
        if model is BankAccount:
            return account
        if model is Contact:
            return foreign_contact
        return None

    mock_db.get = _get

    with pytest.raises(BankServiceError) as exc_info:
        await BankService.categorize_transaction(
            mock_db,
            transaction_id=tx.id,
            contact_id=foreign_contact.id,
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 404
    assert tx.contact_id is None
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_categorize_refuses_a_missing_contact(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_A)
    tx = _transaction(account)
    mock_db.execute.return_value = _mock_result(tx)

    async def _get(model, identifier, **kwargs):
        if model is BankAccount:
            return account
        if model is Contact:
            return None
        return None

    mock_db.get = _get

    with pytest.raises(BankServiceError) as exc_info:
        await BankService.categorize_transaction(
            mock_db,
            transaction_id=tx.id,
            contact_id=uuid.uuid4(),
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 404
    assert tx.contact_id is None


@pytest.mark.asyncio
async def test_categorize_accepts_a_contact_in_the_same_book(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_A)
    tx = _transaction(account)
    contact = _contact(ENTITY_A)
    mock_db.execute.return_value = _mock_result(tx)

    async def _get(model, identifier, **kwargs):
        if model is BankAccount:
            return account
        if model is Contact:
            return contact
        return None

    mock_db.get = _get

    result = await BankService.categorize_transaction(
        mock_db,
        transaction_id=tx.id,
        contact_id=contact.id,
        category="Office costs",
        entity_id=ENTITY_A,
    )

    assert result.contact_id == contact.id
    assert result.status == "categorized"
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_categorize_rejects_an_overlong_category(
    mock_db: AsyncMock,
) -> None:
    account = _account(ENTITY_A)
    tx = _transaction(account)
    mock_db.execute.return_value = _mock_result(tx)
    mock_db.get = AsyncMock(return_value=account)

    with pytest.raises(BankServiceError) as exc_info:
        await BankService.categorize_transaction(
            mock_db,
            transaction_id=tx.id,
            category="x" * 101,
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 422
    assert tx.category is None


@pytest.mark.asyncio
async def test_categorize_route_threads_the_resolved_scope(
    client: TestClient, scope_a
) -> None:
    account = _account(ENTITY_A)
    tx = _transaction(account)
    with patch(
        "src.routes.bank.BankService.categorize_transaction",
        new_callable=AsyncMock,
    ) as categorize:
        categorize.return_value = _transaction_response(tx)
        response = client.patch(
            f"/api/v1/bank/transactions/{tx.id}/categorize",
            json={"category": "Office costs"},
        )

    assert response.status_code == 200
    assert categorize.await_args.kwargs["entity_id"] == ENTITY_A


# ===========================================================================
# Findings 2 and 9 — recurring mutations are entity-scoped
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method_name",
    ["skip_next", "pause_template", "resume_template", "delete_template"],
)
async def test_recurring_mutations_refuse_another_entities_template(
    mock_db: AsyncMock, method_name: str
) -> None:
    template = _template(ENTITY_B)
    mock_db.get = AsyncMock(return_value=template)

    with pytest.raises(TemplateNotFoundError):
        await getattr(RecurringService, method_name)(
            mock_db, template.id, entity_id=ENTITY_A
        )

    mock_db.commit.assert_not_called()
    mock_db.delete.assert_not_called()


@pytest.mark.asyncio
async def test_update_template_refuses_another_entities_template(
    mock_db: AsyncMock,
) -> None:
    template = _template(ENTITY_B)
    mock_db.get = AsyncMock(return_value=template)

    with pytest.raises(TemplateNotFoundError):
        await RecurringService.update_template(
            mock_db, template.id, _update_body(), entity_id=ENTITY_A
        )

    assert template.name == "Monthly rent"
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_pause_template_accepts_the_owning_entity(
    mock_db: AsyncMock,
) -> None:
    template = _template(ENTITY_A)
    mock_db.get = AsyncMock(return_value=template)

    result = await RecurringService.pause_template(
        mock_db, template.id, entity_id=ENTITY_A
    )

    assert result.is_active is False
    assert template.is_active is False
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_delete_template_accepts_the_owning_entity(
    mock_db: AsyncMock,
) -> None:
    template = _template(ENTITY_A)
    mock_db.get = AsyncMock(return_value=template)

    await RecurringService.delete_template(
        mock_db, template.id, entity_id=ENTITY_A
    )

    mock_db.delete.assert_awaited_once_with(template)
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_update_template_refuses_rebinding_to_another_company(
    mock_db: AsyncMock,
) -> None:
    template = _template(ENTITY_A)
    mock_db.get = AsyncMock(return_value=template)

    with pytest.raises(RecurringServiceError) as exc_info:
        await RecurringService.update_template(
            mock_db,
            template.id,
            _update_body(entity_id=ENTITY_B),
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 403
    assert template.entity_id == ENTITY_A
    assert template.name == "Monthly rent"


@pytest.mark.asyncio
async def test_update_template_route_threads_the_resolved_scope(
    client: TestClient, scope_a
) -> None:
    template_id = uuid.uuid4()
    with patch(
        "src.routes.recurring.RecurringService.update_template",
        new_callable=AsyncMock,
    ) as update:
        update.return_value = _template_response(ENTITY_A)
        response = client.patch(
            f"/api/v1/recurring/templates/{template_id}",
            json={
                "name": "Updated rent",
                "template_type": "transaction",
                "frequency": "monthly",
                "next_run_date": "2026-07-01",
                "end_type": "never",
                "transaction_detail": {
                    "description": "Rent",
                    "debit_account_id": str(uuid.uuid4()),
                    "credit_account_id": str(uuid.uuid4()),
                    "amount_pence": 100_000,
                },
            },
        )

    assert response.status_code == 200
    assert update.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "http_method", "suffix", "service_name"),
    [
        ("skip_next", "post", "/skip", "skip_next"),
        ("pause_template", "post", "/pause", "pause_template"),
        ("resume_template", "post", "/resume", "resume_template"),
        ("delete_template", "delete", "", "delete_template"),
    ],
)
async def test_recurring_mutation_routes_thread_the_resolved_scope(
    client: TestClient,
    scope_a,
    method_name: str,
    http_method: str,
    suffix: str,
    service_name: str,
) -> None:
    template_id = uuid.uuid4()
    with patch(
        f"src.routes.recurring.RecurringService.{service_name}",
        new_callable=AsyncMock,
    ) as service:
        if service_name == "delete_template":
            service.return_value = None
        else:
            service.return_value = _template_response(ENTITY_A)
        response = getattr(client, http_method)(
            f"/api/v1/recurring/templates/{template_id}{suffix}"
        )

    assert response.status_code in (200, 204)
    assert service.await_args.kwargs["entity_id"] == ENTITY_A


# ===========================================================================
# Finding 10 — the chat bank listing tool is entity-scoped
# ===========================================================================


@pytest.mark.asyncio
async def test_bank_list_accounts_tool_scopes_to_the_active_entity() -> None:
    db = AsyncMock()
    db.execute.return_value = _mock_result([SimpleNamespace(id=ENTITY_A)])

    with patch(
        "src.services.bank_service.BankService.list_accounts",
        new_callable=AsyncMock,
    ) as list_accounts:
        list_accounts.return_value = []
        result = await _bank_list_accounts(db, {})

    assert result == []
    assert list_accounts.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_bank_list_accounts_tool_refuses_an_ambiguous_deployment() -> None:
    db = AsyncMock()
    db.execute.return_value = _mock_result(
        [SimpleNamespace(id=ENTITY_A), SimpleNamespace(id=ENTITY_B)]
    )

    with patch(
        "src.services.bank_service.BankService.list_accounts",
        new_callable=AsyncMock,
    ) as list_accounts, pytest.raises(ToolExecutorError):
        await _bank_list_accounts(db, {})

    list_accounts.assert_not_called()


@pytest.mark.asyncio
async def test_bank_transactions_tool_passes_the_entity_scope() -> None:
    db = AsyncMock()
    db.execute.return_value = _mock_result([SimpleNamespace(id=ENTITY_A)])
    account = _account(ENTITY_A)

    with patch(
        "src.services.bank_service.BankService.list_transactions",
        new_callable=AsyncMock,
    ) as list_transactions:
        list_transactions.return_value = ([], 0)
        await _bank_transactions(
            db, {"bank_account_id": str(account.id), "status": "all"}
        )

    assert list_transactions.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_a_null_scoped_template_is_not_mutable_from_a_scoped_caller() -> None:
    """NULL is the legacy book, not a template shared by every company."""
    template = RecurringTemplate(
        id=uuid.uuid4(),
        entity_id=None,
        template_type="transaction",
        name="Legacy rent",
        frequency="monthly",
        next_run_date=date(2026, 7, 1),
        is_active=True,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=template)

    with pytest.raises(TemplateNotFoundError):
        await RecurringService._load_scoped_template(
            db, template.id, entity_id=ENTITY_A
        )


@pytest.mark.asyncio
async def test_an_unscoped_bank_listing_is_the_null_book_not_every_company() -> None:
    db = AsyncMock()
    db.execute.return_value = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = []

    await BankService.list_accounts(db, entity_id=None)

    sql = str(db.execute.await_args.args[0])
    assert "bank_accounts.entity_id IS NULL" in sql
