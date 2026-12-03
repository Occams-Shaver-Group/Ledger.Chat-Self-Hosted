"""Runtime LLM configuration with optional file persistence (Contract F33).

The settings modal saves {api_url, model, api_key}; the orchestrator and
llm_router read the LIVE config through these getters instead of import-time
env constants, so a save takes effect without a restart.  ``LLM_CONFIG_PATH``
(optional env) persists the last saved config across restarts; env vars
remain the initial defaults.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path

from src.services import llm_vault

logger = logging.getLogger(__name__)

CONFIG_PATH: str = os.getenv("LLM_CONFIG_PATH", "")

_lock = threading.Lock()
_config: dict[str, str] = {
    "api_url": os.getenv(
        "LLM_API_URL", "https://api.deepseek.com/v1/chat/completions"
    ),
    "model": os.getenv("LLM_MODEL", "deepseek-v4-flash"),
    "api_key": os.getenv("LLM_API_KEY", ""),
}

_FIELDS = ("api_url", "model", "api_key")


#: Request-scoped override installed by the LLM credential resolver (F3).
#: Invisible until set: ``None`` means "use the deployment config".
_request_api_key: ContextVar[str | None] = ContextVar(
    "llm_request_api_key", default=None
)
_request_key_source: ContextVar[str] = ContextVar(
    "llm_request_key_source", default=""
)


@dataclass(frozen=True)
class RequestKeyTokens:
    """The two reset tokens for one request-scoped override.

    Deliberately holds nothing but opaque tokens, so its ``repr`` cannot
    contain the key it installs.
    """

    key: Token
    source: Token


def set_request_api_key(key: str, source: str) -> RequestKeyTokens:
    """Install a request-scoped key and return its reset tokens.

    The caller must hand the pair to :func:`reset_request_api_key` in a
    ``finally``; nesting is safe because each call owns its own tokens.
    """
    return RequestKeyTokens(
        key=_request_api_key.set(key),
        source=_request_key_source.set(source),
    )


def reset_request_api_key(tokens: RequestKeyTokens) -> None:
    """Restore the pre-request state, the newest token first."""
    _request_key_source.reset(tokens.source)
    _request_api_key.reset(tokens.key)


def request_key_source() -> str:
    """Where the effective key comes from -- never the key itself.

    ``katra-vault`` in vault mode, the override's source (``user``/``entity``)
    while one is installed, ``config`` when the deployment config holds a key,
    and ``none`` otherwise.
    """
    if llm_vault.vault_enabled():
        return "katra-vault"
    if _request_api_key.get() is not None:
        return _request_key_source.get()
    return "config" if _config["api_key"] else "none"


def _load_from_disk() -> None:
    if not CONFIG_PATH:
        return
    path = Path(CONFIG_PATH)
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        logger.warning("LLM config file unreadable (%s): %s", CONFIG_PATH, exc)
        return
    for field in _FIELDS:
        if field == "api_key" and llm_vault.vault_enabled():
            # The vault owns the key; a stale file value must never win.
            continue
        value = data.get(field)
        if isinstance(value, str) and value:
            _config[field] = value


def key_source() -> str:
    """Where the provider key comes from: ``katra-vault`` or ``config``."""
    return llm_vault.key_source()


def get_config() -> dict[str, str]:
    """Full config — callers must mask the key before exposing it."""
    return dict(_config)


def get_api_url() -> str:
    return _config["api_url"]


def get_model() -> str:
    return _config["model"]


def get_api_key() -> str:
    """The key this process would use for an LLM call.

    Always empty in vault mode (the key never enters this process).  A
    request-scoped override, installed by the credential resolver, wins over
    the deployment config and is reset when that request ends.
    """
    if llm_vault.vault_enabled():
        return ""
    override = _request_api_key.get()
    if override is not None:
        return override
    return _config["api_key"]


def update_config(fields: dict[str, str]) -> dict[str, str]:
    """Apply non-empty fields; persist when LLM_CONFIG_PATH is set.

    In vault mode an ``api_key`` field is ignored: the key never enters this
    process, so accepting one would silently do nothing while looking saved.
    """
    vault = llm_vault.vault_enabled()
    with _lock:
        for field in _FIELDS:
            if field == "api_key" and vault:
                continue
            value = fields.get(field)
            if isinstance(value, str) and value.strip():
                _config[field] = value.strip()
        if vault:
            _config["api_key"] = ""
        if CONFIG_PATH:
            try:
                Path(CONFIG_PATH).write_text(json.dumps(_config))
            except OSError as exc:
                logger.warning("LLM config file unwritable (%s): %s", CONFIG_PATH, exc)
    return dict(_config)


_load_from_disk()
