"""Runtime LLM configuration with optional file persistence (Contract F33).

The settings modal saves {api_url, model, api_key}; the orchestrator and
llm_router read the LIVE config through these getters instead of import-time
env constants, so a save takes effect without a restart.  ``LLM_CONFIG_PATH``
(optional env) persists the last saved config across restarts; env vars
remain the initial defaults.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import threading
from pathlib import Path
from urllib.parse import urlsplit

from src.services import llm_vault

logger = logging.getLogger(__name__)

CONFIG_PATH: str = os.getenv("LLM_CONFIG_PATH", "")

#: A provider URL longer than this is not a provider URL.
API_URL_MAX = 2048

#: Hosts refused by name even when a resolver would hand back something else:
#: cloud metadata services expose the host's credentials and are never a
#: chat-completions provider.
BLOCKED_LLM_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        # Docker Desktop's aliases resolve to the operator's own machine.
        "host.docker.internal",
        "gateway.docker.internal",
    }
)

#: Names under these suffixes are private-network names by definition:
#: mDNS/avahi (``.local``) and the ICANN private-use TLD (``.internal``).
BLOCKED_LLM_HOST_SUFFIXES = (".localhost", ".local", ".internal")

#: Anything that is not printable URL text (CR/LF is the header-injection
#: shape; a space is never valid inside a URL).
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")


class InvalidLLMConfig(ValueError):
    """A runtime LLM configuration value was refused.

    The route layer turns this into a 4xx (``src.index`` registers the
    handler); the value is never applied and never persisted.
    """


def _is_global_ip(candidate: str) -> bool:
    """True only for a public unicast address.

    Loopback, RFC1918, link-local (including 169.254.169.254), CGNAT,
    reserved, multicast and unspecified space are not public.  IPv4-mapped,
    NAT64 and IPv4-compatible IPv6 literals are unwrapped first
    (``64:ff9b::127.0.0.1`` carries loopback in its low 32 bits); the shared
    transport helper is the one implementation of that rule.
    """
    return llm_vault.is_public_ip(candidate)


def _parse_ip_literal(host: str) -> "ipaddress.IPv4Address | ipaddress.IPv6Address | None":
    """The address ``host`` denotes, including legacy numeric spellings.

    ``socket.inet_aton`` accepts the forms a resolver also accepts
    (``127.1``, ``2130706433``, ``0x7f000001``), so ``http://2130706433/``
    cannot smuggle loopback past the dotted-quad check.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.ip_address(socket.inet_aton(host))
    except OSError:
        return None


