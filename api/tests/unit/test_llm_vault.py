"""Contract: the LLM key lives in the Katra Vault, never in this process.

Vault mode (``LLM_VAULT_URL``) must:

* send the OpenAI-compatible payload to Katra's capability endpoint with the
  secret/service/injection spec, and NOT send any Authorization header itself;
* surface a blocked capability call as a transport error naming the reason;
* surface a non-2xx upstream status as a transport error with the status;
* keep ``llm_config`` from accepting, storing or returning a plaintext key.

Direct mode (no ``LLM_VAULT_URL``) keeps the self-hosted behaviour: bearer
header from the runtime config to the configured URL.

Both modes are exercised through the module's httpx test seam so no network
or live Katra is involved.
"""

from __future__ import annotations

import json

import httpx
import pytest

from src.services import llm_config, llm_vault

SECRET_ID = "team:my-team/DEEPSEEK_API_KEY"


@pytest.fixture(autouse=True)
def _restore(monkeypatch):
    """Isolate every test: env, test seam and the runtime config."""
    before = llm_config.get_config()
    before_path = llm_config.CONFIG_PATH
    before_transport = llm_vault._transport
    monkeypatch.delenv("LLM_VAULT_URL", raising=False)
    yield
    llm_config._config.clear()
    llm_config._config.update(before)
    llm_config.CONFIG_PATH = before_path
    llm_vault._transport = before_transport


@pytest.fixture
def identity_key(tmp_path):
    path = tmp_path / "katra-shoshin.key"
    path.write_text("katra-shoshin-testkey\n")
    return path


def _vault_env(monkeypatch, key_file):
    monkeypatch.setenv("LLM_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv("LLM_VAULT_KEY_FILE", str(key_file))


def _mock(monkeypatch, handler):
    llm_vault._transport = httpx.MockTransport(handler)


PAYLOAD = {
    "model": "deepseek-flash",
    "messages": [{"role": "user", "content": "hi"}],
}
UPSTREAM_BODY = json.dumps({"choices": [{"message": {"content": " hello "}}]})


async def test_vault_mode_injects_via_capability(monkeypatch, identity_key):
    _vault_env(monkeypatch, identity_key)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth_header"] = request.headers.get("X-MCP-Auth")
        seen["content_type"] = request.headers.get("content-type")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"status": 200, "body": UPSTREAM_BODY})

    _mock(monkeypatch, handler)
    result = await llm_vault.post_chat(
        "https://api.deepseek.com/v1/chat/completions",
        PAYLOAD,
        timeout=15.0,
        api_key="sk-should-be-ignored",
    )

    assert result.status_code == 200
    assert result.json()["choices"][0]["message"]["content"] == " hello "
    assert seen["url"] == "http://127.0.0.1:9012/api/v1/vault/capability/http"
    assert seen["auth_header"] == "katra-shoshin-testkey"
    assert seen["body"]["secret_id"] == SECRET_ID
    assert seen["body"]["service"] == "deepseek"
    assert seen["body"]["method"] == "POST"
    assert seen["body"]["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert seen["body"]["inject_header"] == "Authorization"
    assert seen["body"]["inject_scheme"] == "Bearer"
    assert seen["body"]["headers"] == {"content-type": "application/json"}
    # The payload travels as a JSON string, verbatim.
    assert json.loads(seen["body"]["body"]) == PAYLOAD
    # The ignored key must never reach Katra as an Authorization header.
    assert "authorization" not in {k.lower() for k in seen["body"]["headers"]}


async def test_vault_mode_blocked_reason_is_surfaced(monkeypatch, identity_key):
    _vault_env(monkeypatch, identity_key)
    _mock(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"status": 0, "blocked": {"reason": "no active approval"}}
        ),
    )

    with pytest.raises(llm_vault.LLMTransportError) as excinfo:
        await llm_vault.post_chat(
            "https://api.deepseek.com/v1/chat/completions", PAYLOAD, timeout=15.0
        )

    assert "blocked" in str(excinfo.value)
    assert "no active approval" in str(excinfo.value)


async def test_vault_mode_upstream_status_reaches_caller(monkeypatch, identity_key):
    _vault_env(monkeypatch, identity_key)
    _mock(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"status": 429, "body": '{"error":"rate limited"}'}
        ),
    )

    result = await llm_vault.post_chat(
        "https://api.deepseek.com/v1/chat/completions", PAYLOAD, timeout=15.0
    )

    assert result.status_code == 429
    with pytest.raises(llm_vault.LLMTransportError) as excinfo:
        result.raise_for_status()
    assert "429" in str(excinfo.value)
    assert "rate limited" in str(excinfo.value)


async def test_vault_mode_unreachable_katra(monkeypatch, identity_key):
    _vault_env(monkeypatch, identity_key)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    _mock(monkeypatch, handler)

    with pytest.raises(llm_vault.LLMTransportError) as excinfo:
        await llm_vault.post_chat(
            "https://api.deepseek.com/v1/chat/completions", PAYLOAD, timeout=15.0
        )

    assert "Katra vault unreachable" in str(excinfo.value)


async def test_vault_mode_missing_identity_file_makes_no_request(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("LLM_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv("LLM_VAULT_KEY_FILE", str(tmp_path / "absent.key"))
    calls: list = []
    _mock(
        monkeypatch,
        lambda request: calls.append(request) or httpx.Response(200, json={}),
    )

    with pytest.raises(llm_vault.LLMTransportError) as excinfo:
        await llm_vault.post_chat(
            "https://api.deepseek.com/v1/chat/completions", PAYLOAD, timeout=15.0
        )

    assert "identity key unreadable" in str(excinfo.value)
    assert calls == []


async def test_direct_mode_still_uses_bearer_key(monkeypatch):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    _mock(monkeypatch, handler)
    result = await llm_vault.post_chat(
        "https://api.deepseek.com/v1/chat/completions",
        PAYLOAD,
        timeout=15.0,
        api_key="sk-direct",
    )

    assert result.json()["choices"][0]["message"]["content"] == "ok"
    assert seen["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert seen["authorization"] == "Bearer sk-direct"


def test_vault_mode_ignores_a_saved_key(monkeypatch, identity_key):
    _vault_env(monkeypatch, identity_key)
    llm_config._config["api_key"] = "sk-from-env"

    assert llm_vault.key_source() == "katra-vault"
    assert llm_config.key_source() == "katra-vault"
    assert llm_config.get_api_key() == ""

    llm_config.update_config({"api_key": "sk-entered-in-modal", "model": "deepseek-flash"})
    assert llm_config.get_api_key() == ""
    assert llm_config._config["api_key"] == ""
    assert llm_config.get_model() == "deepseek-flash"


def test_vault_mode_never_persists_a_key(monkeypatch, tmp_path, identity_key):
    _vault_env(monkeypatch, identity_key)
    path = tmp_path / "llm_config.json"
    monkeypatch.setattr(llm_config, "CONFIG_PATH", str(path))

    llm_config.update_config({"api_key": "sk-should-not-be-written", "model": "deepseek-flash"})

    saved = json.loads(path.read_text())
    assert saved.get("api_key", "") == ""
    assert "sk-should-not-be-written" not in path.read_text()
