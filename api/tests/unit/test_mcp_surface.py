"""The MCP surface is generated from one registry, and the docs from that.

Three artefacts must not drift: the API's tool registry, the gateway's copy,
and the two documents that describe them. Each check below fails with the
command that fixes it.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import gen_mcp_docs, sync_skill_registry  # noqa: E402


def test_the_gateway_registry_is_a_filtered_copy_of_the_api_registry() -> None:
    api_tools = sync_skill_registry.load(sync_skill_registry.API_REGISTRY)
    gateway_ids = [
        tool["id"] for tool in sync_skill_registry.load(sync_skill_registry.GATEWAY_REGISTRY)
    ]

    assert (
        sync_skill_registry.GATEWAY_REGISTRY.read_text()
        == sync_skill_registry.render(api_tools, gateway_ids)
    ), "run scripts/sync_skill_registry.py --write"


def test_the_mcp_docs_are_generated_from_the_registry() -> None:
    tools = gen_mcp_docs.load_tools()

    assert gen_mcp_docs.MCP_DOC.read_text() == gen_mcp_docs.render_mcp_documentation(
        tools
    ), "run scripts/gen_mcp_docs.py --write"
    assert gen_mcp_docs.SKILL_DOC.read_text() == gen_mcp_docs.render_skill(
        tools
    ), "run scripts/gen_mcp_docs.py --write"


def test_the_documented_api_counts_match_the_openapi() -> None:
    """The 'at a glance' numbers are pinned to the running schema."""
    from src.index import app

    spec = app.openapi()
    methods = {"get", "post", "put", "patch", "delete"}
    operations = sum(
        1 for ops in spec["paths"].values() for method in ops if method in methods
    )

    assert operations == gen_mcp_docs.API_OPERATIONS
    assert len(spec["paths"]) == gen_mcp_docs.API_PATHS


def test_the_gateway_executor_route_exists_on_the_api() -> None:
    from src.index import app

    assert "/api/v1/tools/execute" in app.openapi()["paths"]
