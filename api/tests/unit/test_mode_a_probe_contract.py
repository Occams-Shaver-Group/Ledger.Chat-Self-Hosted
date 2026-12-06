"""Contract F-MA-05 — the migration skill's probe enters full mode.

The skill's probe is a registry question, not a live-gateway question: when
the gateway and API registries carry the five Mode A tools, the rollback tool
Chapter 7 needs, and the two required reads — and the capabilities handler
answers ``supports_atomic_commit=True`` — the skill may use the full Mode A
cutover path instead of its reduced fallback.

These assertions hold offline, with no database and no gateway process.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from src.services.tool_executor import _HANDLERS, ToolExecutor

REPO_ROOT = Path(__file__).resolve().parents[3]
API_REGISTRY = REPO_ROOT / "api" / "src" / "skills" / "registry.yaml"
GATEWAY_REGISTRY = REPO_ROOT / "skills" / "registry.yaml"

#: The five tools the probe requires before it will run the atomic cutover.
FULL_MODE_TOOLS = {
    "migration.capabilities",
    "migration.stage_bundle",
    "migration.validate",
    "migration.commit",
    "migration.verify",
}

#: Chapter 7's rollback is probed separately from the five atomic tools.
ROLLBACK_TOOL = "migration.rollback"

#: The reads the skill needs beside the migration tools.
REQUIRED_READS = {"coa.list", "report.run"}


def _registry(path: Path) -> dict[str, dict]:
    """The registry's tools, keyed by id."""
    with open(path) as handle:
        return {tool["id"]: tool for tool in (yaml.safe_load(handle) or [])}


@pytest.mark.parametrize(
    "path",
    [pytest.param(GATEWAY_REGISTRY, id="gateway"), pytest.param(API_REGISTRY, id="api")],
)
def test_the_registry_carries_the_full_mode_probe_surface(path: Path) -> None:
    tools = _registry(path)

    missing = (FULL_MODE_TOOLS | {ROLLBACK_TOOL} | REQUIRED_READS) - set(tools)
    assert missing == set()
    for tool_id in sorted(FULL_MODE_TOOLS | {ROLLBACK_TOOL} | REQUIRED_READS):
        assert tools[tool_id]["name"].strip()
        assert tools[tool_id]["description"].strip()


def test_both_registries_agree_on_the_probe_surface() -> None:
    gateway = _registry(GATEWAY_REGISTRY)
    api = _registry(API_REGISTRY)

    for tool_id in sorted(FULL_MODE_TOOLS | {ROLLBACK_TOOL} | REQUIRED_READS):
        assert gateway[tool_id] == api[tool_id]


@pytest.mark.asyncio
async def test_the_capabilities_handler_answers_atomic_commit_true() -> None:
    handler = _HANDLERS["migration.capabilities"]
    assert callable(handler)

    capabilities = await handler(None, {})

    assert capabilities["supports_atomic_commit"] is True
    assert capabilities["supports_schedules"] is True
    assert capabilities["supports_opening_items"] is True
    assert capabilities["supports_dimensions"] is False
    assert capabilities["supports_inventory"] is False

    # The probe reaches the same answer through the tool executor.
    envelope = await ToolExecutor.execute(
        None, "migration.capabilities", {}
    )
    assert envelope["success"] is True
    assert envelope["result"]["supports_atomic_commit"] is True
