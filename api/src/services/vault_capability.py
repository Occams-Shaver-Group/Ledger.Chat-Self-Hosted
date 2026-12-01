"""A capability broker client: make an HTTP call without holding the key.

This is the same contract `llm_vault` uses — POST the request you want made to
the broker, which opens the secret under its own RBAC scope, injects
`Authorization: Bearer <secret>` server-side, and returns the upstream status
and body. The secret never enters this process's environment, memory, logs or
files.

Kept separate from `llm_vault` on purpose: that module owns the LLM path and
has its own test seam, and a mailer should not be able to break it.

Environment (the mailer's settings are prefixed, so one process can talk to
two different secrets):

    <PREFIX>_VAULT_URL         e.g. AGENTMAIL_VAULT_URL=http://127.0.0.1:9012
    <PREFIX>_VAULT_SECRET_ID   the vault secret to inject
    <PREFIX>_VAULT_SERVICE     the service name the broker checks approval for
    <PREFIX>_VAULT_KEY_FILE    Katra identity key (default ~/.katra/keys/katra-shoshin.key)

Limits inherited from the broker: https on 443 only, public hostnames only,
30 s upstream ceiling, 5 MB response cap.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import httpx

from src.services.egress_policy import EgressBlocked, require_local_url

CAPABILITY_PATH = "/api/v1/vault/capability/http"
DEFAULT_KEY_FILE = "~/.katra/keys/katra-shoshin.key"
SNIPPET_CHARS = 300

#: Test seam, mirroring `llm_vault._transport`.
_transport: Optional[httpx.AsyncBaseTransport] = None


class CapabilityError(RuntimeError):
    """The broker was unreachable, refused, or the upstream call failed."""


def _setting(prefix: str, suffix: str) -> str:
    return (os.getenv(f"{prefix}_{suffix}") or "").strip()


def capability_configured(prefix: str) -> bool:
    return bool(_setting(prefix, "VAULT_URL") and _setting(prefix, "VAULT_SECRET_ID"))


def _snippet(text: str) -> str:
    return text[:SNIPPET_CHARS]


async def post_json(
    url: str,
    payload: Any,
    *,
    prefix: str,
    timeout: float = 30.0,
    extra_headers: Optional[dict[str, str]] = None,
) -> tuple[int, str]:
    """POST `payload` to `url` through the broker; return (status, body).

    Raises:
        CapabilityError when the broker cannot be reached, refuses, or the
        upstream call is blocked.
    """
    vault_url = _setting(prefix, "VAULT_URL")
    secret_id = _setting(prefix, "VAULT_SECRET_ID")
    service = _setting(prefix, "VAULT_SERVICE")
    try:
        require_local_url(url, f"{prefix} capability target")
        require_local_url(vault_url, f"{prefix} capability broker")
    except EgressBlocked as exc:
        raise CapabilityError(str(exc)) from exc
    key_file = Path(
        os.path.expanduser(_setting(prefix, "VAULT_KEY_FILE") or DEFAULT_KEY_FILE)
    )
    if not vault_url or not secret_id:
        raise CapabilityError(
            f"{prefix}_VAULT_URL and {prefix}_VAULT_SECRET_ID must both be set"
        )
    try:
        identity = key_file.read_text().strip()
    except OSError as exc:
        raise CapabilityError(
            f"Katra identity key unreadable ({key_file}): {exc.__class__.__name__}"
        ) from exc
    if not identity:
        raise CapabilityError(f"Katra identity key is empty ({key_file})")

    capability: dict[str, Any] = {
        "secret_id": secret_id,
        "service": service,
        "method": "POST",
        "url": url,
        "inject_header": "Authorization",
        "inject_scheme": "Bearer",
        "body": json.dumps(payload),
        "headers": {"content-type": "application/json"},
    }
    if extra_headers:
        capability["headers"].update(extra_headers)

    try:
        async with httpx.AsyncClient(
            timeout=max(timeout + 10.0, 40.0), transport=_transport
        ) as client:
            response = await client.post(
                vault_url.rstrip("/") + CAPABILITY_PATH,
                json=capability,
                headers={"X-MCP-Auth": identity},
            )
    except httpx.HTTPError as exc:
        raise CapabilityError(
            f"capability broker unreachable ({vault_url}): {exc.__class__.__name__}"
        ) from exc

    if response.status_code >= 400:
        raise CapabilityError(
            f"capability broker refused the call ({response.status_code}): "
            f"{_snippet(response.text)}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise CapabilityError("capability broker returned a non-JSON response") from exc

    status = data.get("status") or 0
    if not status:
        blocked = (data.get("blocked") or {}).get("reason") or "unknown"
        raise CapabilityError(f"capability broker blocked the request: {blocked}")
    return int(status), data.get("body") or ""
