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
* a public provider URL must be https — plaintext http is allowed only for
  loopback/private/local endpoints the operator configured explicitly;
* the response body is capped at 5 MB.

Because of the 30 s ceiling the client timeout here is widened to
``max(timeout + 10, 40)`` seconds: a slow upstream then reports Katra's
blocked reason instead of a bare client-side read timeout.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

try:  # API package import
    from src.services.egress_policy import (
        EgressBlocked,
        external_egress_disabled,
        is_local_host,
        require_local_url,
    )
except ImportError:  # chat-ui loads this file as a plain module
    from egress_policy import (  # type: ignore[no-redef]
        EgressBlocked,
        external_egress_disabled,
        is_local_host,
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


# ---------------------------------------------------------------------------
# Destination guard (SSRF)
# ---------------------------------------------------------------------------

#: NAT64's well-known prefix puts the IPv4 destination in the low 32 bits.
#: ``ipaddress`` reports ``64:ff9b::127.0.0.1`` as global, so the embedded
#: address must be unwrapped and checked explicitly.
_NAT64_WKP = ipaddress.ip_network("64:ff9b::/96")

#: Deprecated IPv4-compatible IPv6 (``::a.b.c.d``), the same shape without
#: the ``::ffff:`` marker.  ``::`` and ``::1`` also live here and unwrap to
#: non-public addresses, so no special case is needed.
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


class DestinationRefused(LLMTransportError):
    """An LLM destination is not a public unicast address."""


def _strip_ip_text(candidate: str) -> str:
    text = str(candidate or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    # A resolver may return a scoped link-local form (``fe80::1%eth0``).
    return text.split("%", 1)[0]


def _literal_address(host: str) -> (
    "ipaddress.IPv4Address | ipaddress.IPv6Address | None"
):
    """The address ``host`` denotes, including legacy numeric spellings."""
    try:
        return ipaddress.ip_address(_strip_ip_text(host))
    except ValueError:
        pass
    try:
        return ipaddress.ip_address(socket.inet_aton(host))
    except OSError:
        return None


def _embedded_ipv4(
    address: "ipaddress.IPv4Address | ipaddress.IPv6Address",
) -> tuple[ipaddress.IPv4Address, ...]:
    """IPv4 destinations carried inside an IPv6 address."""
    if address.version != 6:
        return ()
    found: list[ipaddress.IPv4Address] = []
    if address.ipv4_mapped is not None:
        found.append(address.ipv4_mapped)
    elif address in _NAT64_WKP or address in _IPV4_COMPATIBLE:
        found.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return tuple(found)


def is_public_ip(candidate: str) -> bool:
    """True only for a public unicast address, in any accepted spelling.

    Loopback, RFC1918, link-local (including 169.254.169.254), CGNAT,
    multicast, reserved and unspecified space are not public.  IPv4-mapped,
    NAT64 and IPv4-compatible IPv6 are unwrapped first: a literal such as
    ``64:ff9b::127.0.0.1`` must not borrow the v6 object's ``is_global``.
    """
    address = _literal_address(candidate)
    if address is None:
        return False
    for embedded in _embedded_ipv4(address):
        if not embedded.is_global:
            return False
    if address.version == 6 and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_global
    if (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    if address.version == 6 and address.is_site_local:
        return False
    return address.is_global


def resolve_addresses(host: str, port: int) -> tuple[str, ...]:
    """Every address ``getaddrinfo`` returns for ``host``; ``()`` on failure.

    An unresolvable name yields no address, not an invented one.  Callers
    decide whether that is a refusal (the transport, at use) or "let the
    connect fail" (configuration validation, which must not depend on DNS
    being reachable while it runs).
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return ()
    addresses: list[str] = []
    for family, _type, _proto, _canon, sockaddr in infos:
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        address = sockaddr[0]
        if address not in addresses:
            addresses.append(address)
    return tuple(addresses)


def _public_address_refusal(addresses: tuple[str, ...]) -> str | None:
    for address in addresses:
        if not is_public_ip(address):
            return address
    return None


#: Cloud metadata services that are not ``is_link_local`` in Python's
#: classification, but must never be an LLM destination.
_METADATA_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("192.0.0.192"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)


def _is_metadata_or_link_local(
    address: "ipaddress.IPv4Address | ipaddress.IPv6Address",
) -> bool:
    """True for link-local and cloud-metadata literals.

    The explicit-local exemption exists for a loopback/private LLM; it must
    not shelter the link-local metadata service (169.254.169.254, fe80::/10)
    or the IMDS aliases that are neither private nor global.
    """
    if address.is_link_local:
        return True
    return address in _METADATA_ADDRESSES


def validate_public_destination(url: str) -> None:
    """Re-check an LLM destination immediately before it is used.

    An explicitly local endpoint (loopback, a private address, ``.local`` or
    a single-label compose service) is the operator's start-up configuration
    — the air-gapped deployment depends on it — and is used as written.
    Everything else must resolve exclusively to public addresses: a
    public-looking name (``127.0.0.1.nip.io``, ``localtest.me``) cannot
    smuggle the request onto this host, and an IPv6 literal cannot carry a
    private destination in its NAT64/IPv4-embedded bits.

    The bytes are sent to the address checked here by
    :class:`_PinnedAsyncTransport`, so a second DNS answer between this check
    and the connect cannot move the request.
    """
    candidate = (url or "").strip()
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError as exc:
        raise LLMTransportError("LLM API URL is not a valid URL") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise LLMTransportError("LLM API URL must be an absolute http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise LLMTransportError("LLM API URL must not carry credentials")
    # Block link-local/metadata literals BEFORE the explicit-local exemption:
    # 169.254.169.254 and fe80::/10 are "local" to is_local_host but are the
    # cloud metadata service, not the operator's own LLM.
    early_literal = _literal_address(parsed.hostname.lower().rstrip("."))
    if early_literal is not None and _is_metadata_or_link_local(early_literal):
        raise DestinationRefused(
            "LLM API URL targets a link-local or metadata address"
        )
    if is_local_host(candidate):
        return

    # A public provider must be reached over TLS: the direct mode sends the
    # provider key as ``Authorization: Bearer`` itself, so an ``http://``
    # destination would put the key on the wire in cleartext (round-5
    # finding 4e40e425).  Loopback/private/local endpoints above are the
    # operator's explicit start-up configuration and keep http.
    if parsed.scheme != "https":
        raise LLMTransportError(
            "LLM API URL must use https for a public host; plaintext http "
            "would expose the provider key. Use https, or configure a "
            "loopback/private host for an explicitly local provider."
        )

    host = parsed.hostname.lower().rstrip(".")
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise LLMTransportError(
                "LLM API host is not a valid DNS name"
            ) from exc
    literal = _literal_address(host)
    if literal is not None:
        if not is_public_ip(str(literal)):
            raise DestinationRefused(
                "LLM API URL targets a loopback, private, link-local or "
                "metadata address"
            )
        return
    protocol_port = port or (443 if parsed.scheme == "https" else 80)
    addresses = resolve_addresses(host, protocol_port)
    if not addresses:
        # No answer to check.  The real transport refuses at connect time,
        # so a test seam or a transient resolver failure cannot be used to
        # skip this guard silently.
        return
    if _public_address_refusal(addresses) is not None:
        raise DestinationRefused(
            "LLM API host resolves to a loopback, private, link-local or "
            "metadata address"
        )


class _PinnedAsyncTransport(httpx.AsyncBaseTransport):
    """Resolve, validate and connect to the validated address.

    httpx would resolve the name itself at connect time, which leaves a
    window in which a rebinding DNS answer could move the request to
    loopback.  This transport resolves once, refuses a non-public answer and
    rewrites the request URL to the checked IP; ``sni_hostname`` and the
    original ``Host`` header keep TLS verification and virtual hosting
    intact.
    """

    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport(retries=0)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in ("http", "https"):
            raise LLMTransportError(
                f"LLM API URL must use http or https (got {url.scheme!r})"
            )
        local = is_local_host(str(url))
        # The same TLS rule as ``validate_public_destination``: a request
        # built by a caller that skipped the use-time guard must not carry
        # the provider key to a public ``http://`` host in cleartext.
        if url.scheme == "http" and not local:
            raise LLMTransportError(
                "LLM API URL must use https for a public host; plaintext "
                "http would expose the provider key"
            )
        if local:
            return await self._inner.handle_async_request(request)
        host = (url.host or "").lower().rstrip(".")
        if not host:
            raise LLMTransportError("LLM API URL must name a host")
        literal = _literal_address(host)
        if literal is not None:
            if not is_public_ip(str(literal)):
                raise DestinationRefused(
                    "LLM API URL targets a loopback, private, link-local or "
                    "metadata address"
                )
            return await self._inner.handle_async_request(request)

        port = url.port or (443 if url.scheme == "https" else 80)
        addresses = resolve_addresses(host, port)
        if not addresses:
            raise LLMTransportError(f"LLM API host {host!r} did not resolve")
        if _public_address_refusal(addresses) is not None:
            raise DestinationRefused(
                "LLM API host resolves to a loopback, private, link-local or "
                "metadata address"
            )

        headers = request.headers.copy()
        if "host" not in headers:
            default_port = 443 if url.scheme == "https" else 80
            shown = f"[{host}]" if ":" in host else host
            suffix = "" if url.port in (None, default_port) else f":{url.port}"
            headers["host"] = shown + suffix
        extensions = dict(request.extensions)
        if url.scheme == "https":
            extensions["sni_hostname"] = host

        # Every address was checked above; try them in order so a dual-stack
        # host with one broken family still connects.  Only a failure to
        # CONNECT falls through: a request that may have been sent is never
        # replayed against a second address.
        last_error: Exception | None = None
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=address),
                headers=headers,
                stream=request.stream,
                extensions=extensions,
            )
            try:
                return await self._inner.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or LLMTransportError(
            f"LLM API host {host!r} could not be connected to"
        )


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
    """The HTTP client for every LLM-capability call.

    With no test seam installed the transport is the resolve-and-pin one:
    the destination is validated and the socket is opened against the
    validated address, so a second DNS answer cannot rebind it.  A client
    built around an explicit transport therefore ignores proxy environment
    variables — a proxy would resolve the name a second time, outside the
    guard.
    """
    if _transport is not None:
        return httpx.AsyncClient(timeout=timeout, transport=_transport)
    return httpx.AsyncClient(timeout=timeout, transport=_PinnedAsyncTransport())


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
        # Katra re-checks its upstream, but the destination is validated
        # here too: the URL came from this process's runtime config, and a
        # public-looking name must not be handed over on trust.
        validate_public_destination(api_url)
        return await _post_via_vault(api_url, payload, timeout)

    try:
        require_local_url(api_url, "LLM call")
    except EgressBlocked as exc:
        raise LLMTransportError(str(exc)) from exc

    # Re-check at use.  The pinned transport enforces the same rule at
    # connect time; this check covers the injectable test transport and
    # refuses before any request object exists.
    validate_public_destination(api_url)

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
