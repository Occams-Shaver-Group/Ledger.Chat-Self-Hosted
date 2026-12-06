"""Contract F-MA-04 — the six migration tools on the MCP surface.

The registry is the schema source, the gateway copy is its filtered
rendering, and ``ToolExecutor`` is the one implementation both the chat and
the gateway call. These tests pin the three together without a database; the
real-Postgres behaviour lives in ``tests/integration/test_migration_tools_pg.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.services.tool_executor import (
    _HANDLERS,
    _USER_AWARE,
    ToolExecutor,
)
from src.validators.migration import MigrationValidateRequest

REPO_ROOT = Path(__file__).resolve().parents[3]
API_REGISTRY = REPO_ROOT / "api" / "src" / "skills" / "registry.yaml"
GATEWAY_REGISTRY = REPO_ROOT / "skills" / "registry.yaml"

MIGRATION_TOOL_IDS = {
    "migration.capabilities",
    "migration.stage_bundle",
    "migration.validate",
    "migration.commit",
    "migration.verify",
    "migration.rollback",
}

MIGRATION_USER_AWARE = {"migration.commit", "migration.rollback"}

REQUIRED_ARGUMENTS = {
    "migration.capabilities": [],
    "migration.stage_bundle": [
        "source_platform",
        "cutover_date",
        "currency",
        "idempotency_key",
    ],
    "migration.validate": ["job_id", "opening_tb"],
    "migration.commit": [
        "job_id",
        "opening_tb",
        "approval",
        "freeze_proof_hash",
    ],
    "migration.verify": ["job_id"],
    "migration.rollback": ["job_id", "reason"],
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


def test_the_api_registry_contains_the_six_migration_tools() -> None:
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


def test_the_gateway_registry_copies_the_six_definitions() -> None:
    api_tools = _registry(API_REGISTRY)
    gateway_tools = _registry(GATEWAY_REGISTRY)

    assert MIGRATION_TOOL_IDS <= set(gateway_tools)
    for tool_id in sorted(MIGRATION_TOOL_IDS):
        assert gateway_tools[tool_id] == api_tools[tool_id]


def test_the_executor_registers_and_dispatches_the_six_tools() -> None:
    assert MIGRATION_TOOL_IDS <= ToolExecutor.SUPPORTED_TOOLS
    for tool_id in MIGRATION_TOOL_IDS:
        assert callable(_HANDLERS[tool_id])

    assert MIGRATION_USER_AWARE <= _USER_AWARE
    assert not (MIGRATION_TOOL_IDS - MIGRATION_USER_AWARE) & _USER_AWARE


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
