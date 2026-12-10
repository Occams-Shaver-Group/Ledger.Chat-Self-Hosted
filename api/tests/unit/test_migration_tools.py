"""Contract F-MA-04 — the migration tools on the MCP surface.

The registry is the schema source, the gateway copy is its filtered
rendering, and ``ToolExecutor`` is the one implementation both the chat and
the gateway call. These tests pin the three together without a database; the
real-Postgres behaviour lives in ``tests/integration/test_migration_tools_pg.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from src.services import tool_executor as tools
from src.services.migration_batch_service import MigrationBatchService
from src.services.tool_executor import (
    _HANDLERS,
    _USER_AWARE,
    ToolExecutor,
    ToolExecutorError,
)
from src.validators.migration import (
    MigrationApprovalResult,
    MigrationValidateRequest,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
# The API registry sits beside the package; resolving from the api directory
# (not the repo root) also works when only api/ is mounted into the test
# container at /app.
API_REGISTRY = (
    Path(__file__).resolve().parents[2] / "src" / "skills" / "registry.yaml"
)
GATEWAY_REGISTRY = REPO_ROOT / "skills" / "registry.yaml"

MIGRATION_TOOL_IDS = {
    "migration.capabilities",
    "migration.stage_bundle",
    "migration.validate",
    "migration.approve",
    "migration.commit",
    "migration.verify",
    "migration.rollback",
    "migration.settle_opening_item",
}

MIGRATION_USER_AWARE = {
    "migration.approve",
    "migration.commit",
    "migration.rollback",
    "migration.settle_opening_item",
}

REQUIRED_ARGUMENTS = {
    "migration.capabilities": [],
    "migration.stage_bundle": [
        "source_platform",
        "cutover_date",
        "currency",
        "idempotency_key",
    ],
    "migration.validate": ["job_id", "opening_tb"],
    "migration.approve": ["job_id", "scope", "payload_hash"],
    "migration.commit": [
        "job_id",
        "opening_tb",
        "approval",
        "freeze_proof_hash",
    ],
    "migration.verify": ["job_id"],
    "migration.rollback": ["job_id", "reason"],
    "migration.settle_opening_item": [
        "item_id",
        "bank_account_id",
        "amount_minor",
        "settled_on",
        "idempotency_key",
    ],
}

CAPABILITIES = {
    "version": "0.1",
    "cmif_version": "1",
    "supports_atomic_commit": True,
    "supports_schedules": True,
    "supports_dimensions": False,
    "supports_inventory": False,
    "supports_opening_items": True,
}


def _registry(path: Path) -> dict[str, dict]:
    """The registry's tools, keyed by id."""
    with open(path) as handle:
        return {tool["id"]: tool for tool in (yaml.safe_load(handle) or [])}


def test_the_api_registry_contains_the_migration_tools() -> None:
    tools = _registry(API_REGISTRY)

    assert MIGRATION_TOOL_IDS <= set(tools)
    for tool_id in MIGRATION_TOOL_IDS:
        tool = tools[tool_id]
        # The chat registry test pins the category set, so the cutover tools
        # join the existing GL group rather than opening a new category.
        assert tool["category"] == "GL"
        assert tool["name"].strip()
        assert tool["description"].strip()
        assert tool["example"].strip()
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert set(schema.get("required") or []) == set(
            REQUIRED_ARGUMENTS[tool_id]
        )


def test_the_gateway_registry_copies_the_migration_definitions() -> None:
    if not GATEWAY_REGISTRY.exists():
        pytest.skip("skills/registry.yaml is not mounted in this test container")
    api_tools = _registry(API_REGISTRY)
    gateway_tools = _registry(GATEWAY_REGISTRY)

    assert MIGRATION_TOOL_IDS <= set(gateway_tools)
    for tool_id in sorted(MIGRATION_TOOL_IDS):
        assert gateway_tools[tool_id] == api_tools[tool_id]


def test_the_executor_registers_and_dispatches_the_migration_tools() -> None:
    assert MIGRATION_TOOL_IDS <= ToolExecutor.SUPPORTED_TOOLS
    for tool_id in MIGRATION_TOOL_IDS:
        assert callable(_HANDLERS[tool_id])

    assert MIGRATION_USER_AWARE <= _USER_AWARE
    assert not (MIGRATION_TOOL_IDS - MIGRATION_USER_AWARE) & _USER_AWARE
    # Approving a cutover is an administrative act, not bookkeeping.
    assert "migration.approve" in tools._ADMIN_ONLY_TOOLS
    # Settling an opening item posts against opening balances and the REST
    # route is owner/admin; the MCP/chat door must match it.
    assert "migration.settle_opening_item" in tools._ADMIN_ONLY_TOOLS
    assert tools.tool_access("migration.approve") == "write"


@pytest.mark.asyncio
async def test_an_accountant_cannot_settle_through_the_mcp_door() -> None:
    """REST is owner/admin; MCP/chat must refuse the same role."""
    response = await ToolExecutor.execute(
        None,
        "migration.settle_opening_item",
        {},
        user_id=uuid.uuid4(),
        user_role="accountant",
    )

    assert response["type"] == "permission_denied"


