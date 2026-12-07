"""SEC-F5 — a tool requires a role, not just a user id.

The chat WebSocket authorised its CONNECTION once (``chat:read`` → viewer)
and then handed whatever the model named to ``ToolExecutor``, whose only
identity test was "a user_id is present". The REST tool route runs the SAME
executor behind ``tools:write`` (accountant). Two doors, one room, different
locks — so a viewer reached posting tools through chat that the REST route
refuses.

The gate lives in ``ToolExecutor`` and defaults CLOSED: a tool needs
``tools:write`` unless it is explicitly declared read-only.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.middleware import permissions
from src.services import tool_executor as te
from src.services.tool_executor import ToolExecutor, tool_access


def _db(role: str = "viewer", *, raises: bool = False) -> AsyncMock:
    db = AsyncMock()
    if raises:
        db.get.side_effect = RuntimeError("database went away")
    else:
        db.get.return_value = SimpleNamespace(role=role)
    return db


async def _gate(
    db,
    skill: str = "gl.record_expense",
    *,
    user_id=None,
    role=None,
):
    return await ToolExecutor._refuse_unauthorised(
        db,
        skill,
        user_id=user_id,
        user_role=role,
        permission_path="/api/v1/tools/execute",
    )


# ---------------------------------------------------------------------------
# Classification — unknown tools are writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "skill",
    [
        "coa.list",
        "gl.list_transactions",
        "invoice.list",
        "report.run",
        "memory.search",
        "migration.capabilities",
        "migration.verify",
    ],
)
def test_declared_reads_are_reads(skill: str) -> None:
    assert tool_access(skill) == "read"


@pytest.mark.parametrize(
    "skill",
    [
        "gl.record_expense",
        "gl.journal_entry",
        "invoice.create",
        "vat.preview_return",
        "report.schedule",
        "migration.commit",
        "migration.rollback",
        "a.tool.added.later",
    ],
)
def test_everything_else_is_a_write(skill: str) -> None:
    """A tool added later is gated until someone classifies it."""
    assert tool_access(skill) == "write"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_viewer_cannot_run_a_write_tool() -> None:
    refusal = await _gate(_db(), user_id=uuid.uuid4(), role="viewer")

    assert refusal is not None
    assert refusal["success"] is False
    assert refusal["type"] == "permission_denied"


@pytest.mark.asyncio
async def test_an_accountant_may_run_a_write_tool() -> None:
    refusal = await _gate(_db(), user_id=uuid.uuid4(), role="accountant")
    assert refusal is None


@pytest.mark.asyncio
async def test_a_viewer_may_run_a_read_tool() -> None:
    refusal = await _gate(_db(), "coa.list", user_id=uuid.uuid4(), role="viewer")
    assert refusal is None


@pytest.mark.asyncio
async def test_a_write_with_no_identity_is_refused() -> None:
    refusal = await _gate(_db(), user_id=None, role=None)

    assert refusal["type"] == "unauthenticated_tool"


@pytest.mark.asyncio
async def test_the_role_is_resolved_from_the_database_when_not_supplied() -> None:
    """A caller that omits the role gets the truth, not a free pass."""
    refusal = await _gate(
        _db("viewer"), user_id=uuid.uuid4(), role=None
    )
    assert refusal["type"] == "permission_denied"

    allowed = await _gate(_db("owner"), user_id=uuid.uuid4(), role=None)
    assert allowed is None


@pytest.mark.asyncio
async def test_an_unreadable_user_is_refused_not_500() -> None:
    refusal = await _gate(
        _db(raises=True), user_id=uuid.uuid4(), role=None
    )
    assert refusal["type"] == "permission_denied"


@pytest.mark.asyncio
async def test_log_mode_records_the_denial_and_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERMISSION_MODE", "log")
    permissions.clear_would_be_denials()

    refusal = await _gate(_db(), user_id=uuid.uuid4(), role="viewer")

    assert refusal is None
    denials = permissions.would_be_denials()
    assert len(denials) == 1
    assert denials[0].module == "tools"
    assert denials[0].role == "viewer"
    assert denials[0].path == "/api/v1/tools/execute"
    permissions.clear_would_be_denials()


@pytest.mark.asyncio
async def test_off_mode_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERMISSION_MODE", "off")
    refusal = await _gate(_db(), user_id=uuid.uuid4(), role="viewer")
    assert refusal is None


def test_an_invalid_permission_mode_is_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERMISSION_MODE", "warn")
    with pytest.raises(ValueError):
        permissions.permission_mode()


# ---------------------------------------------------------------------------
# M23 — migration administration is owner/admin, not bookkeeping
# ---------------------------------------------------------------------------

MIGRATION_ADMIN_TOOLS = [
    "migration.stage_bundle",
    "migration.commit",
    "migration.rollback",
]


@pytest.mark.parametrize("skill", MIGRATION_ADMIN_TOOLS)
@pytest.mark.asyncio
async def test_an_accountant_cannot_run_a_migration_admin_tool(skill: str) -> None:
    """Staging, committing or rolling back a cutover replaces (or unwinds)
    a company's opening balances. ``tools:write`` alone must not permit it."""
    refusal = await _gate(_db(), skill, user_id=uuid.uuid4(), role="accountant")

    assert refusal is not None
    assert refusal["success"] is False
    assert refusal["type"] == "permission_denied"
    assert "owner or admin" in refusal["error"]


@pytest.mark.parametrize("skill", MIGRATION_ADMIN_TOOLS)
@pytest.mark.asyncio
async def test_an_owner_may_run_a_migration_admin_tool(skill: str) -> None:
    refusal = await _gate(_db("owner"), skill, user_id=uuid.uuid4(), role="owner")
    assert refusal is None


@pytest.mark.parametrize("skill", MIGRATION_ADMIN_TOOLS)
@pytest.mark.asyncio
async def test_a_viewer_cannot_run_a_migration_admin_tool(skill: str) -> None:
    """The stronger admin rule must not replace the ordinary write gate."""
    refusal = await _gate(_db("viewer"), skill, user_id=uuid.uuid4(), role="viewer")
    assert refusal["type"] == "permission_denied"


@pytest.mark.asyncio
async def test_off_mode_does_not_disable_the_admin_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PERMISSION_MODE=off switches off the module matrix, not "may this
    role perform this act at all"."""
    monkeypatch.setenv("PERMISSION_MODE", "off")
    refusal = await _gate(
        _db("accountant"),
        "migration.commit",
        user_id=uuid.uuid4(),
        role="accountant",
    )
    assert refusal["type"] == "permission_denied"
