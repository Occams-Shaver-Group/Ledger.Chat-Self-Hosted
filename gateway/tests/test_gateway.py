"""Tests for MCP Gateway endpoints."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# Set the registry path to the project-level skills directory before importing server
os.environ.setdefault(
    "SKILL_REGISTRY_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "skills", "registry.yaml"),
)

from src.server import app

TEST_TOKEN = "test-token"


@pytest_asyncio.fixture
async def client(monkeypatch) -> AsyncClient:
    """Async client for the FastAPI test app.

    The gateway is authenticated by default (finding 11), so the fixture
    configures a token and sends it — every test below therefore exercises
    the authenticated path unless it says otherwise.
    """
    from src import server

    monkeypatch.setattr(server, "MCP_AUTH_TOKEN", TEST_TOKEN)
    monkeypatch.setattr(server, "MCP_ALLOW_UNAUTHENTICATED", False)
    # The suite exercises the existing write tools through the executor;
    # the read-only default has dedicated tests below.
    monkeypatch.setattr(server, "MCP_ALLOW_WRITES", True)
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    ) as ac:
        yield ac


@pytest.mark.asyncio
async def test_health_check(client: AsyncClient) -> None:
    """GET /health is 200 only when the backend answers (finding 31)."""
    from unittest.mock import AsyncMock, patch

    with patch(
        "src.server._probe_backend",
        new_callable=AsyncMock,
        return_value=(True, 200, None),
    ):
        resp = await client.get("/health")

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["backend_status"] == 200
    assert data["backend"]


@pytest.mark.asyncio
async def test_health_is_503_when_the_backend_is_unreachable(
    client: AsyncClient,
) -> None:
    """A gateway must not report ok while its backend is down."""
    from unittest.mock import AsyncMock, patch

    with patch(
        "src.server._probe_backend",
        new_callable=AsyncMock,
        return_value=(False, None, "connection refused"),
    ):
        resp = await client.get("/health")

    assert resp.status_code == 503
    data = resp.json()
    assert data["status"] == "degraded"
    assert data["error"] == "connection refused"
    assert data["backend_status"] is None


@pytest.mark.asyncio
async def test_health_is_503_when_the_backend_returns_an_error(
    client: AsyncClient,
) -> None:
    from unittest.mock import AsyncMock, patch

    with patch(
        "src.server._probe_backend",
        new_callable=AsyncMock,
        return_value=(False, 500, None),
    ):
        resp = await client.get("/health")

    assert resp.status_code == 503
    assert resp.json()["backend_status"] == 500


@pytest.mark.asyncio
async def test_root_endpoint(client: AsyncClient) -> None:
    """GET / returns service info."""
    resp = await client.get("/")
    assert resp.status_code == 200
    data = resp.json()
    assert data["service"] == "Agentic Accounting MCP Gateway"
    assert "endpoints" in data
    assert "tools_count" in data


@pytest.mark.asyncio
async def test_initialize(client: AsyncClient) -> None:
    """MCP initialize returns server info + capabilities."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {},
    }
    resp = await client.post("/message", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["jsonrpc"] == "2.0"
    assert data["id"] == 1
    assert "result" in data
    result = data["result"]
    assert result["protocolVersion"] == "0.1.0"
    assert result["serverInfo"]["name"] == "agentic-accounting-mcp"
    assert "tools" in result["capabilities"]
    assert "resources" in result["capabilities"]


@pytest.mark.asyncio
async def test_tools_list(client: AsyncClient) -> None:
    """MCP tools/list returns all tools."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/list",
        "params": {},
    }
    resp = await client.post("/message", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert "result" in data
    result = data["result"]
    assert "tools" in result
    tools = result["tools"]
    assert len(tools) >= 25  # At least 25 tools

    # Check tool format
    for tool in tools:
        assert "name" in tool
        assert "description" in tool
        assert "inputSchema" in tool

    # Verify some expected tools
    tool_names = {t["name"] for t in tools}
    assert "coa.list" in tool_names
    assert "gl.record_expense" in tool_names
    assert "contact.create" in tool_names
    assert "bank.import_csv" in tool_names
    assert "recon.start" in tool_names
    assert "invoice.create" in tool_names
    assert "vat.preview_return" in tool_names
    assert "report.run" in tool_names


@pytest.mark.asyncio
async def test_tools_call_unknown_tool(client: AsyncClient) -> None:
    """MCP tools/call with unknown tool returns error."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "nonexistent.tool", "arguments": {}},
    }
    resp = await client.post("/message", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert "error" in data
    assert data["error"]["code"] == -32601


@pytest.mark.asyncio
async def test_resources_list(client: AsyncClient) -> None:
    """MCP resources/list returns static resources."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "resources/list",
        "params": {},
    }
    resp = await client.post("/message", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert "result" in data
    resources = data["result"]["resources"]
    assert len(resources) > 0
    # Check for COA templates
    uris = [r["uri"] for r in resources]
    assert any("coa://" in u for u in uris)
    assert any("bank://" in u for u in uris)


def test_sse_event_format() -> None:
    """SSE event formatter produces valid wire-format output.

    SSE streaming with infinite heartbeats cannot be unit tested with
    ASGI transports (they never trigger ``request.is_disconnected()``).
    Instead we verify that ``_sse_event()`` emits correct protocol bytes,
    and test streaming end-to-end with a real server in integration.
    """
    from src.server import _sse_event

    wire = _sse_event("endpoint", '{"uri":"/message"}')
    assert wire == 'event: endpoint\ndata: {"uri":"/message"}\n\n'

    wire2 = _sse_event("server_info", '{"name":"test","version":"1.0"}')
    assert wire2.startswith("event: server_info\n")
    assert '{"name":"test","version":"1.0"}' in wire2
    assert wire2.endswith("\n\n")


@pytest.mark.asyncio
async def test_message_method_not_found(client: AsyncClient) -> None:
    """MCP unknown method returns error."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "nonexistent/method",
    }
    resp = await client.post("/message", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert "error" in data
    assert data["error"]["code"] == -32601


# ── Tool-contract fixes (review finding 14) ────────────────────────────────


def test_every_listed_tool_has_an_endpoint_mapping() -> None:
    """tools/list must not promise tools that cannot be called."""
    from src.server import get_registry

    registry = get_registry()
    missing = [
        tool["name"]
        for tool in registry.get_all_tools()
        if registry.get_endpoint(tool["name"]) is None
    ]
    assert missing == []


def test_every_non_file_tool_runs_through_the_api_executor() -> None:
    """One implementation: no tool may be mapped to a guessed REST route."""
    from src.server import get_registry

    registry = get_registry()
    for tool in registry.get_all_tools():
        name = tool["name"]
        endpoint = registry.get_endpoint(name)
        if name in registry.FILE_TOOLS:
            assert endpoint["method"] == "POST_FILE"
            continue
        assert endpoint["path"] == registry.EXECUTOR_PATH, name
        assert endpoint["special"] == "tool_executor", name


@pytest.mark.asyncio
async def test_a_tool_call_goes_through_the_api_executor(monkeypatch) -> None:
    """One implementation: the gateway posts {tool, arguments}, not a REST guess."""
    from src import server

    captured = {}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None, **k):
            import httpx

            captured["url"] = url
            captured["json"] = json
            return httpx.Response(200, json={"success": True, "result": {"id": "t1"}})

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(server, "_api_auth_headers", AsyncMock(return_value={}))

    registry = server.get_registry()
    endpoint = registry.get_endpoint("gl.record_expense")
    result = await server.proxy_to_api(
        "gl.record_expense", endpoint, {"description": "x", "amount": 5000}
    )

    assert captured["url"].endswith("/api/v1/tools/execute")
    assert captured["json"] == {
        "tool": "gl.record_expense",
        "arguments": {"description": "x", "amount": 5000},
    }
    assert result["success"] is True


