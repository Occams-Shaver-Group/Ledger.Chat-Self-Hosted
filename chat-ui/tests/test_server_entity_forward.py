"""H8 — the chat-ui proxy in front of the contacts write paths and the upload.

Two boundary gaps pinned here:

* ``POST /api/contacts`` and ``POST /api/contacts/{id}/merge`` sent the
  selected company in the JSON body only.  The accounting API reads its
  scope from ``?entity_id=`` (or ``X-Entity-Id``) and ignores the body's
  copy, so a card could be written in the wrong book.
* ``POST /api/orchestrator/document`` read the whole upload with
  ``await request.body()``.  A caller could make the proxy buffer an
  arbitrary body before the API's own 10MB guard ever saw it.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

ENTITY_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000a1"
TARGET_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000a2"
SOURCE_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000a3"


@pytest.fixture
def client() -> TestClient:
    return TestClient(server.app, cookies={"aa_session": "test-token"})


@pytest.fixture
def upstream(monkeypatch) -> list[httpx.Request]:
    """Record every forwarded request and answer 200 JSON."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    async def _admin_headers() -> dict[str, str]:
        return {"Authorization": "Bearer test-token"}

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(server, "_upstream_client", httpx.AsyncClient(transport=transport))
    monkeypatch.setattr(
        server, "_llm_upstream_client", httpx.AsyncClient(transport=transport)
    )
    monkeypatch.setattr(server, "_admin_auth_headers", _admin_headers)
    return captured


# ---------------------------------------------------------------------------
# Contacts — the selected company must be a query parameter
# ---------------------------------------------------------------------------


def test_create_contact_forwards_the_body_entity_as_a_query(
    client: TestClient, upstream: list[httpx.Request]
) -> None:
    body = {"name": "Globex", "type": "customer", "entity_id": ENTITY_ID}

    resp = client.post("/api/contacts", json=body)

    assert resp.status_code == 200
    assert len(upstream) == 1
    request = upstream[0]
    assert request.url.path == "/api/v1/contacts/"
    assert request.url.params.get("entity_id") == ENTITY_ID
    # the payload itself is untouched
    assert json.loads(request.content) == body


def test_create_contact_query_scope_wins_over_the_body(
    client: TestClient, upstream: list[httpx.Request]
) -> None:
    """An explicit ?entity_id= is the selected company; the body cannot override."""
    query_entity = str(uuid.uuid4())
    body = {"name": "Globex", "type": "customer", "entity_id": ENTITY_ID}

    client.post(f"/api/contacts?entity_id={query_entity}", json=body)

    assert upstream[0].url.params.get("entity_id") == query_entity


def test_create_contact_without_an_entity_does_not_invent_one(
    client: TestClient, upstream: list[httpx.Request]
) -> None:
    client.post("/api/contacts", json={"name": "Acme", "type": "customer"})

    assert "entity_id" not in upstream[0].url.params


def test_contact_merge_forwards_the_body_entity_as_a_query(
    client: TestClient, upstream: list[httpx.Request]
) -> None:
    body = {"source_id": SOURCE_ID, "entity_id": ENTITY_ID}

    resp = client.post(f"/api/contacts/{TARGET_ID}/merge", json=body)

    assert resp.status_code == 200
    request = upstream[0]
    assert request.url.path == f"/api/v1/contacts/{TARGET_ID}/merge"
    assert request.url.params.get("entity_id") == ENTITY_ID
    assert json.loads(request.content) == body


def test_contact_merge_keeps_the_explicit_query_scope(
    client: TestClient, upstream: list[httpx.Request]
) -> None:
    query_entity = str(uuid.uuid4())

    client.post(
        f"/api/contacts/{TARGET_ID}/merge?entity_id={query_entity}",
        json={"source_id": SOURCE_ID, "entity_id": ENTITY_ID},
    )

    assert upstream[0].url.params.get("entity_id") == query_entity


# ---------------------------------------------------------------------------
# Orchestrator document — the buffered body is capped
# ---------------------------------------------------------------------------


class _FakeRequest:
    """The slice of ``Request`` the document route uses."""

    def __init__(
        self,
        chunks: list[bytes],
        headers: dict[str, str] | None = None,
    ) -> None:
        self._chunks = chunks
        self.headers = headers or {}
        self.query_params = {}
        self.consumed = 0

    async def stream(self):
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


@pytest.fixture
def tiny_cap(monkeypatch) -> None:
    """Shrink the cap so the test does not move megabytes."""
    monkeypatch.setattr(server, "MAX_DOCUMENT_UPLOAD_BYTES", 16)
    monkeypatch.setattr(server, "MULTIPART_OVERHEAD_BYTES", 0)


@pytest.mark.asyncio
async def test_document_refuses_a_declared_oversize_before_reading(
    tiny_cap, monkeypatch
) -> None:
    """A declared Content-Length over the cap is never read, never buffered."""
    called: list[str] = []

    def _client():
        called.append("upstream")
        raise AssertionError("the upstream must not be called")

    monkeypatch.setattr(server, "_get_llm_upstream_client", _client)
    request = _FakeRequest([b"x" * 1024], {"content-length": "1024"})

    response = await server.orchestrator_document(request)

    assert response.status_code == 413
    assert request.consumed == 0
    assert called == []
    assert json.loads(response.body)["type"] == "request_too_large"


@pytest.mark.asyncio
async def test_document_stops_a_chunked_body_at_the_cap(tiny_cap, monkeypatch) -> None:
    """Without Content-Length the stream is counted and stopped at the cap."""
    called: list[str] = []

    def _client():
        called.append("upstream")
        raise AssertionError("the upstream must not be called")

    monkeypatch.setattr(server, "_get_llm_upstream_client", _client)
    # 8-byte chunks: the third one crosses the 16-byte cap; the rest must
    # never be pulled into memory.
    request = _FakeRequest([b"a" * 8] * 100)

    response = await server.orchestrator_document(request)

    assert response.status_code == 413
    assert request.consumed == 3
    assert called == []
    body = json.loads(response.body)
    assert body["limit_bytes"] == 16
    assert "24 bytes" in body["detail"]


@pytest.mark.asyncio
async def test_document_forwards_a_legal_body_unchanged(tiny_cap, monkeypatch) -> None:
    """The cap is a bound, not a rewrite: under it the bytes pass through."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        server,
        "_llm_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    payload = b"a" * 8 + b"b" * 8
    request = _FakeRequest([payload[:8], payload[8:]])

    response = await server.orchestrator_document(request)

    assert response.status_code == 200
    assert len(captured) == 1
    assert captured[0].content == payload
