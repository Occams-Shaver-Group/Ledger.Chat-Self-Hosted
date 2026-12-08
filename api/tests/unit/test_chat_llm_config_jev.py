"""The deployment config route exposes JEV separately and never its full key.

``GET /api/v1/chat/llm-config`` keeps its existing top-level main-LLM view and
adds a ``jev`` object; ``POST`` accepts partial JEV updates, validates the
URL/model, and masks the key in the answer. The full key never travels back to
a browser, whether it came from Settings, the environment or the broker.
"""

from __future__ import annotations

import json
import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.middleware.auth import get_current_user
from src.services import llm_config

DEFAULT_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_MODEL = "~typesafe/jev-latest"
DEFAULTS = {"api_url": DEFAULT_URL, "model": DEFAULT_MODEL, "api_key": ""}
FULL_KEY = "jev-secret-1234567890"


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_config, "_config", dict(llm_config.get_config()))
    monkeypatch.setattr(llm_config, "_jev_config", dict(DEFAULTS))
    monkeypatch.setattr(llm_config, "_jev_key_origin", "")
    monkeypatch.setattr(
        llm_config, "CONFIG_PATH", str(tmp_path / "llm_config.json")
    )
    for variable in (
        "JEV_API_KEY",
        "JEV_API_URL",
        "JEV_MODEL",
        "JEV_VAULT_URL",
        "JEV_VAULT_SECRET_ID",
        "LLM_VAULT_URL",
    ):
        monkeypatch.delenv(variable, raising=False)


def _as(role: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        is_active=True,
    )


def _get(client: TestClient, role: str = "admin"):
    app.dependency_overrides[get_current_user] = lambda: _as(role)
    try:
        return client.get("/api/v1/chat/llm-config")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _post(client: TestClient, body: dict, role: str = "admin"):
    app.dependency_overrides[get_current_user] = lambda: _as(role)
    try:
        return client.post("/api/v1/chat/llm-config", json=body)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# GET — the jev object, masked
# ---------------------------------------------------------------------------


def test_get_adds_the_jev_object_and_keeps_the_main_view(client: TestClient) -> None:
    llm_config.update_jev_config(
        {
            "jev_api_url": "https://typesafe.example/decisions",
            "jev_model": "~typesafe/jev-alt",
            "jev_api_key": FULL_KEY,
        }
    )

    resp = _get(client)

    assert resp.status_code == 200
    body = resp.json()
    # The main-LLM shape is untouched.
    assert {"api_url", "model", "api_key", "has_key", "key_source"} <= set(body)
    assert body["jev"] == {
        "api_url": "https://typesafe.example/decisions",
        "model": "~typesafe/jev-alt",
        "has_key": True,
        "api_key": "jev-secr***",
        "key_source": "settings",
    }
    assert FULL_KEY not in resp.text


def test_a_key_shorter_than_the_prefix_is_never_revealed(
    client: TestClient,
) -> None:
    llm_config.update_jev_config({"jev_api_key": "short"})

    resp = _get(client)

    assert resp.json()["jev"]["api_key"] == "***"
    assert "short" not in resp.text


def test_get_with_no_key_reports_no_key_and_no_masked_value(
    client: TestClient,
) -> None:
    body = _get(client).json()

    assert body["jev"]["has_key"] is False
    assert body["jev"]["api_key"] == ""
    assert body["jev"]["key_source"] == "none"