@pytest.mark.asyncio
async def test_a_tool_refusal_is_marked_as_an_mcp_error(monkeypatch) -> None:
    """A 200 with success:false must still read as a failed tool call."""
    from src import server

    async def fake_proxy(tool_name, endpoint_info, arguments):
        return {"success": False, "error": "No counterparty given."}

    monkeypatch.setattr(server, "proxy_to_api", fake_proxy)
    monkeypatch.setattr(server, "MCP_ALLOW_WRITES", True)
    response = await server.handle_tools_call(
        1, {"name": "gl.record_expense", "arguments": {}}
    )

    result = response["result"]
    assert result["isError"] is True
    assert "counterparty" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_query_params_are_collected_for_post_too(monkeypatch, tmp_path) -> None:
    """bank.import_csv needs account_id in the query on a POST."""
    from src import server

    captured = {}

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, files=None, params=None, json=None, **k):
            captured["params"] = params
            import httpx

            return httpx.Response(200, json={"ok": True})

    monkeypatch.setenv("IMPORT_DIR", str(tmp_path))
    import shutil
    csv_path = tmp_path / "statement.csv"
    csv_path.write_text("date,amount\n")

    async def _run():
        import httpx

        original = httpx.AsyncClient
        httpx.AsyncClient = _FakeClient
        try:
            return await server.proxy_to_api(
                "bank.import_csv",
                {
                    "method": "POST_FILE",
                    "path": "/api/v1/bank/import/csv",
                    "query_params": ["account_id"],
                },
                {"account_id": "acc-1", "file_path": str(csv_path)},
            )
        finally:
            httpx.AsyncClient = original

    await _run()
    assert captured["params"] == {"account_id": "acc-1"}


