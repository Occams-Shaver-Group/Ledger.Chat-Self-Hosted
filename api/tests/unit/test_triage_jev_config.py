"""The triage gate must obey a Settings save immediately.

The JEV endpoint, model and key used to be module constants / environment
reads. These tests pin the live-config behaviour: a saved URL, key and model
are the ones a direct call uses; with no direct key the broker is asked at the
saved endpoint; and egress-disabled still fails closed even with a credential.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from src.services import llm_config, triage_service

DEFAULT_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_MODEL = "~typesafe/jev-latest"
DEFAULTS = {"api_url": DEFAULT_URL, "model": DEFAULT_MODEL, "api_key": ""}
SAVED_URL = "https://typesafe.example/decisions"
SAVED_MODEL = "~typesafe/jev-alt"
SAVED_KEY = "jev-saved-key-123456"
BENIGN = (
    "The invoice list does not refresh after I approve an invoice; I have to "
    "reload the page. Chrome 120 on Windows."
)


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
        "DISABLE_EXTERNAL_EGRESS",
    ):
        monkeypatch.delenv(variable, raising=False)


class _Response:
    def __init__(self, score: float) -> None:
        self.status_code = 200
        self.text = json.dumps({"answers": {"injection_attempt": {"noul": score}}})


class _CapturingClient:
    """The direct-path client, capturing exactly what would go on the wire."""

    captured: dict = {}

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, *, json=None, headers=None):
        type(self).captured.update(url=url, payload=json, headers=headers)
        return _Response(0.03)


@pytest.mark.asyncio
async def test_direct_call_uses_the_saved_url_key_and_model(monkeypatch) -> None:
    # An environment key is also present: the saved value must win.
    monkeypatch.setenv("JEV_API_KEY", "jev-env-key")
    llm_config.update_jev_config(
        {
            "jev_api_url": SAVED_URL,
            "jev_model": SAVED_MODEL,
            "jev_api_key": SAVED_KEY,
        }
    )
    monkeypatch.setattr(triage_service.httpx, "AsyncClient", _CapturingClient)

    verdict = await triage_service.triage(BENIGN)

    assert verdict.decision == "file"
    assert verdict.layer == "jev"
    assert _CapturingClient.captured["url"] == SAVED_URL
    assert _CapturingClient.captured["headers"]["Authorization"] == (
        f"Bearer {SAVED_KEY}"
    )
    assert _CapturingClient.captured["payload"]["model"] == SAVED_MODEL


def test_the_chat_gate_model_attribute_is_live() -> None:
    """``chat_gate_service`` reads ``triage_service.MODEL`` at call time."""
    assert triage_service.MODEL == DEFAULT_MODEL

    llm_config.update_jev_config({"jev_model": SAVED_MODEL})

    assert triage_service.MODEL == SAVED_MODEL


@pytest.mark.asyncio
async def test_broker_fallback_asks_the_saved_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("JEV_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv("JEV_VAULT_SECRET_ID", "team:test/JEV_API_KEY")
    llm_config.update_jev_config(
        {"jev_api_url": SAVED_URL, "jev_model": SAVED_MODEL}
    )
    captured: dict = {}

    async def _broker(url, payload, *, prefix, timeout=30.0, extra_headers=None):
        captured.update(url=url, payload=payload, prefix=prefix)
        return 200, json.dumps({"answers": {"injection_attempt": {"noul": 0.04}}})

    monkeypatch.setattr(triage_service, "post_json", _broker)

    assert triage_service.configured() is True
    verdict = await triage_service.triage(BENIGN)

    assert verdict.decision == "file"
    assert captured["url"] == SAVED_URL
    assert captured["prefix"] == "JEV"
    assert captured["payload"]["model"] == SAVED_MODEL


@pytest.mark.asyncio
async def test_no_key_and_no_broker_holds_without_calling_out(monkeypatch) -> None:
    monkeypatch.setattr(triage_service, "ask_jev", AsyncMock())

    verdict = await triage_service.triage(BENIGN)

    assert verdict.decision == "hold"
    assert verdict.layer == "none"
    assert triage_service.configured() is False
    triage_service.ask_jev.assert_not_awaited()


@pytest.mark.asyncio
async def test_egress_disabled_fails_closed_even_with_a_saved_key(
    monkeypatch,
) -> None:
    llm_config.update_jev_config({"jev_api_key": SAVED_KEY})
    monkeypatch.setenv("DISABLE_EXTERNAL_EGRESS", "true")

    async def _boom(*args, **kwargs):
        raise AssertionError("JEV must not be called with egress disabled")

    monkeypatch.setattr(triage_service, "ask_jev", _boom)

    verdict = await triage_service.triage(BENIGN)

    assert verdict.decision == "hold"
    assert verdict.layer == "egress"
    assert verdict.may_publish is False
    assert triage_service.configured() is False


@pytest.mark.asyncio
async def test_ask_jev_itself_refuses_when_egress_is_disabled(
    monkeypatch,
) -> None:
    llm_config.update_jev_config({"jev_api_key": SAVED_KEY})
    monkeypatch.setenv("DISABLE_EXTERNAL_EGRESS", "true")

    with pytest.raises(Exception, match="external egress disabled"):
        await triage_service.ask_jev({"model": SAVED_MODEL})
