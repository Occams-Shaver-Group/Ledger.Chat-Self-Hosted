"""M15 — the streamable-http transport must authenticate its callers.

``FORMANCE_AUTH_TOKEN`` authenticates this server *to* Formance; it says
nothing about who may call the server.  The shipped image binds loopback by
default (``MCP_HOST=127.0.0.1``); a deployment that binds it to a reachable
interface must also set ``MCP_AUTH_TOKEN``.  The gate is a startup refusal on
a non-loopback bind without that token, plus a bearer check on every HTTP
request.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip(
    "mcp.server.mcpserver",
    reason="the formance-mcp test suite requires the MCP SDK",
)

import formance_mcp.server as server_mod


class _Recorder:
    """An ASGI app that records whether it was reached."""

    def __init__(self) -> None:
        self.called = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _call(middleware: Any, *, scope_type: str = "http", header: bytes | None = None):
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    headers = [(b"authorization", header)] if header is not None else []
    await middleware({"type": scope_type, "headers": headers}, receive, send)
    return messages


# ---------------------------------------------------------------------------
# Startup refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "LOCALHOST"])
def test_a_loopback_bind_needs_no_token(host: str, monkeypatch) -> None:
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKEN_ENV, raising=False)
    assert server_mod.host_is_loopback(host)
    server_mod.require_auth_for_http(host)  # does not raise


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.0.0.5", "mcp.internal"])
def test_a_non_loopback_bind_without_a_token_refuses_to_start(
    host: str, monkeypatch
) -> None:
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKEN_ENV, raising=False)

    with pytest.raises(SystemExit, match="MCP_AUTH_TOKEN"):
        server_mod.require_auth_for_http(host)


def test_a_non_loopback_bind_with_a_token_is_allowed(monkeypatch) -> None:
    monkeypatch.setenv(server_mod.MCP_AUTH_TOKEN_ENV, "s3cret")

    server_mod.require_auth_for_http("0.0.0.0")


def test_main_gates_http_before_building_the_app() -> None:
    """The refusal must be on the path ``main`` actually takes."""
    source = Path(server_mod.__file__).read_text()

    assert "require_auth_for_http(host)" in source
    # The old unchecked call must be gone.
    assert "mcp.run(transport=transport, host=" not in source


# ---------------------------------------------------------------------------
# Bearer middleware
# ---------------------------------------------------------------------------


async def test_a_request_without_the_bearer_token_is_refused() -> None:
    inner = _Recorder()
    middleware = server_mod.BearerAuthMiddleware(inner, token="s3cret")

    messages = await _call(middleware)

    assert inner.called is False
    assert messages[0]["status"] == 401
    assert any(key == b"www-authenticate" for key, _ in messages[0]["headers"])


async def test_a_wrong_bearer_token_is_refused() -> None:
    inner = _Recorder()
    middleware = server_mod.BearerAuthMiddleware(inner, token="s3cret")

    messages = await _call(middleware, header=b"Bearer wrong")

    assert inner.called is False
    assert messages[0]["status"] == 401


async def test_the_configured_bearer_token_reaches_the_mcp_app() -> None:
    inner = _Recorder()
    middleware = server_mod.BearerAuthMiddleware(inner, token="s3cret")

    messages = await _call(middleware, header=b"Bearer s3cret")

    assert inner.called is True
    assert messages[0]["status"] == 200


async def test_the_lifespan_scope_is_not_authenticated() -> None:
    inner = _Recorder()
    middleware = server_mod.BearerAuthMiddleware(inner, token="s3cret")

    await _call(middleware, scope_type="lifespan")

    assert inner.called is True


def test_the_token_is_read_from_its_own_variable_not_the_formance_one(
    monkeypatch,
) -> None:
    monkeypatch.delenv(server_mod.MCP_AUTH_TOKEN_ENV, raising=False)
    monkeypatch.setenv("FORMANCE_AUTH_TOKEN", "upstream-only")

    with pytest.raises(SystemExit):
        server_mod.require_auth_for_http("0.0.0.0")
