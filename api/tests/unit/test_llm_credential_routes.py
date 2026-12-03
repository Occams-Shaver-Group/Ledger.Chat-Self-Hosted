"""Route-level proof that the chat handler uses the stored credential (F3).

The ASGI client and SQLite store come from the F2 harness
(``credential_api_support``).  ``process_message`` is replaced by a fake that
captures ``llm_config.get_api_key()`` at call time, so the assertion is about
what the LLM layer would actually send -- not about a helper's return value.

Covered: user wins, entity fallback, config fallback, a tampered row is a 503
(not a 502) and never falls back, and the override is reset after the request
(success and failure).
"""

# The ``api`` fixture is imported into this module so pytest discovers it.
# ruff: noqa: F811

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from src.models.credential import IntegrationCredential
from src.services import llm_config
from tests.unit.credential_api_support import (
    ENTITY_A,
    USER_A,
    api,  # noqa: F401 -- imported so pytest discovers the fixture
    assert_no_secret,
    entity_headers,
    make_user,
)

CHAT_URL = "/api/v1/chat/message"
USER_CREDENTIALS_URL = "/api/v1/admin/credentials/user"
ENTITY_CREDENTIALS_URL = "/api/v1/admin/credentials/entity"

CONFIG_KEY = "sk-test-config-key-0000000000001"
USER_KEY = "sk-test-user-key-00000000000001"
ENTITY_KEY = "sk-test-entity-key-0000000001"


@pytest.fixture(autouse=True)
def _llm_config_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Katra vault, and the live LLM config is restored after each test."""
    monkeypatch.delenv("LLM_VAULT_URL", raising=False)
    monkeypatch.delenv("LLM_CREDENTIAL_PROVIDER", raising=False)
    before = dict(llm_config._config)
    yield
    llm_config._config.clear()
    llm_config._config.update(before)


def _capture_process_message(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Replace the pipeline call with a recorder of (key, source) at call time."""
    captured: list[tuple[str, str]] = []

    async def fake_process_message(session_id, message, user_id=None, **kwargs):
        captured.append(
            (llm_config.get_api_key(), llm_config.request_key_source())
        )
        return {
            "session_id": session_id,
            "message": {"text": "recorded", "persona": "professional"},
            "tool_call": None,
        }

    from src.routes import chat as chat_routes

    monkeypatch.setattr(
        chat_routes._chat_service, "process_message", fake_process_message
    )
    return captured


async def _tamper_user_row(api, credential_id) -> None:
    async with api.factory() as session:
        row = await session.scalar(
            select(IntegrationCredential).where(
                IntegrationCredential.id == uuid.UUID(str(credential_id))
            )
        )
        assert row is not None
        row.ciphertext = bytes([row.ciphertext[0] ^ 0xFF]) + row.ciphertext[1:]
        await session.commit()


async def _create_user_key(api) -> str:
    response = await api.client.post(
        USER_CREDENTIALS_URL,
        json={"provider_id": "llm.deepseek", "fields": {"api_key": USER_KEY}},
    )
    assert response.status_code == 201
    assert_no_secret(response, USER_KEY)
    return response.json()["id"]


async def _create_entity_key(api) -> str:
    response = await api.client.post(
        ENTITY_CREDENTIALS_URL,
        headers=entity_headers(ENTITY_A),
        json={"provider_id": "llm.deepseek", "fields": {"api_key": ENTITY_KEY}},
    )
    assert response.status_code == 201
    assert_no_secret(response, ENTITY_KEY)
    return response.json()["id"]


# ---------------------------------------------------------------------------
# The chat route
# ---------------------------------------------------------------------------


