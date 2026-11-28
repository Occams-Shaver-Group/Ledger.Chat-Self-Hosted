"""Finding 32 — the memory-search tool must never send a hardcoded key.

``_memory_search`` used to attach ``Bearer katra-admin-key-2026`` to every
request: a credential-shaped literal in source, sent to whatever host
``KATRA_MCP_URL`` happened to point at. It now takes the key from
``KATRA_ADMIN_KEY`` / ``KATRA_API_KEY`` and reports a configuration error
when neither is set.
"""

from __future__ import annotations

import pytest

from src.services.tool_executor import _memory_search


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeClient:
    """Records the headers it was called with."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.headers: dict | None = None
        self.url: str | None = None

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def get(self, url: str, headers: dict | None = None, **_kwargs):
        self.url = url
        self.headers = headers
        return _FakeResponse(self.payload)


@pytest.fixture
def fake_http(monkeypatch):
    """Replace httpx.AsyncClient with a recorder; returns the factory box."""
    import httpx

    box: dict[str, _FakeClient] = {}

    def factory(payload: dict) -> None:
        box["client"] = _FakeClient(payload)

    def _async_client(*_args, **_kwargs):
        return box["client"]

    monkeypatch.setattr(httpx, "AsyncClient", _async_client)
    return box, factory


@pytest.mark.asyncio
async def test_memory_search_without_a_key_reports_not_configured(
    monkeypatch,
) -> None:
    monkeypatch.delenv("KATRA_ADMIN_KEY", raising=False)
    monkeypatch.delenv("KATRA_API_KEY", raising=False)

    result = await _memory_search(None, {"query": "anything"})

    assert result["found"] == 0
    assert result["events"] == []
    assert "not configured" in result["error"]
    assert "KATRA_ADMIN_KEY" in result["error"]


@pytest.mark.asyncio
async def test_memory_search_uses_the_configured_key(monkeypatch, fake_http) -> None:
    box, factory = fake_http
    factory({"results": [{"timestamp": "t", "content": "c", "session_id": "s"}]})
    monkeypatch.delenv("KATRA_ADMIN_KEY", raising=False)
    monkeypatch.setenv("KATRA_API_KEY", "from-env-key")

    result = await _memory_search(None, {"query": "anything", "limit": 3})

    assert box["client"].headers == {"Authorization": "Bearer from-env-key"}
    assert "?limit=3" in (box["client"].url or "")
    assert result["found"] == 1
    assert result["events"][0]["content"] == "c"


@pytest.mark.asyncio
async def test_admin_key_wins_over_api_key(monkeypatch, fake_http) -> None:
    box, factory = fake_http
    factory({"results": []})
    monkeypatch.setenv("KATRA_ADMIN_KEY", "admin-key")
    monkeypatch.setenv("KATRA_API_KEY", "service-key")

    await _memory_search(None, {"query": "anything"})

    assert box["client"].headers == {"Authorization": "Bearer admin-key"}