@pytest.mark.asyncio
async def test_migration_capabilities_reports_the_build_flags() -> None:
    envelope = await ToolExecutor.execute(
        None, "migration.capabilities", {}
    )

    assert envelope["success"] is True
    assert envelope["result"] == CAPABILITIES


def test_validate_schema_accepts_an_unbalanced_tb_to_answer_false() -> None:
    """Validate must be able to say ``valid: false``, not fail parsing."""
    request = MigrationValidateRequest(
        opening_tb={
            "description": "MIG-TB-001",
            "effective_date": "2026-06-30",
            "postings": [
                {"account_code": "1200", "debit_amount": 1000},
                {"account_code": "3000", "credit_amount": 999},
            ],
        }
    )

    debits = sum(p.debit_amount for p in request.opening_tb.postings)
    credits = sum(p.credit_amount for p in request.opening_tb.postings)
    assert debits != credits


# ---------------------------------------------------------------------------
# migration.approve — the MCP door onto the recorded four-eyes approval
# ---------------------------------------------------------------------------

BATCH_ID = uuid.uuid4()
APPROVER_ID = uuid.uuid4()
ENTITY_ID = uuid.uuid4()
PAYLOAD_HASH = "a" * 64


def _approval_result() -> MigrationApprovalResult:
    return MigrationApprovalResult(
        batch_id=BATCH_ID,
        approver_user_id=APPROVER_ID,
        approver_name="A. Approver",
        scope="batch + cutover date",
        approved_at=datetime(2026, 6, 30, 17, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_approve_handler_records_the_callers_identity_and_scope() -> None:
    db = AsyncMock()
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_ID)
    ), patch.object(
        MigrationBatchService,
        "approve_batch",
        AsyncMock(return_value=_approval_result()),
    ) as approve:
        result = await tools._migration_approve(
            db,
            {
                "job_id": str(BATCH_ID),
                "scope": "reviewed the opening TB",
                "reason": "ignored when scope is present",
                "payload_hash": PAYLOAD_HASH,
            },
            APPROVER_ID,
        )

    assert result["approver_user_id"] == str(APPROVER_ID)
    assert result["batch_id"] == str(BATCH_ID)
    # The caller's authenticated id is the approver, and the request is
    # scoped to the same company the other cutover tools resolve.
    assert approve.await_args.args[3] == APPROVER_ID
    assert approve.await_args.kwargs["entity_id"] == ENTITY_ID
    data = approve.await_args.args[2]
    assert data.scope == "reviewed the opening TB"
    assert data.payload_hash == PAYLOAD_HASH


@pytest.mark.asyncio
async def test_approve_handler_accepts_reason_as_the_scope_alias() -> None:
    db = AsyncMock()
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_ID)
    ), patch.object(
        MigrationBatchService,
        "approve_batch",
        AsyncMock(return_value=_approval_result()),
    ) as approve:
        await tools._migration_approve(
            db,
            {
                "job_id": str(BATCH_ID),
                "reason": "reviewed the manifest",
                "payload_hash": PAYLOAD_HASH,
            },
            APPROVER_ID,
        )

    assert approve.await_args.args[2].scope == "reviewed the manifest"


@pytest.mark.asyncio
async def test_approve_handler_refuses_an_anonymous_caller() -> None:
    db = AsyncMock()
    with patch.object(
        MigrationBatchService, "approve_batch", AsyncMock()
    ) as approve, pytest.raises(ToolExecutorError) as raised:
        await tools._migration_approve(
            db, {"job_id": str(BATCH_ID), "scope": "reviewed"}, None
        )

    assert "authenticated" in str(raised.value)
    approve.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_handler_requires_a_scope_or_reason() -> None:
    db = AsyncMock()
    with patch.object(
        MigrationBatchService, "approve_batch", AsyncMock()
    ) as approve, pytest.raises(ToolExecutorError) as raised:
        await tools._migration_approve(
            db, {"job_id": str(BATCH_ID)}, APPROVER_ID
        )

    assert "scope" in str(raised.value).lower()
    approve.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_handler_requires_the_signed_payload_hash() -> None:
    db = AsyncMock()
    with patch.object(
        MigrationBatchService, "approve_batch", AsyncMock()
    ) as approve, pytest.raises(ToolExecutorError) as raised:
        await tools._migration_approve(
            db,
            {"job_id": str(BATCH_ID), "scope": "reviewed"},
            APPROVER_ID,
        )

    assert "payload_hash" in str(raised.value)
    approve.assert_not_awaited()


@pytest.mark.asyncio
async def test_approve_tool_is_dispatchable_through_the_executor() -> None:
    db = AsyncMock()
    with patch.object(
        tools, "_request_display", AsyncMock(return_value=("GBP", {}))
    ), patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_ID)
    ), patch.object(
        MigrationBatchService,
        "approve_batch",
        AsyncMock(return_value=_approval_result()),
    ) as approve:
        envelope = await ToolExecutor.execute(
            db,
            "migration.approve",
            {
                "job_id": str(BATCH_ID),
                "scope": "reviewed the opening TB",
                "payload_hash": PAYLOAD_HASH,
            },
            user_id=APPROVER_ID,
            user_role="owner",
        )

    assert envelope["success"] is True, envelope
    assert envelope["result"]["approver_user_id"] == str(APPROVER_ID)
    approve.assert_awaited_once()
