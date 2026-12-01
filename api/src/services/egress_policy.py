"""F68 — external egress policy for air-gapped deployments.

``DISABLE_EXTERNAL_EGRESS=true`` is a deployment-level promise: the features
that would otherwise call a third party stop before they open a socket.

Covered surfaces:

* **JEV triage** — the bug-report and chat gates hold/bypass instead of asking
  TypeSafe.
* **Bug-report publication** — GitHub issues and notification email are never
  sent; the report is stored and held locally.
* **The LLM** — the configured endpoint must be loopback/private/``.local``;
  the Katra LLM vault (a capability broker) is refused.
* **Capability-broker calls** — any ``*_VAULT_URL`` target or upstream URL
  that is not local is refused, so JEV/GitHub cannot leak through a broker
  that happens to be reachable.

The policy is deliberately checked at the *transport* boundaries
(``vault_capability.post_json`` and ``llm_vault.post_chat``) as well as at the
feature entry points, so a new caller cannot silently bypass it.

It does not cover integrations the operator configures separately (for
example an open-banking provider). For a hard guarantee, run the stack with no
outbound route; this switch is the application-level belt to that braces.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlparse

#: Values accepted as "on". Anything else (including unset) leaves egress on.
TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Docker Desktop's host aliases resolve to the operator's own machine.
_LOCAL_ALIASES = frozenset({"host.docker.internal", "gateway.docker.internal"})


class EgressBlocked(RuntimeError):
    """A feature that needs third-party egress was requested while disabled."""


def external_egress_disabled() -> bool:
    """True when the deployment has promised zero third-party calls."""
    return (os.getenv("DISABLE_EXTERNAL_EGRESS") or "").strip().lower() in TRUTHY


def _hostname(url: str) -> str:
    candidate = url.strip()
    if "://" not in candidate:
        candidate = f"//{candidate}"
    host = (urlparse(candidate).hostname or "").strip().lower()
    if not host:
        return ""
    if not host.isascii():
        # IDNA-normalise before classification. Unicode dot lookalikes
        # (U+3002, U+FF0E, U+FF61) are mapped to "." by the codec, so
        # ``evil。com`` cannot hide a public FQDN behind the single-label
        # branch below. A name the codec cannot canonicalise is refused.
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
    return host


def is_local_host(url: str) -> bool:
    """Whether ``url`` points at this machine or a private network.

    Accepts loopback and private/link-local IPs (v4 and v6), ``localhost``,
    ``*.local``, Docker Desktop's host aliases, and bare service names such as
    ``llm`` on a compose network. Public hostnames and public IPs are not
    local, even when a proxy would make the hop.
    """
    host = _hostname(url)
    if not host:
        return False
    if host == "localhost" or host.endswith(".local") or host in _LOCAL_ALIASES:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A single-label name is a compose/k8s service, not a public FQDN.
        return "." not in host
    return address.is_loopback or address.is_private or address.is_link_local


def require_external_egress(feature: str) -> None:
    """Raise when ``feature`` needs the public internet and it is disabled."""
    if external_egress_disabled():
        raise EgressBlocked(
            f"{feature} needs external egress, but DISABLE_EXTERNAL_EGRESS=true"
        )


def require_local_url(url: str, feature: str) -> None:
    """Refuse a non-local endpoint while egress is disabled.

    Called from the shared transports so every capability/LLM call passes the
    same check, including calls added after this module was written.
    """
    if external_egress_disabled() and not is_local_host(url):
        raise EgressBlocked(
            f"{feature} would call {url!r}, but external egress is disabled "
            "(DISABLE_EXTERNAL_EGRESS=true); only loopback, private-network, "
            ".local or single-label endpoints are permitted"
        )


def validate_llm_endpoint(url: str, *, vault_enabled: bool = False) -> None:
    """Refuse to boot an air-gapped deployment pointed at an external LLM.

    Raises:
        RuntimeError with an actionable message (the app should not start,
        because starting would mean the first chat silently leaves the host).
    """
    if not external_egress_disabled():
        return
    if vault_enabled:
        raise RuntimeError(
            "DISABLE_EXTERNAL_EGRESS=true cannot be combined with LLM_VAULT_URL: "
            "the vault is an external capability broker. Unset the LLM vault and "
            "point LLM_API_URL at a local OpenAI-compatible server."
        )
    if not is_local_host(url):
        raise RuntimeError(
            "DISABLE_EXTERNAL_EGRESS=true requires a local LLM endpoint, but "
            f"LLM_API_URL is {url!r}. Use loopback/private/.local (for example "
            "http://localhost:11434/v1/chat/completions) or unset the toggle."
        )