async def test_chat_uses_the_users_stored_key_and_resets_after(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_config._config["api_key"] = CONFIG_KEY
    api.set_user(make_user(USER_A, "owner"))
    await _create_user_key(api)
    captured = _capture_process_message(monkeypatch)

    response = await api.client.post(
        CHAT_URL,
        headers=entity_headers(ENTITY_A),
        json={"session_id": "s-user", "message": "hello"},
    )

    assert response.status_code == 200, response.text
    assert captured == [(USER_KEY, "user")]
    assert llm_config.get_api_key() == CONFIG_KEY
    assert llm_config.request_key_source() == "config"
    assert_no_secret(response, USER_KEY, CONFIG_KEY)


async def test_chat_falls_back_to_the_entity_key(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_config._config["api_key"] = CONFIG_KEY
    api.set_user(make_user(USER_A, "owner"))
    await _create_entity_key(api)
    captured = _capture_process_message(monkeypatch)

    response = await api.client.post(
        CHAT_URL,
        headers=entity_headers(ENTITY_A),
        json={"session_id": "s-entity", "message": "hello"},
    )

    assert response.status_code == 200, response.text
    assert captured == [(ENTITY_KEY, "entity")]
    assert llm_config.get_api_key() == CONFIG_KEY
    assert_no_secret(response, ENTITY_KEY, CONFIG_KEY)


async def test_chat_falls_back_to_the_config_when_nothing_is_stored(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_config._config["api_key"] = CONFIG_KEY
    api.set_user(make_user(USER_A, "owner"))
    captured = _capture_process_message(monkeypatch)

    response = await api.client.post(
        CHAT_URL,
        headers=entity_headers(ENTITY_A),
        json={"session_id": "s-config", "message": "hello"},
    )

    assert response.status_code == 200, response.text
    assert captured == [(CONFIG_KEY, "config")]
    assert_no_secret(response, CONFIG_KEY)


async def test_a_tampered_user_key_is_a_503_and_never_falls_back(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_config._config["api_key"] = CONFIG_KEY
    api.set_user(make_user(USER_A, "owner"))
    credential_id = await _create_user_key(api)
    await _create_entity_key(api)
    await _tamper_user_row(api, credential_id)
    captured = _capture_process_message(monkeypatch)

    response = await api.client.post(
        CHAT_URL,
        headers=entity_headers(ENTITY_A),
        json={"session_id": "s-broken", "message": "hello"},
    )

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["type"] == "vault_unavailable"
    assert captured == []
    assert "LLM processing failed" not in response.text
    assert llm_config.get_api_key() == CONFIG_KEY
    assert_no_secret(response, USER_KEY, ENTITY_KEY, CONFIG_KEY)


async def test_the_override_is_reset_after_a_pipeline_failure(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm_config._config["api_key"] = CONFIG_KEY
    api.set_user(make_user(USER_A, "owner"))
    await _create_user_key(api)

    from src.routes import chat as chat_routes

    async def failing_process_message(session_id, message, user_id=None, **kwargs):
        assert llm_config.get_api_key() == USER_KEY
        raise RuntimeError("upstream model failed")

    monkeypatch.setattr(
        chat_routes._chat_service, "process_message", failing_process_message
    )

    response = await api.client.post(
        CHAT_URL,
        headers=entity_headers(ENTITY_A),
        json={"session_id": "s-fail", "message": "hello"},
    )

    assert response.status_code == 502, response.text
    assert llm_config.get_api_key() == CONFIG_KEY
    assert llm_config.request_key_source() == "config"
    assert_no_secret(response, USER_KEY, CONFIG_KEY)


# ---------------------------------------------------------------------------
# The orchestrator REST path
# ---------------------------------------------------------------------------


async def test_orchestrator_message_advice_uses_the_stored_key(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The /orchestrator/message handler wraps its LLM-bearing call too.

    The advice branch stands in for the whole pipeline: it is the first place
    ``_message_response`` reaches an LLM, and the captured key proves the
    override was installed around it.
    """
    from types import SimpleNamespace

    from src.routes import orchestrator as orchestrator_routes
    from src.services.chat_gate_service import REQUEST_ADVICE

    llm_config._config["api_key"] = CONFIG_KEY
    api.set_user(make_user(USER_A, "owner"))
    await _create_user_key(api)
    captured: list[str] = []

    async def fake_screen(message):
        return SimpleNamespace(request_type=REQUEST_ADVICE)

    async def fake_answer(db, entity_id, question, history=None):
        captured.append(llm_config.get_api_key())
        return "Use account 5000."

    monkeypatch.setattr(orchestrator_routes, "screen_message", fake_screen)
    monkeypatch.setattr(orchestrator_routes, "answer_question", fake_answer)

    response = await api.client.post(
        "/api/v1/orchestrator/message",
        json={"message": "which account is office expenses?"},
    )

    assert response.status_code == 200, response.text
    assert captured == [USER_KEY]
    assert llm_config.get_api_key() == CONFIG_KEY
    assert_no_secret(response, USER_KEY, CONFIG_KEY)
