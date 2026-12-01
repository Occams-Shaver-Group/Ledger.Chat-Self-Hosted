"""LLM transport — direct HTTP, or key injection through the Katra Vault.

Two modes, selected by the ``LLM_VAULT_URL`` environment variable:

* **direct** (default): the process holds the provider key and sends it as
  ``Authorization: Bearer <key>`` itself.  This is the self-hosted behaviour.
* **vault**: the process never holds the provider key.  Every call is POSTed
  to Katra's capability endpoint (``/api/v1/vault/capability/http``), which
  opens the secret under its own RBAC scope, injects
  ``Authorization: Bearer <secret>`` into the outbound request server-side,
  and returns the upstream status and body.  The key exists only inside
  Katra — it is never in this process's environment, memory, logs, or files.

The caller authenticates to Katra with an identity key file (Katra
convention: ``~/.katra/keys/katra-<identity>.key``).  That credential is
scoped and revocable: it can only ask Katra to use secrets the identity is
entitled to, which is a much smaller blast radius than a raw billing key.

Limits inherited from Katra's capability core, not configurable here:

* the upstream call is aborted by Katra after 30 s, so a slower generation
  surfaces as a blocked reason (``timeout``), not a successful response;
* only port 443 over https, public hostnames only (SSRF guard);
* the response body is capped at 5 MB.

Because of the 30 s ceiling the client timeout here is widened to
``max(timeout + 10, 40)`` seconds: a slow upstream then reports Katra's
blocked reason instead of a bare client-side read timeout.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

try:  # API package import
    from src.services.egress_policy import (
        EgressBlocked,
        external_egress_disabled,
        require_local_url,
    )
except ImportError:  # chat-ui loads this file as a plain module
    from egress_policy import (  # type: ignore[no-redef]
        EgressBlocked,
        external_egress_disabled,
        require_local_url,
    )

DEFAULT_KEY_FILE = "~/.katra/keys/katra-shoshin.key"
DEFAULT_SECRET_ID = "team:my-team/DEEPSEEK_API_KEY"
DEFAULT_SERVICE = "deepseek"
CAPABILITY_PATH = "/api/v1/vault/capability/http"
#: Katra aborts the upstream request after this many seconds (capability core).
KATRA_UPSTREAM_CEILING = 30.0
#: Extra head-room so Katra's own timeout wins and reports a reason.
CLIENT_TIMEOUT_MARGIN = 10.0
SNIPPET_CHARS = 300

# Test seam mirroring chat-ui/server.py: tests assign an httpx.MockTransport.
_transport: httpx.AsyncBaseTransport | None = None


class LLMTransportError(RuntimeError):
    """The LLM call failed: transport, vault refusal, or non-2xx status."""


class LLMResult:
    """Minimal response surface used by the call sites (``status``/``text``/``json``)."""

    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise LLMTransportError(
                f"LLM API returned {self.status_code}: {_snippet(self.text)}"
            )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"LLMResult(status_code={self.status_code}, chars={len(self.text)})"


def _snippet(text: str) -> str:
    """Bounded, single-line text for error messages (never contains the key)."""
    flat = " ".join((text or "").split())
    return flat[:SNIPPET_CHARS]


def vault_url() -> str:
    return (os.getenv("LLM_VAULT_URL") or "").strip()


def vault_enabled() -> bool:
    return bool(vault_url())


def key_source() -> str:
    """Where the provider key lives — surfaced by the settings endpoints."""
    return "katra-vault" if vault_enabled() else "config"


def _vault_settings() -> tuple[Path, str, str]:
    key_file = Path(
        os.path.expanduser(os.getenv("LLM_VAULT_KEY_FILE") or DEFAULT_KEY_FILE)
    )
    secret_id = os.getenv("LLM_VAULT_SECRET_ID") or DEFAULT_SECRET_ID
    service = os.getenv("LLM_VAULT_SERVICE") or DEFAULT_SERVICE
    return key_file, secret_id, service


def _client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, transport=_transport)


def _identity_key(key_file: Path) -> str:
    try:
        identity = key_file.read_text().strip()
    except OSError as exc:
        raise LLMTransportError(
            f"Katra identity key unreadable ({key_file}): {exc.__class__.__name__}"
        ) from exc
    if not identity:
        raise LLMTransportError(f"Katra identity key is empty ({key_file})")
    return identity


async def _post_via_vault(
    api_url: str, payload: dict, timeout: float
) -> LLMResult:
    key_file, secret_id, service = _vault_settings()
    identity = _identity_key(key_file)

    capability = {
        "secret_id": secret_id,
        "service": service,
        "method": "POST",
        "url": api_url,
        "inject_header": "Authorization",
        "inject_scheme": "Bearer",
        "body": json.dumps(payload),
        "headers": {"content-type": "application/json"},
    }
    client_timeout = max(timeout + CLIENT_TIMEOUT_MARGIN, KATRA_UPSTREAM_CEILING + 10.0)

    try:
        async with _client(client_timeout) as client:
            response = await client.post(
                vault_url().rstrip("/") + CAPABILITY_PATH,
                json=capability,
                headers={"X-MCP-Auth": identity},
            )
    except httpx.HTTPError as exc:
        raise LLMTransportError(
            f"Katra vault unreachable ({vault_url()}): {exc.__class__.__name__}"
        ) from exc

    if response.status_code >= 400:
        raise LLMTransportError(
            f"Katra vault refused the capability call ({response.status_code}): "
            f"{_snippet(response.text)}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise LLMTransportError("Katra vault returned a non-JSON response") from exc

    status = data.get("status") or 0
    if not status:
        blocked = (data.get("blocked") or {}).get("reason") or "unknown"
        raise LLMTransportError(f"Katra vault blocked the request: {blocked}")
    return LLMResult(int(status), data.get("body") or "")


async def post_chat(
    api_url: str,
    payload: dict,
    *,
    timeout: float,
    api_key: str = "",
) -> LLMResult:
    """POST an OpenAI-compatible chat payload and return the upstream response.

    In vault mode ``api_key`` is ignored on purpose: the key is injected by
    Katra and must never be sent from here.
    """
    if vault_enabled():
        if external_egress_disabled():
            raise LLMTransportError(
                "DISABLE_EXTERNAL_EGRESS=true forbids the LLM vault; use a "
                "local LLM_API_URL instead"
            )
        return await _post_via_vault(api_url, payload, timeout)

    try:
        require_local_url(api_url, "LLM call")
    except EgressBlocked as exc:
        raise LLMTransportError(str(exc)) from exc

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with _client(timeout) as client:
            response = await client.post(api_url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise LLMTransportError(
            f"LLM API unreachable: {exc.__class__.__name__}"
        ) from exc
    return LLMResult(response.status_code, response.text)
