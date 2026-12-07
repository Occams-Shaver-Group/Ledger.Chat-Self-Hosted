"""Third-round tool-executor controls: allow-lists and entity-scoped lookup."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from src.services import tool_executor as tools

ENTITY_A = uuid.uuid4()


@pytest.mark.asyncio
async def test_account_edit_refuses_a_field_the_tool_does_not_own() -> None:
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ):
        result = await tools._coa_edit_account(
            AsyncMock(),
            {"code": "1000", "is_active": False},
        )

    assert result["edited"] is False
    assert "is_active" in result["reason"]


@pytest.mark.asyncio
async def test_contact_edit_refuses_a_field_the_tool_does_not_own() -> None:
    result = await tools._contact_edit(
        AsyncMock(),
        {"contact_id": str(uuid.uuid4()), "entity_id": str(uuid.uuid4())},
    )

    assert result["edited"] is False
    assert "entity_id" in result["reason"]


@pytest.mark.asyncio
async def test_account_lookup_is_entity_scoped() -> None:
    db = AsyncMock()
    result = AsyncMock()
    result.scalar_one_or_none = lambda: None
    db.execute.return_value = result

    account = await tools._scoped_account(
        db, code="1000", entity_id=ENTITY_A
    )

    assert account is None
    statement = str(db.execute.await_args.args[0])
    assert "accounts.entity_id" in statement


@pytest.mark.asyncio
async def test_account_delete_does_not_fall_back_to_another_book() -> None:
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ), patch.object(
        tools, "_scoped_account", AsyncMock(return_value=None)
    ) as lookup:
        result = await tools._coa_delete_account(
            AsyncMock(), {"code": "1000"}
        )

    assert result["deleted"] is False
    assert lookup.await_args.kwargs["entity_id"] == ENTITY_A