@pytest.mark.asyncio
async def test_upload_outside_import_dir_is_refused(monkeypatch, tmp_path) -> None:
    from src import server

    monkeypatch.setattr(server, "API_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("IMPORT_DIR", str(tmp_path / "imports"))
    with pytest.raises(RuntimeError, match="must be inside"):
        await server._proxy_file_upload(
            "http://127.0.0.1:9/api/v1/bank/import/csv",
            {},
            {},
            {"file_path": "/etc/hosts"},
        )


@pytest.mark.asyncio
async def test_message_requires_token_when_configured(client, monkeypatch) -> None:
    from src import server

    monkeypatch.setattr(server, "MCP_AUTH_TOKEN", "secret-token")
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    resp = await client.post("/message", json=payload)
    assert resp.status_code == 401

    resp = await client.post(
        "/message",
        json=payload,
        headers={"Authorization": "Bearer secret-token"},
    )
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_gateway_refuses_when_no_token_is_configured(
    client: AsyncClient, monkeypatch
) -> None:
    """Finding 11: a missing token is a misconfiguration, not an open door."""
    from src import server

    monkeypatch.setattr(server, "MCP_AUTH_TOKEN", "")
    monkeypatch.setattr(server, "MCP_ALLOW_UNAUTHENTICATED", False)
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    resp = await client.post("/message", json=payload)
    assert resp.status_code == 503
    assert "MCP_AUTH_TOKEN" in resp.json()["error"]["message"]

    # SSE is the other way in, and it is closed too.
    resp = await client.get("/sse")
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_local_trust_requires_the_explicit_opt_in(
    client: AsyncClient, monkeypatch
) -> None:
    """Without a token, local trust only happens when asked for by name."""
    from src import server

    monkeypatch.setattr(server, "MCP_AUTH_TOKEN", "")
    monkeypatch.setattr(server, "MCP_ALLOW_UNAUTHENTICATED", True)
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    resp = await client.post("/message", json=payload)
    assert resp.status_code == 200
    assert resp.json()["result"]["tools"]


@pytest.mark.asyncio
async def test_startup_refuses_without_token(monkeypatch) -> None:
    """The process does not come up unauthenticated by accident."""
    from src import server

    monkeypatch.setattr(server, "MCP_AUTH_TOKEN", "")
    monkeypatch.setattr(server, "MCP_ALLOW_UNAUTHENTICATED", False)

    with pytest.raises(RuntimeError, match="MCP_AUTH_TOKEN"):
        async with server.lifespan(server.app):
            pass


@pytest.mark.asyncio
async def test_startup_warns_but_allows_explicit_local_trust(
    monkeypatch, capsys
) -> None:
    from src import server

    monkeypatch.setattr(server, "MCP_AUTH_TOKEN", "")
    monkeypatch.setattr(server, "MCP_ALLOW_UNAUTHENTICATED", True)

    async with server.lifespan(server.app):
        pass

    assert "WITHOUT authentication" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_health_reports_the_auth_mode(client: AsyncClient) -> None:
    """An operator reading /health can see whether auth is on."""
    from unittest.mock import AsyncMock, patch

    with patch(
        "src.server._probe_backend",
        new_callable=AsyncMock,
        return_value=(True, 200, None),
    ):
        resp = await client.get("/health")

    assert resp.json()["auth"] == "token"


@pytest.mark.asyncio
async def test_a_pre_minted_api_token_is_used_without_a_login(monkeypatch) -> None:
    """The deployment path: a service JWT, not the owner's password."""
    from src import server

    monkeypatch.setattr(server, "_API_TOKEN", None)
    monkeypatch.setenv("API_TOKEN", "service-jwt")
    monkeypatch.delenv("API_AUTH_EMAIL", raising=False)
    monkeypatch.delenv("API_AUTH_PASSWORD", raising=False)

    assert await server._api_auth_headers() == {"Authorization": "Bearer service-jwt"}


@pytest.mark.asyncio
async def test_write_tools_are_refused_unless_explicitly_enabled(monkeypatch) -> None:
    """The single shared MCP token is read-only by default."""
    from src import server

    monkeypatch.setattr(server, "MCP_ALLOW_WRITES", False)
    monkeypatch.setattr(server, "MCP_WRITE_TOOLS", set())

    response = await server.handle_tools_call(
        1, {"name": "gl.record_expense", "arguments": {}}
    )

    assert response["error"]["code"] == -32003
    assert "read-only" in response["error"]["message"]


@pytest.mark.asyncio
async def test_a_read_tool_still_works_in_read_only_mode(monkeypatch) -> None:
    from src import server

    monkeypatch.setattr(server, "MCP_ALLOW_WRITES", False)
    monkeypatch.setattr(server, "MCP_WRITE_TOOLS", set())

    async def fake_proxy(tool_name, endpoint_info, arguments):
        return {"success": True, "result": []}

    monkeypatch.setattr(server, "proxy_to_api", fake_proxy)
    response = await server.handle_tools_call(
        1, {"name": "coa.list", "arguments": {}}
    )

    assert "result" in response
    assert response["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_upstream_error_bodies_are_not_returned(monkeypatch) -> None:
    from src import server

    class _FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            import httpx

            return httpx.Response(
                500, text="secret upstream detail token=abc123"
            )

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(server, "_api_auth_headers", AsyncMock(return_value={}))

    with pytest.raises(RuntimeError) as excinfo:
        await server._execute_tool("coa.list", {})

    assert "secret upstream detail" not in str(excinfo.value)
    assert "abc123" not in str(excinfo.value)


def test_per_client_scopes_separate_read_from_write() -> None:
    from src import server

    assert server.tool_is_enabled("coa.list", "read") is True
    assert server.tool_is_enabled("gl.record_expense", "read") is False
    assert server.tool_is_enabled("gl.record_expense", "write") is True
    assert server.tool_is_enabled("gl.record_expense", "owner") is True


def test_malformed_client_tokens_fail_startup() -> None:
    from src import server

    with pytest.raises(RuntimeError, match="name:token"):
        server._parse_client_tokens("reporting:only-two-parts")
    with pytest.raises(RuntimeError, match="duplicate"):
        server._parse_client_tokens("a:tok:read,b:tok:write")
