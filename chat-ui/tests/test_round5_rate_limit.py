"""Round 5 — rate limit on the LLM-backed chat endpoint.

Finding e4ca63e6: ``POST /api/orchestrator/message`` forwarded straight to
the API's LLM classify with no per-caller budget, so one authenticated
session could drive an unbounded, billable call stream.  These tests pin the
bounded per-session limiter, its 429 contract, and its isolation between
sessions.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402

MESSAGE_BODY = {"message": "Supplier invoice INV-1 for £120"}

#: Structurally valid, far-future JWT-shaped cookies — the middleware's cheap
#: pre-filter only requires the shape (the API re-validates the real token).
TOKEN_A = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJleHAiOjQxMDI0NDQ4MDB9"
    ".signature-a"
)
TOKEN_B = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDIiLCJleHAiOjQxMDI0NDQ4MDB9"
    ".signature-b"
)


@pytest.fixture(autouse=True)
def clean_windows():
    """Every test starts and ends with an empty bucket map."""
    server._chat_rate_windows.clear()
    yield
    server._chat_rate_windows.clear()


@pytest.fixture
def upstream(monkeypatch):
    """Replace the LLM upstream seam and record every forwarded request."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_llm_upstream_client", client)
    return captured


def _client(token: str = TOKEN_A) -> TestClient:
    return TestClient(server.app, cookies={"aa_session": token})


def _enable_limit(monkeypatch, requests: int = 2, window: float = 60.0) -> None:
    monkeypatch.setenv("CHAT_RATE_LIMIT_REQUESTS", str(requests))
    monkeypatch.setenv("CHAT_RATE_LIMIT_WINDOW_SECONDS", str(window))


def test_a_burst_is_refused_with_a_clear_429(monkeypatch, upstream) -> None:
    _enable_limit(monkeypatch, requests=2)

    client = _client()
    assert client.post("/api/orchestrator/message", json=MESSAGE_BODY).status_code == 200
    assert client.post("/api/orchestrator/message", json=MESSAGE_BODY).status_code == 200

    refused = client.post("/api/orchestrator/message", json=MESSAGE_BODY)

    assert refused.status_code == 429
    body = refused.json()
    assert body["type"] == "rate_limited"
    assert "Too many chat messages" in body["message"]
    assert int(refused.headers["Retry-After"]) >= 1
    # The refused call never reached the billable upstream path.
    assert len(upstream) == 2


def test_each_session_has_its_own_budget(monkeypatch, upstream) -> None:
    _enable_limit(monkeypatch, requests=1)

    first = _client(TOKEN_A)
    assert first.post("/api/orchestrator/message", json=MESSAGE_BODY).status_code == 200
    assert first.post("/api/orchestrator/message", json=MESSAGE_BODY).status_code == 429

    # A second, distinct session is not collateral damage from the first.
    second = _client(TOKEN_B)
    assert second.post("/api/orchestrator/message", json=MESSAGE_BODY).status_code == 200
    assert len(upstream) == 2


def test_the_window_is_bounded_even_under_a_flood(monkeypatch, upstream) -> None:
    _enable_limit(monkeypatch, requests=10)
    monkeypatch.setattr(server, "CHAT_RATE_LIMIT_MAX_BUCKETS", 3)

    for index in range(12):
        token = TOKEN_A[:-1] + f"{index:02d}"
        _client(token).post("/api/orchestrator/message", json=MESSAGE_BODY)

    assert len(server._chat_rate_windows) <= 3


def test_zero_disables_the_limit(monkeypatch, upstream) -> None:
    _enable_limit(monkeypatch, requests=0)

    client = _client()
    for _ in range(5):
        assert client.post("/api/orchestrator/message", json=MESSAGE_BODY).status_code == 200
    assert len(upstream) == 5


def test_the_body_is_still_forwarded_untouched(monkeypatch, upstream) -> None:
    _enable_limit(monkeypatch, requests=2)

    resp = _client().post("/api/orchestrator/message", json=MESSAGE_BODY)

    assert resp.status_code == 200
    assert json.loads(upstream[0].content) == MESSAGE_BODY
    assert upstream[0].url.path == "/api/v1/orchestrator/message"


# ---------------------------------------------------------------------------
# Finding e64cbd48's chat-ui half — the API's login throttle needs the
# visitor's address, not chat-ui's container address, for every login.
# ---------------------------------------------------------------------------


def test_login_forwards_the_visitor_address_to_the_api(monkeypatch) -> None:
    captured: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda request: captured.append(request)
            or httpx.Response(200, json={"ok": True})
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", _factory)
    monkeypatch.setattr(
        server, "_sandbox_client_ip", lambda request: "198.51.100.7"
    )

    # No access_token in the mock response, so the browser sees 401 — the
    # assertion is about what reached the API.
    TestClient(server.app).post(
        "/api/login", json={"email": "owner@example.com", "password": "x"}
    )

    logins = [r for r in captured if r.url.path == "/api/v1/auth/login"]
    assert len(logins) == 1
    assert logins[0].headers["x-forwarded-for"] == "198.51.100.7"


def test_login_does_not_forward_a_non_address_placeholder(monkeypatch) -> None:
    """An ASGI test peer that is not an address is not forwarded."""
    captured: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda request: captured.append(request)
            or httpx.Response(200, json={"ok": True})
        )
        return real_client(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", _factory)
    monkeypatch.setattr(
        server, "_sandbox_client_ip", lambda request: "testclient"
    )

    TestClient(server.app).post(
        "/api/login", json={"email": "owner@example.com", "password": "x"}
    )

    logins = [r for r in captured if r.url.path == "/api/v1/auth/login"]
    assert len(logins) == 1
    assert "x-forwarded-for" not in logins[0].headers
