"""Regression tests for Kolega H9 and M6 — COA mutations are entity-scoped.

At HEAD ``update_account``, ``soft_delete_account`` and ``set_vat_rate``
loaded the row by id alone and their routes accepted no company, so any
authenticated caller could edit or deactivate another company's chart of
accounts.  ``load_template`` stamped NULL accounts and built its file path
from an unvalidated template name (M6).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.account import Account
from src.routes._entity_scope import entity_scope
from src.services.coa_service import (
    AccountNotFoundError,
    ClearingAccountLockedError,
    CoaService,
    CoaServiceError,
)
from src.validators.account import AccountCreate, AccountResponse, AccountUpdate

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _resolved_scope() -> None:
    """The route tests supply ENTITY_B; avoid a live entity lookup."""
    app.dependency_overrides[entity_scope] = lambda: ENTITY_B
    yield
    app.dependency_overrides.pop(entity_scope, None)


def _account(entity_id: uuid.UUID | None = ENTITY_B) -> Account:
    return Account(
        id=uuid.uuid4(),
        entity_id=entity_id,
        code="1000",
        name="Bank Current Account",
        category="Asset",
        type="Bank",
        vat_rate=None,
        parent_id=None,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _mock_db(account: Account | None = None) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = account
    db.execute.return_value = result
    db.get.return_value = MagicMock()
    return db


# ---------------------------------------------------------------------------
# Service: every mutation requires the account to be in the selected book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_account_refuses_another_entitys_account() -> None:
    """A copied account id must not let one company edit another's COA."""
    account = _account(ENTITY_B)
    db = _mock_db(account)

    with pytest.raises(AccountNotFoundError):
        await CoaService.update_account(
            db, account.id, AccountUpdate(name="Hijacked"), entity_id=ENTITY_A
        )

    assert account.name == "Bank Current Account"
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_update_account_without_scope_only_reaches_legacy_rows() -> None:
    """No selected company means the legacy book — never an entity's row."""
    account = _account(ENTITY_B)
    db = _mock_db(account)

    with pytest.raises(AccountNotFoundError):
        await CoaService.update_account(
            db, account.id, AccountUpdate(name="Hijacked")
        )

    assert account.name == "Bank Current Account"


@pytest.mark.asyncio
async def test_reactivating_a_posted_migrations_clearing_account_is_refused() -> None:
    """The commit's clearing lock cannot be undone through a COA edit."""
    account = _account(ENTITY_B)
    account.code = "3200"
    account.category = "Equity"
    account.type = "Equity"
    account.is_active = False
    db = _mock_db(account)
    locked = MagicMock()
    locked.scalars.return_value.first.return_value = uuid.uuid4()
    db.execute.side_effect = [
        MagicMock(scalar_one_or_none=MagicMock(return_value=account)),
        locked,
    ]

    with pytest.raises(ClearingAccountLockedError):
        await CoaService.update_account(
            db,
            account.id,
            AccountUpdate(is_active=True),
            entity_id=ENTITY_B,
        )

    assert account.is_active is False


@pytest.mark.asyncio
async def test_soft_delete_account_refuses_another_entitys_account() -> None:
    account = _account(ENTITY_B)
    db = _mock_db(account)

    with pytest.raises(AccountNotFoundError):
        await CoaService.soft_delete_account(
            db, account.id, entity_id=ENTITY_A
        )

    assert account.is_active is True


@pytest.mark.asyncio
async def test_set_vat_rate_refuses_another_entitys_account() -> None:
    account = _account(ENTITY_B)
    db = _mock_db(account)

    with pytest.raises(AccountNotFoundError):
        await CoaService.set_vat_rate(
            db, account.id, "20%", entity_id=ENTITY_A
        )

    assert account.vat_rate is None


@pytest.mark.asyncio
async def test_create_account_rejects_an_unknown_entity() -> None:
    """The query scope must name a real company (Kolega H9)."""
    db = _mock_db(None)
    db.get.return_value = None  # no such entity
    data = AccountCreate(
        code="1000", name="Bank", category="Asset", type="Bank", vat_rate=None
    )

    with pytest.raises(CoaServiceError) as exc_info:
        await CoaService.create_account(db, data, entity_id=ENTITY_A)

    assert exc_info.value.status_code == 404
    db.add.assert_not_called()


# ---------------------------------------------------------------------------
# M6: template names are filenames, not paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["../../etc/passwd", "/etc/passwd", "uk_sole_trader/../../x", "UPPER", "a.b"],
)
@pytest.mark.asyncio
async def test_load_template_rejects_non_stem_names(name: str) -> None:
    """No path-like template name may reach glob/open (Kolega M6)."""
    db = _mock_db(None)

    with patch("builtins.open", MagicMock()) as mock_open:
        with pytest.raises(CoaServiceError) as exc_info:
            await CoaService.load_template(db, name)
        mock_open.assert_not_called()

    assert exc_info.value.status_code == 422

    assert db.execute.await_count == 0


# ---------------------------------------------------------------------------
# Routes: the selected company reaches the service
# ---------------------------------------------------------------------------


def _response(account: Account) -> AccountResponse:
    return AccountResponse.model_validate(account)


def _client() -> TestClient:
    return TestClient(app)


def test_update_route_passes_the_selected_entity() -> None:
    account = _account()
    with patch(
        "src.routes.coa.CoaService.update_account", new_callable=AsyncMock
    ) as mock_update:
        mock_update.return_value = _response(account)

        response = _client().patch(
            f"/api/v1/coa/{account.id}?entity_id={ENTITY_B}",
            json={"name": "Renamed"},
        )

    assert response.status_code == 200
    assert mock_update.await_args.kwargs["entity_id"] == ENTITY_B


def test_delete_route_passes_the_selected_entity() -> None:
    account = _account()
    with patch(
        "src.routes.coa.CoaService.soft_delete_account",
        new_callable=AsyncMock,
    ) as mock_delete:
        mock_delete.return_value = _response(account)

        response = _client().delete(
            f"/api/v1/coa/{account.id}?entity_id={ENTITY_B}"
        )

    assert response.status_code == 200
    assert mock_delete.await_args.kwargs["entity_id"] == ENTITY_B


def test_vat_rate_route_passes_the_selected_entity() -> None:
    account = _account()
    with patch(
        "src.routes.coa.CoaService.set_vat_rate", new_callable=AsyncMock
    ) as mock_vat:
        mock_vat.return_value = _response(account)

        response = _client().put(
            f"/api/v1/coa/{account.id}/vat-rate?entity_id={ENTITY_B}",
            json={"vat_rate": "20%"},
        )

    assert response.status_code == 200
    assert mock_vat.await_args.kwargs["entity_id"] == ENTITY_B


def test_load_template_route_passes_the_selected_entity() -> None:
    """Setup's template rows must be stamped with the new company (H9)."""
    with patch(
        "src.routes.coa.CoaService.load_template", new_callable=AsyncMock
    ) as mock_load:
        mock_load.return_value = []

        response = _client().post(
            "/api/v1/coa/templates/uk_sole_trader_vat/load"
            f"?entity_id={ENTITY_B}"
        )

    assert response.status_code == 200
    assert mock_load.await_args.kwargs["entity_id"] == ENTITY_B
