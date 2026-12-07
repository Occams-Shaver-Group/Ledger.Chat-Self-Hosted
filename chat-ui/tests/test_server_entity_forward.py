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
import socket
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
    return TestClient(server.app, cookies={"aa_session": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"})


@pytest.fixture
def upstream(monkeypatch) -> list[httpx.Request]:
    """Record every forwarded request and answer 200 JSON."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    async def _admin_headers() -> dict[str, str]:
        return {"Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"}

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


# ---------------------------------------------------------------------------
# SSRF — the runtime LLM endpoint must be a public http(s) URL
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_settings(monkeypatch):
    """Bypass the admin lookup and snapshot/restore the process-global config."""
    async def _admin() -> None:
        return None

    monkeypatch.setattr(server, "_require_admin", _admin)
    original = dict(server.LLM_CONFIG)
    yield
    server.LLM_CONFIG.clear()
    server.LLM_CONFIG.update(original)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434/v1",
        "http://localhost:11434/v1",
        "http://[::1]:8000/v1",
        "http://10.0.0.5/v1",
        "http://192.168.1.4/v1",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/v1",
        "http://host.docker.internal:11434/v1",
        "http://printer.local/v1",
        "http://metadata.internal/v1",
        "http://2130706433/v1",
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "https://user:secret@example.com/v1",
        "http://example.com/v1\r\nX-Injected: yes",
    ],
)
def test_the_runtime_llm_url_cannot_target_the_host_or_its_network(
    client: TestClient, admin_settings, url: str
) -> None:
    before = server.LLM_CONFIG["api_url"]

    resp = client.post("/api/llm-config", json={"api_url": url})

    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_api_url"
    assert server.LLM_CONFIG["api_url"] == before


def test_a_public_llm_url_is_accepted_and_pushed_upstream(
    client: TestClient, admin_settings, monkeypatch
) -> None:
    pushed: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pushed.append(request)
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    # The push uses its own short-lived client, not the seam.
    real_client = httpx.AsyncClient

    class _PushClient:
        def __init__(self, *args, **kwargs):
            self._inner = real_client(
                transport=httpx.MockTransport(handler), timeout=5.0
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *exc_info):
            await self._inner.aclose()
            return False

    monkeypatch.setattr(server.httpx, "AsyncClient", _PushClient)

    resp = client.post(
        "/api/llm-config", json={"api_url": "https://api.deepseek.com/v1"}
    )

    assert resp.status_code == 200
    assert server.LLM_CONFIG["api_url"] == "https://api.deepseek.com/v1"
    assert len(pushed) == 1
    assert pushed[0].url.path == "/api/v1/chat/llm-config"


# ---------------------------------------------------------------------------
# Upstream transport failures must not publish the internal base URL
# ---------------------------------------------------------------------------


def test_a_transport_failure_returns_a_url_free_reason(
    client: TestClient, monkeypatch, caplog
) -> None:
    secret_topology = "http://accounting-api:8000/api/v1/entities/"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"cannot reach {secret_topology} for {request.url}", request=request
        )

    async def _admin_headers() -> dict[str, str]:
        return {"Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"}

    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(server, "_admin_auth_headers", _admin_headers)

    with caplog.at_level("WARNING"):
        resp = client.get("/api/entities")

    assert resp.status_code == 502
    body = resp.json()
    assert body["type"] == "upstream_unreachable"
    assert "accounting-api" not in body["message"]
    assert "http://" not in body["message"]
    assert "8000" not in body["message"]
    # The reason survives; only the topology is removed.
    assert "cannot reach" in body["message"]
    # The operator still gets the full detail in the log.
    assert "accounting-api:8000" in caplog.text


def test_a_non_default_api_base_is_not_published_in_a_502(
    client: TestClient, monkeypatch
) -> None:
    """A deployment-specific host:port is topology too, and is not scrubbed
    by a pattern that only knows the shipped defaults."""
    monkeypatch.setattr(server, "API_BASE_URL", "http://192.168.1.5:8123")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "cannot reach 192.168.1.5:8123", request=request
        )

    async def _admin_headers() -> dict[str, str]:
        return {"Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"}

    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(server, "_admin_auth_headers", _admin_headers)

    resp = client.get("/api/entities")

    assert resp.status_code == 502
    message = resp.json()["message"]
    assert "192.168.1.5" not in message
    assert "8123" not in message
    assert message == "The accounting service is unreachable."


def test_a_bare_hostport_is_scrubbed_from_the_transport_reason() -> None:
    """The scrubber is not limited to the names the deployment ships with."""
    detail = server._safe_transport_detail(
        Exception("connect to 192.168.1.5:8123 failed")
    )

    assert "192.168.1.5" not in detail
    assert "8123" not in detail
    assert "connect to" in detail
    # A reason with no topology is unchanged.
    assert server._safe_transport_detail(Exception("connection refused")) == (
        "connection refused"
    )


# ---------------------------------------------------------------------------
# SSRF — a public-looking name that resolves private is refused
# ---------------------------------------------------------------------------


def _fake_getaddrinfo(addresses: list[str]):
    def resolve(host, port, *args, **kwargs):
        results = []
        for address in addresses:
            if ":" in address:
                results.append(
                    (
                        socket.AF_INET6,
                        socket.SOCK_STREAM,
                        6,
                        "",
                        (address, port, 0, 0),
                    )
                )
            else:
                results.append(
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                )
        return results

    return resolve


@pytest.mark.parametrize(
    ("name", "addresses"),
    [
        ("127.0.0.1.nip.io", ["127.0.0.1"]),
        ("169.254.169.254.nip.io", ["169.254.169.254"]),
        ("localtest.me", ["127.0.0.1", "::1"]),
        ("10.0.0.9.sslip.io", ["10.0.0.9"]),
    ],
)
def test_the_runtime_llm_name_is_resolved_not_trusted(
    admin_settings, monkeypatch, name: str, addresses: list[str]
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo(addresses))

    url, error = server._validate_llm_api_url(f"http://{name}:11434/v1")

    assert url is None
    assert error is not None
    assert error["type"] == "invalid_api_url"


@pytest.mark.parametrize(
    "url",
    [
        "http://[64:ff9b::127.0.0.1]/v1",
        "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
        "http://[::127.0.0.1]/v1",
    ],
)
def test_a_nat64_or_ipv4_embedded_llm_literal_is_refused(
    admin_settings, url: str
) -> None:
    validated, error = server._validate_llm_api_url(url)

    assert validated is None
    assert error is not None
    assert error["type"] == "invalid_api_url"


def test_a_bug_report_body_over_the_cap_is_refused_before_parse() -> None:
    client = TestClient(server.app)
    client.cookies.set("aa_session", "not-checked-here")
    resp = client.post(
        "/api/bug-reports",
        content=b"x" * (5 * 1024 * 1024),
        headers={"content-type": "application/json"},
    )
    assert resp.status_code == 413
    assert resp.json()["type"] == "request_too_large"


def test_underscore_and_tuple_hostports_are_scrubbed() -> None:
    for text in (
        "cannot reach accounting_api:8000",
        "connect to db_internal:5432 failed",
        "connect to a:1 failed",
        "Connect call failed ('172.18.0.5', 8000)",
    ):
        detail = server._safe_transport_detail(Exception(text))
        assert "accounting_api" not in detail
        assert "db_internal" not in detail
        assert "172.18.0.5" not in detail
        assert "8000" not in detail
