"""The chat tool path must not be a second door around the posting gate
(review finding 20).

Before this, ``gl.record_expense`` and friends called
``TransactionService.post_transaction`` directly: no identity, no threshold,
no approval — an LLM could post anything. The handlers now take the
authenticated user, route through ``ensure_approved`` and return a
``pending_approval`` payload when the draft is above the threshold.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from src.services import tool_executor
from src.services.orchestrator import ApprovalRequiredError
from src.services.tool_executor import (
    ToolExecutor,
    ToolExecutorError,
    _pending_approval,
    _post_with_approval,
)


def _tx(amount: int = 5000):
    from types import SimpleNamespace

    return SimpleNamespace(id=uuid.uuid4(), total_amount=amount)


def _db() -> AsyncMock:
    return AsyncMock()


@pytest.mark.asyncio
async def test_money_tool_without_a_user_is_refused() -> None:
    """No identity means no post — the chat path cannot act anonymously."""
    with pytest.raises(ToolExecutorError, match="authenticated user"):
        await _post_with_approval(
            _db(), uuid.uuid4(), None, "gl.record_expense"
        )


@pytest.mark.asyncio
async def test_below_the_threshold_posts_through_the_gate() -> None:
    db = _db()
    with (
        patch(
            "src.services.orchestrator.ensure_approved", new_callable=AsyncMock
        ) as gate,
        patch(
            "src.services.transaction_service.TransactionService.post_transaction",
            new_callable=AsyncMock,
        ) as post,
    ):
        post.return_value = _tx()
        await _post_with_approval(db, uuid.uuid4(), uuid.uuid4(), "gl.record_income")

    gate.assert_awaited_once()
    post.assert_awaited_once()


@pytest.mark.asyncio
async def test_above_the_threshold_raises_before_posting() -> None:
    approval_id = uuid.uuid4()
    with (
        patch(
            "src.services.orchestrator.ensure_approved",
            new_callable=AsyncMock,
            side_effect=ApprovalRequiredError(approval_id),
        ),
        patch(
            "src.services.transaction_service.TransactionService.post_transaction",
            new_callable=AsyncMock,
        ) as post,
    ):
        with pytest.raises(ApprovalRequiredError):
            await _post_with_approval(
                _db(), uuid.uuid4(), uuid.uuid4(), "gl.record_expense"
            )

    post.assert_not_awaited()


def test_pending_approval_payload_names_the_request_and_the_draft() -> None:
    tx = _tx(75_000)
    exc = ApprovalRequiredError(uuid.uuid4())

    payload = _pending_approval(tx, exc)

    assert payload["status"] == "pending_approval"
    assert payload["transaction_id"] == str(tx.id)
    assert payload["approval_id"] == str(exc.approval_id)
    assert payload["amount"] == 75_000
    assert "DRAFT" in payload["message"]


@pytest.mark.asyncio
async def test_execute_surfaces_approval_required_at_the_top_level() -> None:
    """The chat pipeline sees approval_required next to the result."""
    pending = {"status": "pending_approval", "approval_id": str(uuid.uuid4())}
    with patch.dict(
        tool_executor._HANDLERS,
        {"gl.record_expense": AsyncMock(return_value=pending)},
    ):
        result = await ToolExecutor.execute(
            _db(),
            "gl.record_expense",
            {"amount": 60_000},
            user_id=uuid.uuid4(),
            user_role="owner",
        )

    assert result["success"] is True
    assert result["approval_required"] == pending


@pytest.mark.asyncio
async def test_execute_passes_the_user_only_to_money_tools() -> None:
    user_id = uuid.uuid4()
    money = AsyncMock(return_value={"ok": True})
    read_only = AsyncMock(return_value={"ok": True})
    with patch.dict(
        tool_executor._HANDLERS,
        {"gl.record_expense": money, "coa.list": read_only},
    ):
        await ToolExecutor.execute(
            _db(), "gl.record_expense", {}, user_id=user_id, user_role="owner"
        )
        await ToolExecutor.execute(_db(), "coa.list", {}, user_id=user_id)

    assert money.await_args.args[2] == user_id
    assert len(read_only.await_args.args) == 2


def test_rest_post_route_enforces_the_same_gate() -> None:
    """POST /transactions/{id}/post used to post with no approval at all."""
    import os

    os.environ.setdefault(
        "DATABASE_URL", "postgresql+asyncpg://test:test@localhost:5432/test_db"
    )
    from fastapi.testclient import TestClient

    from src.index import app

    approval_id = uuid.uuid4()
    with patch(
        "src.routes.transactions.ensure_approved",
        new_callable=AsyncMock,
        side_effect=ApprovalRequiredError(approval_id),
    ):
        response = TestClient(app).post(
            f"/api/v1/transactions/{uuid.uuid4()}/post"
        )

    assert response.status_code == 409
    body = response.json()["detail"]
    assert body["type"] == "approval_required"
    assert body["approval_id"] == str(approval_id)


@pytest.mark.asyncio
async def test_an_anonymous_money_tool_never_reaches_the_handler() -> None:
    """Refused before anything is created: no junk draft in the ledger."""
    handler = AsyncMock(return_value={"ok": True})
    with patch.dict(
        tool_executor._HANDLERS, {"gl.record_expense": handler}
    ):
        result = await ToolExecutor.execute(
            _db(), "gl.record_expense", {"amount": 100}, user_id=None
        )

    handler.assert_not_awaited()
    assert result["success"] is False
    assert "authenticated user" in result["error"]


def test_pending_approval_tells_a_sole_user_they_can_finish_it() -> None:
    """The complaint that started this: "no way of completing the transaction"."""
    tx = _tx(150_000)
    exc = ApprovalRequiredError(uuid.uuid4(), levels=1, solo_approver=True)

    payload = _pending_approval(tx, exc)

    assert payload["solo_approver"] is True
    assert payload["levels_required"] == 1
    assert "only user" in payload["message"]
    assert str(exc.approval_id) in payload["message"]


def test_pending_approval_says_when_another_person_is_needed() -> None:
    tx = _tx(150_000)
    exc = ApprovalRequiredError(uuid.uuid4(), levels=2, solo_approver=False)

    payload = _pending_approval(tx, exc)

    assert payload["levels_required"] == 2
    assert "2 approvals" in payload["message"]
    assert "cannot be one of them" in payload["message"]