def test_get_environment_key_is_masked_and_named(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setenv("JEV_API_KEY", FULL_KEY)

    body = _get(client).json()

    assert body["jev"]["key_source"] == "environment"
    assert body["jev"]["has_key"] is True
    assert body["jev"]["api_key"] == "jev-secr***"
    assert FULL_KEY not in json.dumps(body)


def test_get_broker_mode_never_returns_a_key(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setenv("JEV_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv("JEV_VAULT_SECRET_ID", "team:test/JEV_API_KEY")

    body = _get(client).json()

    assert body["jev"]["key_source"] == "katra-vault"
    assert body["jev"]["has_key"] is True
    assert body["jev"]["api_key"] == ""


def test_a_non_admin_cannot_read_the_jev_view(client: TestClient) -> None:
    assert _get(client, "bookkeeper").status_code == 403


# ---------------------------------------------------------------------------
# POST — partial update, clear, validation
# ---------------------------------------------------------------------------


def test_post_partial_jev_update_keeps_other_fields(client: TestClient) -> None:
    llm_config.update_jev_config(
        {
            "jev_api_url": "https://typesafe.example/decisions",
            "jev_model": "~typesafe/jev-alt",
            "jev_api_key": FULL_KEY,
        }
    )

    resp = _post(client, {"jev_model": "~typesafe/jev-mini"})

    assert resp.status_code == 200
    jev = resp.json()["config"]["jev"]
    assert jev["api_url"] == "https://typesafe.example/decisions"
    assert jev["model"] == "~typesafe/jev-mini"
    assert jev["has_key"] is True
    assert FULL_KEY not in resp.text


def test_post_sets_the_key_and_masks_it_in_the_answer(client: TestClient) -> None:
    resp = _post(
        client,
        {
            "jev_api_url": "https://typesafe.example/decisions",
            "jev_model": "~typesafe/jev-alt",
            "jev_api_key": FULL_KEY,
        },
    )

    assert resp.status_code == 200
    jev = resp.json()["config"]["jev"]
    assert jev["key_source"] == "settings"
    assert jev["api_key"] == "jev-secr***"
    assert FULL_KEY not in resp.text
    assert llm_config.get_jev_api_key() == FULL_KEY


def test_post_clear_removes_the_key(client: TestClient) -> None:
    llm_config.update_jev_config({"jev_api_key": FULL_KEY})

    resp = _post(client, {"clear_jev_api_key": True})

    assert resp.status_code == 200
    jev = resp.json()["config"]["jev"]
    assert jev["has_key"] is False
    assert jev["api_key"] == ""
    assert jev["key_source"] == "none"
    assert llm_config.get_jev_api_key() == ""
    assert FULL_KEY not in resp.text


def test_post_refuses_a_private_url_without_changing_anything(
    client: TestClient, tmp_path
) -> None:
    before = llm_config.get_jev_api_url()

    resp = _post(client, {"jev_api_url": "http://127.0.0.1:9000/decisions"})

    assert resp.status_code == 422
    assert llm_config.get_jev_api_url() == before
    assert not (tmp_path / "llm_config.json").exists()


def test_post_refuses_a_bad_model_without_changing_anything(
    client: TestClient, tmp_path
) -> None:
    before = llm_config.get_jev_model()

    resp = _post(client, {"jev_model": "bad model"})

    assert resp.status_code == 422
    assert llm_config.get_jev_model() == before
    assert not (tmp_path / "llm_config.json").exists()


def test_post_is_admin_only(client: TestClient) -> None:
    before = llm_config.get_jev_api_url()

    resp = _post(
        client, {"jev_api_url": "https://attacker.example/decisions"}, "bookkeeper"
    )

    assert resp.status_code == 403
    assert llm_config.get_jev_api_url() == before


def test_a_jev_url_change_is_logged_with_the_actor_and_never_the_key(
    client: TestClient, caplog
) -> None:
    admin = _as("admin")
    app.dependency_overrides[get_current_user] = lambda: admin
    try:
        with caplog.at_level(logging.WARNING, logger="accounting-api.chat"):
            resp = client.post(
                "/api/v1/chat/llm-config",
                json={
                    "jev_api_url": "https://typesafe.example/decisions",
                    "jev_api_key": FULL_KEY,
                },
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 200
    assert "JEV api_url changed" in caplog.text
    assert str(admin.id) in caplog.text
    assert "https://typesafe.example/decisions" in caplog.text
    assert FULL_KEY not in caplog.text


def test_main_llm_post_still_works_and_keeps_the_jev_object(
    client: TestClient,
) -> None:
    resp = _post(client, {"model": "deepseek-flash"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["config"]["model"] == "deepseek-flash"
    assert "jev" in body["config"]
