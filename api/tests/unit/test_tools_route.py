"""The MCP gateway's execution seam — and the tool surface it promises.

The gateway lists 44 tools and must be able to run every one of them. Before
this route each tool was proxied to a REST endpoint whose contract had drifted
from the tool schema (``gl.*`` posted a description to an endpoint requiring
``postings``; ``vat.*`` passed a period id to a return route). The route below
runs the chat's own executor, so there is one implementation of the semantics.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import yaml
from fastapi.testclient import TestClient

from src.index import app
from src.services.tool_executor import ToolExecutor

REPO_ROOT = Path(__file__).resolve().parents[3]
GATEWAY_REGISTRY = REPO_ROOT / "skills" / "registry.yaml"


def test_the_route_runs_the_chat_executor_and_returns_its_envelope() -> None:
    with patch(
        "src.routes.tools.ToolExecutor.execute",
        new_callable=AsyncMock,
        return_value={"success": True, "result": {"id": "t1"}},
    ) as execute:
        response = TestClient(app).post(
            "/api/v1/tools/execute",
            json={"tool": "gl.record_expense", "arguments": {"description": "x", "amount": 5000}},
        )

    assert response.status_code == 200
    assert response.json() == {"success": True, "result": {"id": "t1"}}
    execute.assert_awaited_once()
    assert execute.await_args.args[1] == "gl.record_expense"


def test_a_tool_refusal_is_an_answer_not_a_transport_error() -> None:
    """A refusal about the book reaches the agent with its reason."""
    with patch(
        "src.routes.tools.ToolExecutor.execute",
        new_callable=AsyncMock,
        return_value={"success": False, "error": "No counterparty given."},
    ):
        response = TestClient(app).post(
            "/api/v1/tools/execute",
            json={"tool": "gl.record_expense", "arguments": {}},
        )

    assert response.status_code == 200
    assert response.json()["success"] is False
    assert "counterparty" in response.json()["error"]


def test_an_unknown_tool_is_a_404() -> None:
    response = TestClient(app).post(
        "/api/v1/tools/execute",
        json={"tool": "gl.launch_rocket", "arguments": {}},
    )
    assert response.status_code == 404


def test_the_route_requires_a_user() -> None:
    """No JWT, no tool: the route is mounted with the same auth as the API."""
    from src.middleware.auth import get_current_user

    app.dependency_overrides.pop(get_current_user, None)

    response = TestClient(app).post(
        "/api/v1/tools/execute",
        json={"tool": "gl.record_expense", "arguments": {}},
    )

    assert response.status_code == 401


def test_every_gateway_tool_is_supported_by_the_executor() -> None:
    """The gateway may not list a tool the executor cannot run."""
    tools = yaml.safe_load(GATEWAY_REGISTRY.read_text()) or []
    ids = {tool["id"] for tool in tools}
    assert len(ids) >= 40
    missing = ids - ToolExecutor.SUPPORTED_TOOLS
    assert missing == set()
