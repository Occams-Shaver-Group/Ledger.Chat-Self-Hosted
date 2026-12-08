"""JEV credentials live in the same private runtime config as the main LLM.

The Settings modal used to be able to rotate only the main provider key; the
safety model that every chat message and bug report passes through was
environment-only. These tests pin the storage rules: documented defaults, a
partial save, an explicit clear, persistence across a reload, and the
source precedence (settings > environment > Katra capability broker).
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from src.services import llm_config

DEFAULT_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_MODEL = "~typesafe/jev-latest"
DEFAULTS = {"api_url": DEFAULT_URL, "model": DEFAULT_MODEL, "api_key": ""}


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """A fresh, empty runtime config for every test in this file.

    The module is a process global shared with the route and triage tests, so
    both the values and the file path are replaced and restored by
    ``monkeypatch``.
    """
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
    return tmp_path / "llm_config.json"


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


def test_documented_defaults_are_used_when_nothing_is_configured(_isolate) -> None:
    assert DEFAULT_URL == "https://openrouter.ai/api/alpha/decisions"
    assert DEFAULT_MODEL == "~typesafe/jev-latest"

    assert llm_config.get_jev_api_url() == DEFAULT_URL
    assert llm_config.get_jev_model() == DEFAULT_MODEL
    assert llm_config.get_jev_api_key() == ""
    assert llm_config.jev_key_source() == "none"
    assert not _isolate.exists()


# ---------------------------------------------------------------------------
# Partial update / clear / persistence
# ---------------------------------------------------------------------------


def test_partial_updates_leave_omitted_fields_alone(_isolate) -> None:
    llm_config.update_jev_config(
        {
            "jev_api_url": "https://typesafe.example/decisions",
            "jev_model": "~typesafe/jev-alt",
        }
    )

    llm_config.update_jev_config({"jev_model": "~typesafe/jev-mini"})

    config = llm_config.get_jev_config()
    assert config["api_url"] == "https://typesafe.example/decisions"
    assert config["model"] == "~typesafe/jev-mini"
    assert config["api_key"] == ""


def test_the_key_is_saved_and_masked_source_is_settings(_isolate) -> None:
    llm_config.update_jev_config({"jev_api_key": "jev-secret-123456"})

    assert llm_config.get_jev_api_key() == "jev-secret-123456"
    assert llm_config.jev_key_source() == "settings"

    saved = json.loads(_isolate.read_text())
    assert saved["jev_api_key"] == "jev-secret-123456"
    assert _mode(_isolate) == 0o600


def test_clear_removes_the_stored_key_and_its_origin(_isolate) -> None:
    llm_config.update_jev_config({"jev_api_key": "jev-secret-123456"})

    llm_config.update_jev_config({}, clear_key=True)

    assert llm_config.get_jev_api_key() == ""
    assert llm_config.jev_key_source() == "none"
    saved = json.loads(_isolate.read_text())
    assert saved["jev_api_key"] == ""


def test_values_survive_a_reload_and_a_stored_key_beats_the_environment(
    _isolate, monkeypatch
) -> None:
    llm_config.update_jev_config(
        {
            "jev_api_url": "https://typesafe.example/decisions",
            "jev_model": "~typesafe/jev-alt",
            "jev_api_key": "jev-saved-key",
        }
    )
    monkeypatch.setenv("JEV_API_KEY", "jev-env-key")

    # Simulate a process restart: the live values fall back to the environment
    # defaults, then the file is read again.
    llm_config._jev_config.update(DEFAULTS)
    llm_config._jev_key_origin = ""
    llm_config._load_from_disk()

    assert llm_config.get_jev_api_url() == "https://typesafe.example/decisions"
    assert llm_config.get_jev_model() == "~typesafe/jev-alt"
    assert llm_config.get_jev_api_key() == "jev-saved-key"
    assert llm_config.jev_key_source() == "settings"


def test_a_main_llm_save_keeps_the_saved_jev_values_in_the_same_file(
    _isolate,
) -> None:
    llm_config.update_jev_config({"jev_api_key": "jev-secret-123456"})

    llm_config.update_config({"model": "deepseek-flash"})

    saved = json.loads(_isolate.read_text())
    assert saved["model"] == "deepseek-flash"
    assert saved["jev_api_key"] == "jev-secret-123456"

    llm_config._jev_config.update(DEFAULTS)
    llm_config._jev_key_origin = ""
    llm_config._load_from_disk()
    assert llm_config.get_jev_api_key() == "jev-secret-123456"


@pytest.mark.parametrize("content", ["{not json", "[]", "null", '"text"'])
def test_an_unreadable_file_does_not_crash_the_load(_isolate, content: str) -> None:
    _isolate.parent.mkdir(parents=True, exist_ok=True)
    _isolate.write_text(content)

    llm_config._load_from_disk()

    assert llm_config.get_jev_api_url() == DEFAULT_URL
    assert llm_config.get_jev_model() == DEFAULT_MODEL


def test_a_model_only_save_does_not_persist_an_environment_key(
    monkeypatch, _isolate
) -> None:
    """The deployment's env key must not become a stale stored credential.

    Saving a model while ``JEV_API_KEY`` is exported used to copy that key
    into the config file; after a restart it then won as ``settings`` and a
    rotated environment key would be ignored.  Only a key saved through
    Settings belongs in the file.
    """
    monkeypatch.setenv("JEV_API_KEY", "jev-env-key")

    llm_config.update_jev_config({"jev_model": "~typesafe/jev-alt"})

    saved = json.loads(_isolate.read_text())
    assert saved["jev_model"] == "~typesafe/jev-alt"
    assert saved["jev_api_key"] == ""
    assert llm_config.get_jev_api_key() == "jev-env-key"
    assert llm_config.jev_key_source() == "environment"

    # A reload sees the model but still no stored key, so the environment
    # remains the live source.
    llm_config._jev_config.update(DEFAULTS)
    llm_config._jev_key_origin = ""
    llm_config._load_from_disk()
    assert llm_config.get_jev_model() == "~typesafe/jev-alt"
    assert llm_config.get_jev_api_key() == "jev-env-key"
    assert llm_config.jev_key_source() == "environment"


# ---------------------------------------------------------------------------
# Source precedence
# ---------------------------------------------------------------------------


def test_environment_is_used_when_no_key_is_saved(monkeypatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "jev-env-key")

    assert llm_config.get_jev_api_key() == "jev-env-key"
    assert llm_config.jev_key_source() == "environment"


def test_a_saved_key_wins_over_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "jev-env-key")

    llm_config.update_jev_config({"jev_api_key": "jev-saved-key"})

    assert llm_config.get_jev_api_key() == "jev-saved-key"
    assert llm_config.jev_key_source() == "settings"


def test_clearing_falls_back_to_the_environment_key(monkeypatch) -> None:
    monkeypatch.setenv("JEV_API_KEY", "jev-env-key")
    llm_config.update_jev_config({"jev_api_key": "jev-saved-key"})

    llm_config.update_jev_config({}, clear_key=True)

    assert llm_config.get_jev_api_key() == "jev-env-key"
    assert llm_config.jev_key_source() == "environment"


def test_the_broker_is_the_last_fallback(monkeypatch) -> None:
    monkeypatch.setenv("JEV_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv("JEV_VAULT_SECRET_ID", "team:test/JEV_API_KEY")

    assert llm_config.get_jev_api_key() == ""
    assert llm_config.jev_key_source() == "katra-vault"


def test_a_saved_key_wins_over_a_configured_broker(monkeypatch) -> None:
    monkeypatch.setenv("JEV_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv("JEV_VAULT_SECRET_ID", "team:test/JEV_API_KEY")

    llm_config.update_jev_config({"jev_api_key": "jev-saved-key"})

    assert llm_config.get_jev_api_key() == "jev-saved-key"
    assert llm_config.jev_key_source() == "settings"


# ---------------------------------------------------------------------------
# Validation — a refused value changes nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:9000/decisions",
        "http://10.0.0.5/decisions",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost/decisions",
        "http://metadata.google.internal/decisions",
    ],
)
def test_a_private_or_metadata_url_is_refused_before_anything_changes(
    _isolate, url: str
) -> None:
    before = llm_config.get_jev_api_url()

    with pytest.raises(llm_config.InvalidLLMConfig):
        llm_config.update_jev_config({"jev_api_url": url})

    assert llm_config.get_jev_api_url() == before
    assert not _isolate.exists()


def test_a_url_with_credentials_is_refused(_isolate) -> None:
    before = llm_config.get_jev_api_url()

    with pytest.raises(llm_config.InvalidLLMConfig):
        llm_config.update_jev_config(
            {"jev_api_url": "https://user:pass@typesafe.example/decisions"}
        )

    assert llm_config.get_jev_api_url() == before


@pytest.mark.parametrize(
    "model",
    [
        "bad model",
        "~typesafe/jev\nlatest",
        "~typesafe/jev\x00latest",
        "m" * (llm_config.JEV_MODEL_MAX + 1),
    ],
)
def test_a_model_with_whitespace_control_or_over_length_is_refused(
    _isolate, model: str
) -> None:
    before = llm_config.get_jev_model()

    with pytest.raises(llm_config.InvalidLLMConfig):
        llm_config.update_jev_config({"jev_model": model})

    assert llm_config.get_jev_model() == before
    assert not _isolate.exists()


def test_a_refused_model_does_not_apply_an_accompanying_url(_isolate) -> None:
    before_url = llm_config.get_jev_api_url()

    with pytest.raises(llm_config.InvalidLLMConfig):
        llm_config.update_jev_config(
            {
                "jev_api_url": "https://typesafe.example/decisions",
                "jev_model": "bad model",
            }
        )

    assert llm_config.get_jev_api_url() == before_url
    assert not _isolate.exists()