def validate_api_url(raw: str) -> str:
    """Refuse an LLM endpoint that is not a public ``http(s)`` URL.

    The settings modal writes a process-global that every later prompt — and
    the deployment's provider key — is sent to.  A self-hosted deployment may
    still name a local provider through ``LLM_API_URL`` at start-up; a
    RUNTIME change is validated here and cannot point the process at
    loopback, a private network, a link-local address or a cloud metadata
    service (SSRF).

    Raises:
        InvalidLLMConfig: the URL is not an absolute http(s) URL, carries
            userinfo, or targets a non-public host.
    """
    if not isinstance(raw, str):
        raise InvalidLLMConfig("api_url must be a string")
    url = raw.strip()
    if not url:
        raise InvalidLLMConfig("api_url must not be empty")
    if len(url) > API_URL_MAX:
        raise InvalidLLMConfig("api_url is too long")
    if _CONTROL_OR_SPACE.search(url):
        raise InvalidLLMConfig(
            "api_url must not contain whitespace or control characters"
        )
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise InvalidLLMConfig("api_url is not a valid URL") from exc
    if parsed.scheme not in ("http", "https"):
        raise InvalidLLMConfig("api_url must use http or https")
    if not parsed.hostname:
        raise InvalidLLMConfig("api_url must name a host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise InvalidLLMConfig("api_url must not carry credentials")
    if port is not None and not (1 <= port <= 65535):  # defensive; urlsplit checks
        raise InvalidLLMConfig("api_url has an invalid port")

    host = parsed.hostname.lower().rstrip(".")
    if not host.isascii():
        # Normalise the look-alike dots (U+3002 etc.) before classification;
        # a name the codec cannot canonicalise is refused.
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise InvalidLLMConfig("api_url host is not a valid DNS name") from exc
    if host in BLOCKED_LLM_HOSTS or host.endswith(BLOCKED_LLM_HOST_SUFFIXES):
        raise InvalidLLMConfig(
            "api_url must not target a loopback, private or metadata host"
        )
    address = _parse_ip_literal(host)
    if address is not None:
        if not _is_global_ip(str(address)):
            raise InvalidLLMConfig(
                "api_url must not target a loopback, private, link-local or "
                "metadata address"
            )
        return url
    # A single-label name is a compose/k8s service, i.e. this deployment's
    # private network; a public provider always has a registrable domain.
    if "." not in host:
        raise InvalidLLMConfig(
            "api_url must name a public host, not a private-network service"
        )
    # Resolve the name and hold every answer to the same rule as a literal:
    # ``127.0.0.1.nip.io`` and ``localtest.me`` are public-looking names that
    # resolve onto this host.  A resolver failure is not a refusal — there is
    # no address to trust yet, and the transport re-checks at use (with
    # resolve-and-pin) before a connection is opened.
    protocol_port = port or (443 if parsed.scheme == "https" else 80)
    for resolved in llm_vault.resolve_addresses(host, protocol_port):
        if not _is_global_ip(resolved):
            raise InvalidLLMConfig(
                "api_url resolves to a loopback, private, link-local or "
                "metadata address"
            )
    return url


def validate_jev_model(raw: str) -> str:
    """Refuse a JEV model name that is not one bounded token.

    The model name is sent verbatim to the provider, so it may not carry
    whitespace or control characters (a newline would split a header or a
    line-oriented protocol), and it is bounded so a save cannot fill the
    config file with arbitrary text.

    Raises:
        InvalidLLMConfig: the model is not a bounded, single-token string.
    """
    if not isinstance(raw, str):
        raise InvalidLLMConfig("jev_model must be a string")
    model = raw.strip()
    if not model:
        raise InvalidLLMConfig("jev_model must not be empty")
    if len(model) > JEV_MODEL_MAX:
        raise InvalidLLMConfig("jev_model is too long")
    if _CONTROL_OR_SPACE.search(model):
        raise InvalidLLMConfig(
            "jev_model must not contain whitespace or control characters"
        )
    return model


_lock = threading.Lock()
_config: dict[str, str] = {
    "api_url": os.getenv(
        "LLM_API_URL", "https://api.deepseek.com/v1/chat/completions"
    ),
    "model": os.getenv("LLM_MODEL", "deepseek-v4-flash"),
    "api_key": os.getenv("LLM_API_KEY", ""),
}

_FIELDS = ("api_url", "model", "api_key")

#: JEV (TypeSafe's safety model) is configured the same way as the main LLM:
#: environment defaults, a saved value in the same private file, and a live
#: getter so a Settings save takes effect without a restart.  The broker
#: (``JEV_VAULT_URL`` + ``JEV_VAULT_SECRET_ID``) is only a fallback — a stored
#: or environment key always wins over it.
DEFAULT_JEV_API_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_JEV_MODEL = "~typesafe/jev-latest"
JEV_MODEL_MAX = 200

_JEV_FIELDS = ("api_url", "model", "api_key")

_jev_config: dict[str, str] = {
    "api_url": os.getenv("JEV_API_URL", DEFAULT_JEV_API_URL),
    "model": os.getenv("JEV_MODEL", DEFAULT_JEV_MODEL),
    "api_key": (os.getenv("JEV_API_KEY") or "").strip(),
}

#: ``settings`` when the key came from the config file (or an explicit save),
#: otherwise empty.  When no stored key exists the environment is consulted
#: live, so clearing a saved key falls back to ``JEV_API_KEY`` if the
#: deployment sets one, and to the broker (or none) if it does not.
_jev_key_origin: str = "environment" if _jev_config["api_key"] else ""

#: The file holds the provider key in direct mode; it must never be readable by
#: another process merely because the deployment forgot to set a umask (M35).
CONFIG_FILE_MODE = 0o600
CONFIG_DIR_MODE = 0o700


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` 0600, creating the parent 0700 (and re-chmod after).

    ``Path.write_text`` honours the process umask, which is typically 022 — the
    saved config, including a plaintext ``api_key``, would be world-readable.
    The final chmod also repairs a file that already existed with a wider mode.
    """
    parent = path.parent
    if parent not in (Path(""), Path("."), Path("/")):
        parent.mkdir(mode=CONFIG_DIR_MODE, parents=True, exist_ok=True)
        try:
            parent.chmod(CONFIG_DIR_MODE)
        except OSError as exc:  # noqa: BLE001 — best effort, the file mode is the control
            logger.warning("LLM config directory mode not set (%s): %s", parent, exc)
    # O_CREAT honours this mode only for a NEW file; the chmod below covers an
    # existing one.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, CONFIG_FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    finally:
        try:
            path.chmod(CONFIG_FILE_MODE)
        except OSError as exc:  # noqa: BLE001
            logger.warning("LLM config file mode not set (%s): %s", path, exc)


def _persisted_config() -> dict[str, str]:
    """The full flat map written to ``LLM_CONFIG_PATH`` (call under the lock).

    Main-LLM and JEV values share one private file, so either save rewrites a
    complete snapshot: a model-only save must not drop the saved JEV key.

    The JEV key is persisted ONLY when it was saved here.  An environment key
    is the deployment's, not this file's: copying it in would turn a live
    ``JEV_API_KEY`` rotation into a stale stored credential that wins on the
    next restart (and would misreport ``key_source`` as ``settings``).
    """
    data = dict(_config)
    for field in _JEV_FIELDS:
        if field == "api_key":
            data["jev_api_key"] = (
                _jev_config["api_key"] if _jev_key_origin == "settings" else ""
            )
        else:
            data[f"jev_{field}"] = _jev_config[field]
    return data


def _load_from_disk() -> None:
    global _jev_key_origin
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
    if not isinstance(data, dict):
        logger.warning("LLM config file is not an object (%s)", CONFIG_PATH)
        return
    for field in _FIELDS:
        if field == "api_key" and llm_vault.vault_enabled():
            # The vault owns the key; a stale file value must never win.
            continue
        value = data.get(field)
        if isinstance(value, str) and value:
            _config[field] = value
    for field in _JEV_FIELDS:
        value = data.get(f"jev_{field}")
        if isinstance(value, str) and value:
            _jev_config[field] = value
            if field == "api_key":
                # A saved key wins over JEV_API_KEY on every later read.
                _jev_key_origin = "settings"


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
    """The provider key held by this process — always empty in vault mode."""
    if llm_vault.vault_enabled():
        return ""
    return _config["api_key"]


# ---------------------------------------------------------------------------
# JEV (safety model) configuration
# ---------------------------------------------------------------------------


def _broker_configured() -> bool:
    """Whether the Katra capability broker can supply the JEV key.

    Imported lazily: ``llm_config`` otherwise depends only on ``llm_vault``,
    and the broker module must not become an import cycle through
    ``triage_service``.
    """
    from src.services.vault_capability import capability_configured

    return capability_configured("JEV")


def get_jev_config() -> dict[str, str]:
    """Full JEV config — callers must mask the key before exposing it."""
    with _lock:
        return dict(_jev_config)


def get_jev_api_url() -> str:
    return _jev_config["api_url"]


def get_jev_model() -> str:
    return _jev_config["model"]


def get_jev_api_key() -> str:
    """The direct JEV key: a saved one, else the live environment value.

    A stored key wins over ``JEV_API_KEY``.  When no key is stored the
    environment is consulted live (the previous behaviour), so a clear
    immediately falls back to a deployment-supplied key, then the broker.
    """
    with _lock:
        if _jev_key_origin == "settings" and _jev_config["api_key"]:
            return _jev_config["api_key"]
    return (os.getenv("JEV_API_KEY") or "").strip()


def jev_key_source() -> str:
    """Where the JEV key comes from: settings|environment|katra-vault|none."""
    if _jev_key_origin == "settings" and _jev_config["api_key"]:
        return "settings"
    if (os.getenv("JEV_API_KEY") or "").strip():
        return "environment"
    if _broker_configured():
        return "katra-vault"
    return "none"


def update_config(fields: dict[str, str]) -> dict[str, str]:
    """Apply non-empty fields; persist when LLM_CONFIG_PATH is set.

    An ``api_url`` is validated BEFORE anything is applied or written: a bad
    value raises :class:`InvalidLLMConfig` and leaves the previous config
    untouched, so a refused change is visible to the caller instead of being
    silently ignored.

    In vault mode an ``api_key`` field is ignored: the key never enters this
    process, so accepting one would silently do nothing while looking saved.
    """
    vault = llm_vault.vault_enabled()
    # Validate before taking the lock / mutating: a rejection must not leave
    # a half-applied config behind. A blank/absent field is "leave it alone",
    # not "set it to empty" — it never reaches the validator.
    api_url = fields.get("api_url")
    if isinstance(api_url, str) and api_url.strip():
        api_url = validate_api_url(api_url)
    else:
        api_url = None
    with _lock:
        for field in _FIELDS:
            if field == "api_key" and vault:
                continue
            value = fields.get(field)
            if field == "api_url":
                value = api_url
            if isinstance(value, str) and value.strip():
                _config[field] = value.strip()
        if vault:
            _config["api_key"] = ""
        if CONFIG_PATH:
            try:
                _write_private(Path(CONFIG_PATH), json.dumps(_persisted_config()))
            except OSError as exc:
                logger.warning("LLM config file unwritable (%s): %s", CONFIG_PATH, exc)
    return dict(_config)


def update_jev_config(
    fields: dict[str, str], *, clear_key: bool = False
) -> dict[str, str]:
    """Apply non-empty JEV fields; persist when ``LLM_CONFIG_PATH`` is set.

    ``jev_api_url`` and ``jev_model`` are validated BEFORE anything is
    applied or written, so a refused value leaves the previous configuration
    untouched.  Omitted or blank fields are left alone; ``clear_key`` removes
    the stored key and its ``settings`` origin in the same save.  If both a new
    key and ``clear_key`` arrive, the clear wins: removal is the explicit
    destructive intent.

    The key is never logged.
    """
    api_url = fields.get("jev_api_url")
    if isinstance(api_url, str) and api_url.strip():
        api_url = validate_api_url(api_url)
    else:
        api_url = None
    model = fields.get("jev_model")
    if isinstance(model, str) and model.strip():
        model = validate_jev_model(model)
    else:
        model = None
    key = fields.get("jev_api_key")
    key = key.strip() if isinstance(key, str) and key.strip() else None

    global _jev_key_origin
    with _lock:
        if api_url is not None:
            _jev_config["api_url"] = api_url
        if model is not None:
            _jev_config["model"] = model
        if key is not None:
            _jev_config["api_key"] = key
            _jev_key_origin = "settings"
        if clear_key:
            _jev_config["api_key"] = ""
            _jev_key_origin = ""
        if CONFIG_PATH:
            try:
                _write_private(Path(CONFIG_PATH), json.dumps(_persisted_config()))
            except OSError as exc:
                logger.warning("LLM config file unwritable (%s): %s", CONFIG_PATH, exc)
        return dict(_jev_config)


_load_from_disk()
