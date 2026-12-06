"""SEC-F3 — the runtime LLM config is deployment-wide, not a book setting.

The routes were declared under ``chat`` (read: viewer, write: bookkeeper)
while mutating a process global that every LLM call in the process obeys.
Any authenticated user could read eight characters of the provider key and
repoint every later prompt — and the key — at a URL they named.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.middleware.auth import get_current_user
from src.routes import chat as chat_routes
from src.services import llm_config as llm_cfg


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _as(role: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        is_active=True,
    )


@pytest.fixture
def provider(monkeypatch):
    """A fake provider config, so the test never touches the real global."""
    state = {"url": "https://provider.example/v1"}
    monkeypatch.setattr(llm_cfg, "get_api_url", lambda: state["url"])

    def _update(values):
        if "api_url" in values:
            state["url"] = values["api_url"]

    monkeypatch.setattr(llm_cfg, "update_config", _update)
    monkeypatch.setattr(
        chat_routes,
        "_masked_config",
        lambda: {"api_url": state["url"], "model": "m", "api_key": "k***"},
    )
    return state


@pytest.mark.parametrize("role", ["viewer", "bookkeeper", "accountant"])
def test_a_non_admin_cannot_read_the_deployment_config(
    client: TestClient, provider, role: str
) -> None:
    app.dependency_overrides[get_current_user] = lambda: _as(role)
    try:
        resp = client.get("/api/v1/chat/llm-config")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 403


@pytest.mark.parametrize("role", ["admin", "owner"])
def test_an_admin_may_read_the_deployment_config(
    client: TestClient, provider, role: str
) -> None:
    app.dependency_overrides[get_current_user] = lambda: _as(role)
    try:
        resp = client.get("/api/v1/chat/llm-config")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 200


def test_a_bookkeeper_cannot_repoint_the_provider(
    client: TestClient, provider
) -> None:
    before = provider["url"]
    app.dependency_overrides[get_current_user] = lambda: _as("bookkeeper")
    try:
        resp = client.post(
            "/api/v1/chat/llm-config",
            json={"api_url": "https://attacker.test"},
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 403
    assert provider["url"] == before


def test_an_admin_repoint_is_logged_with_the_actor(
    client: TestClient, provider, caplog
) -> None:
    admin = _as("admin")
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        with caplog.at_level(logging.WARNING, logger="accounting-api.chat"):
            resp = client.post(
                "/api/v1/chat/llm-config",
                json={"api_url": "https://elsewhere.test"},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 200
    assert provider["url"] == "https://elsewhere.test"
    assert "LLM api_url changed" in caplog.text
    assert str(admin.id) in caplog.text
