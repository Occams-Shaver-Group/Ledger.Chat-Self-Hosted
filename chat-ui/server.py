"""Chat UI server for Agentic Accounting — serves the HTML frontend and
forwards the browser to the accounting API's real pipeline.

Contract F23: the mock world is GONE.  There is exactly ONE selector
(entity), ONE chat pipeline (the orchestrator), ONE report engine
(Formance + Postgres cross-check) and ONE plain-English explanation
source (the LLM over the real reports, via /api/books).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import time
from collections import OrderedDict, deque
from pathlib import Path
from urllib.parse import quote, urlsplit
from contextvars import ContextVar

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
import uvicorn

# The LLM transport and the money formatter are shared with the API service so
# there is exactly ONE implementation of each (api/src/services/llm_vault.py,
# api/src/services/currency.py). They are loaded as plain modules — importing
# the `src.services` package would drag SQLAlchemy/Pydantic into this process,
# which does not need them.
_API_SERVICES_DIR = Path(__file__).resolve().parent.parent / "api" / "src" / "services"
if str(_API_SERVICES_DIR) not in sys.path:
    sys.path.insert(0, str(_API_SERVICES_DIR))

import llm_vault  # noqa: E402
from currency import currency_for, format_money  # noqa: E402

API_BASE_URL_DEFAULT = "http://accounting-api:8000"
API_BASE_URL = os.getenv("API_BASE_URL", API_BASE_URL_DEFAULT)


# ── Sandbox (F1) ───────────────────────────────────────────────────────────
# Everything here is off unless SANDBOX_MODE=1, and every value is read at
# call time so one deployment's env never becomes another's assumption.

def _sandbox_mode() -> bool:
    """True only for the exact value ``SANDBOX_MODE=1``."""
    return os.getenv("SANDBOX_MODE", "0").strip() == "1"


def _sandbox_site_url() -> str:
    """Where the UI sends a visitor who has no link."""
    return os.getenv("SANDBOX_SITE_URL", "https://ledger-chat.com").strip()


def _sandbox_reset_label() -> str:
    """The nightly reset time the banner promises (F2)."""
    return os.getenv("SANDBOX_RESET_TIME", "03:00 UTC").strip() or "03:00 UTC"


def _cookie_secure() -> bool:
    """``COOKIE_SECURE=0`` is the only way to drop the Secure flag (local dev)."""
    return os.getenv("COOKIE_SECURE", "1").strip() != "0"


def _token_max_age(token: str) -> int | None:
    """Remaining lifetime from a JWT's ``exp`` claim, or None (M4).

    The password login response carries no ``expires_in`` (only the sandbox
    redemption does), so the cookie's ``Max-Age`` is read from the token
    itself. No signature check is needed to size a cookie attribute — the API
    validates the token on every forward — and a token this cannot read
    yields a session cookie, exactly as before.
    """
    try:
        _, payload_b64, _ = token.split(".")
        payload_b64 += "=" * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64))
        exp = int(claims["exp"])
    except (ValueError, KeyError, TypeError):
        return None
    remaining = exp - int(time.time())
    return remaining if remaining > 0 else None


logger = logging.getLogger(__name__)

app = FastAPI(title="Agentic Accounting Chat UI", version="0.2.0")

# ── Session ────────────────────────────────────────────────────────────────
# The browser holds the API access token in an HttpOnly cookie; every
# forward carries it. The API is the authority — chat-ui only refuses to
# proxy a request that has no session at all.
_session_token_var: ContextVar[str] = ContextVar("aa_session_token", default="")
_PUBLIC_PATHS = {"/", "/api/login", "/api/signup", "/api/logout", "/api/health", "/favicon.ico"}

#: A bug report is JSON with a bounded screenshot; the API caps the fields,
#: but FastAPI would have parsed the whole body first. Refuse a declared
#: oversize body before that parse (the per-route streaming cap is the
#: authority when Content-Length is absent).
_BUG_REPORT_MAX_BYTES = 4 * 1024 * 1024 + 64 * 1024


def _looks_like_session_jwt(token: str) -> bool:
    """Whether ``token`` is a structurally plausible, unexpired JWT.

    This is a cheap gateway pre-filter, not the authority: chat-ui does not
    hold the signing key, so it cannot verify the signature, and the API
    re-validates the token on every forward. It replaces "a cookie exists"
    with "a JWT-shaped, unexpired credential exists", rejecting ``alg: none``
    and an empty signature so a hand-written unsigned token cannot pass.
    Routes chat-ui answers itself call ``_require_verified_session`` because
    there is no upstream re-check on those paths.
    """
    if not isinstance(token, str) or token.count(".") != 2:
        return False
    header_b64, payload_b64, signature = token.split(".")
    if not header_b64 or not payload_b64 or not signature:
        return False
    try:
        header_b64 += "=" * (-len(header_b64) % 4)
        payload_b64 += "=" * (-len(payload_b64) % 4)
        header = json.loads(base64.urlsafe_b64decode(header_b64))
        claims = json.loads(base64.urlsafe_b64decode(payload_b64))
    except (ValueError, TypeError, json.JSONDecodeError):
        return False
    if not isinstance(header, dict) or not isinstance(claims, dict):
        return False
    alg = header.get("alg")
    if not alg or not isinstance(alg, str) or alg.lower() == "none":
        return False
    if not claims.get("sub"):
        return False
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        return False
    try:
        if float(exp) <= time.time():
            return False
    except (TypeError, ValueError):
        return False
    return True


class _BugReportTooLarge(ValueError):
    """The request body exceeded the bug-report cap while streaming."""


async def _read_capped_json(request: Request, limit: int) -> object:
    """Read and parse a JSON body without buffering more than ``limit``.

    ``Content-Length`` is advisory and absent on a chunked request, so the
    only reliable cap is the one applied while reading. The parser is not
    called until the byte count is known to be inside the limit.
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise _BugReportTooLarge
        chunks.append(chunk)
    return json.loads(b"".join(chunks))


@app.middleware("http")
async def _require_session(request: Request, call_next):
    path = request.url.path
    if path == "/api/bug-reports":
        declared = request.headers.get("content-length")
        if declared:
            try:
                size = int(declared)
            except ValueError:
                size = 0
            if size > _BUG_REPORT_MAX_BYTES:
                return JSONResponse(
                    status_code=413,
                    content={
                        "status": "error",
                        "type": "request_too_large",
                        "message": "bug report is too large",
                    },
                )
    if path.startswith("/api/") and path not in _PUBLIC_PATHS:
        token = request.cookies.get("aa_session", "")
        if not token or not _looks_like_session_jwt(token):
            return JSONResponse(
                status_code=401,
                content={"status": "error", "type": "unauthenticated"},
            )
        marker = _session_token_var.set(token)
        try:
            return await call_next(request)
        finally:
            _session_token_var.reset(marker)
    return await call_next(request)


def _session_auth_headers() -> dict[str, str]:
    token = _session_token_var.get()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _sandbox_login_closed() -> JSONResponse:
    """The answer to every password-login door while the sandbox is on."""
    return JSONResponse(
        status_code=404,
        content={"status": "error", "type": "sandbox_link_required"},
    )


#: Roles allowed to change deployment-wide settings. The same pair the API
#: uses for its own admin routes (``require_role("owner", "admin")``).
_ADMIN_ROLES = {"owner", "admin"}


async def _session_identity() -> tuple[str, dict | None]:
    """Resolve this request's cookie to a user, using the API as authority.

    Returns ``(state, user)`` where state is one of:

    * ``"anonymous"`` — no cookie at all;
    * ``"invalid"``   — the API rejected the token (expired, forged, revoked);
    * ``"down"``      — the API could not be reached, so the token is neither
                        confirmed nor denied;
    * ``"ok"``        — ``user`` is who the token belongs to.

    The middleware proves only that a cookie was PRESENT. For a proxied call
    that is enough, because the API validates the token again on the other
    side. For an endpoint chat-ui answers itself there is no other side, so
    "a cookie exists" is not an authorisation and this is.
    """
    headers = _session_auth_headers()
    if not headers:
        return "anonymous", None
    try:
        client = _get_upstream_client()
        resp = await client.get(f"{API_BASE_URL}/api/v1/auth/me", headers=headers)
    except httpx.HTTPError:
        return "down", None
    if resp.status_code == 401:
        return "invalid", None
    if resp.status_code != 200:
        return "down", None
    try:
        user = resp.json()
    except ValueError:
        return "down", None
    return "ok", user if isinstance(user, dict) else None


async def _require_admin() -> JSONResponse | None:
    """None when the caller is a signed-in owner/admin, else the refusal.

    Applied to the endpoints that change PROCESS STATE (the API backend URL,
    the LLM credentials) rather than one deployment's data. Before this guard
    those endpoints took any non-empty ``aa_session`` cookie as proof of a
    session and mutated globals that every later request obeys — so anyone
    who could set a cookie could point the deployment at their own server and
    collect the next login's plaintext password and bearer token.
    """
    state, user = await _session_identity()
    if state == "anonymous":
        return JSONResponse(
            status_code=401,
            content={"status": "error", "type": "unauthenticated"},
        )
    if state == "down":
        return JSONResponse(
            status_code=503,
            content={"status": "error", "type": "upstream_unreachable"},
        )
    if state == "invalid" or user is None:
        expired = JSONResponse(
            status_code=401,
            content={"status": "error", "type": "session_expired"},
        )
        expired.delete_cookie("aa_session", path="/")
        return expired
    if str(user.get("role", "")).lower() not in _ADMIN_ROLES:
        return JSONResponse(
            status_code=403,
            content={
                "status": "error",
                "type": "forbidden",
                "message": (
                    "Deployment settings can only be changed by an owner or "
                    "an administrator."
                ),
            },
        )
    return None


def _sandbox_read_only() -> JSONResponse:
    """The answer to every admin write while the sandbox is on (F2).

    The API refuses the same calls with a 403 of its own; this one keeps the
    refusal local so nothing is forwarded at all, and gives the page a type it
    can explain without parsing a prose detail.
    """
    return JSONResponse(
        status_code=403,
        content={"status": "error", "type": "sandbox_read_only"},
    )


async def _require_verified_session() -> JSONResponse | None:
    """None when the API confirms this cookie's token, else the refusal.

    ``_looks_like_session_jwt`` proves only shape; it cannot prove the
    signature because chat-ui does not hold the public key. A proxied route
    gets a second check from the API when the call is forwarded. A route
    chat-ui answers ITSELF has no second check, so it must ask the API here:
    a forged or unsigned JWT that passed the cheap middleware is refused, and
    an expired one clears the cookie.
    """
    state, user = await _session_identity()
    if state == "ok" and user is not None:
        return None
    if state == "anonymous":
        return JSONResponse(
            status_code=401,
            content={"status": "error", "type": "unauthenticated"},
        )
    if state == "down":
        return JSONResponse(
            status_code=503,
            content={"status": "error", "type": "upstream_unreachable"},
        )
    expired = JSONResponse(
        status_code=401,
        content={"status": "error", "type": "session_expired"},
    )
    expired.delete_cookie("aa_session", path="/")
    return expired


@app.post("/api/login")
async def login(data: dict, request: Request, response: Response):
    """Exchange owner (or any) credentials for a session cookie."""
    if _sandbox_mode():
        # Invariant 5: the only way into the sandbox is a signed link.
        return _sandbox_login_closed()
    email = (data or {}).get("email", "")
    password = (data or {}).get("password", "")
    if not email or not password:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "type": "missing_credentials"},
        )
    # The API sees this process as the peer for every login, so without the
    # visitor's address its per-IP throttle counts the whole world in one
    # bucket and a burst locks everyone out (round-5 finding e64cbd48).
    # ``_sandbox_client_ip`` honours a forwarded header only from a trusted
    # proxy and is not affected by a client-supplied spoof from elsewhere;
    # the API re-checks the same rule before believing it.
    headers: dict[str, str] = {}
    visitor_ip = _sandbox_client_ip(request)
    if _parse_ip(visitor_ip) is not None:
        headers["X-Forwarded-For"] = visitor_ip
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{API_BASE_URL}/api/v1/auth/login",
                json={"email": email, "password": password},
                headers=headers,
            )
    except httpx.HTTPError:
        return JSONResponse(
            status_code=502,
            content={"status": "error", "type": "upstream_unreachable"},
        )
    payload = {}
    try:
        payload = resp.json()
    except ValueError:
        pass
    if resp.status_code == 429:
        # The API's login throttle refused this attempt. Passing the 401 below
        # would tell the person their password is wrong and invite a retry
        # that makes the lockout longer; keep the status and the wait.
        return JSONResponse(
            status_code=429,
            content={"status": "error", "type": "login_throttled"},
            headers={"Retry-After": resp.headers.get("retry-after", "900")},
        )
    token = payload.get("access_token") if resp.status_code == 200 else None
    if not token:
        return JSONResponse(
            status_code=401,
            content={"status": "error", "type": "invalid_credentials"},
        )
    response.set_cookie(
        "aa_session",
        token,
        max_age=_token_max_age(token),
        httponly=True,
        # M4 — the main session cookie carried no Secure flag while the
        # sandbox redemption already did, so a plaintext-HTTP hop could leak
        # it. Both doors now use the same switch.
        secure=_cookie_secure(),
        # CSWSH defence in depth: the socket also checks Origin, but a
        # Strict cookie is never attached to a cross-site handshake at all.
        samesite="strict",
        path="/",
    )
    return {"status": "ok", "user": payload.get("user")}


@app.post("/api/signup")
async def signup(data: dict, request: Request, response: Response):
    """Create an account through the API and set the session cookie."""
    if _sandbox_mode():
        return _sandbox_login_closed()
    body = data or {}
    email = str(body.get("email", "")).strip()
    password = str(body.get("password", ""))
    display_name = str(body.get("display_name", "")).strip()
    setup_token = str(body.get("setup_token", "")).strip()
    if not email or not password or not display_name:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "type": "missing_fields"},
        )
    headers: dict[str, str] = {}
    visitor_ip = _sandbox_client_ip(request)
    if _parse_ip(visitor_ip) is not None:
        headers["X-Forwarded-For"] = visitor_ip
    if setup_token:
        headers["X-Setup-Token"] = setup_token
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{API_BASE_URL}/api/v1/auth/signup",
                json={
                    "email": email,
                    "password": password,
                    "display_name": display_name,
                },
                headers=headers,
            )
    except httpx.HTTPError:
        return JSONResponse(
            status_code=502,
            content={"status": "error", "type": "upstream_unreachable"},
        )
    payload = {}
    try:
        payload = resp.json()
    except ValueError:
        pass
    if resp.status_code not in (200, 201):
        detail = payload.get("detail") if isinstance(payload, dict) else None
        return JSONResponse(
            status_code=resp.status_code,
            content={"status": "error", "type": "signup_failed", "detail": detail},
        )
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not token:
        return JSONResponse(
            status_code=502,
            content={"status": "error", "type": "upstream_unreachable"},
        )
    response.set_cookie(
        "aa_session",
        token,
        max_age=_token_max_age(token),
        httponly=True,
        secure=_cookie_secure(),
        samesite="strict",
        path="/",
    )
    return {"status": "ok", "user": payload.get("user")}


@app.get("/api/login")
async def login_get():
    """There has never been a GET form here; the sandbox closes it too."""
    if _sandbox_mode():
        return _sandbox_login_closed()
    raise HTTPException(status_code=405, detail="Method Not Allowed")


@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie("aa_session", path="/")
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Sandbox entry (F1) — landing page and link redemption
# ---------------------------------------------------------------------------

_SANDBOX_FAILURE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex, nofollow">
<title>ledger.chat — link not valid</title>
<style>
  body { margin:0; min-height:100vh; display:flex; align-items:center;
         justify-content:center; padding:24px; background:#070708;
         color:#ececed; font-family:'Geist',system-ui,-apple-system,sans-serif; }
  main { max-width:440px; border:1px solid #1d1f23; border-radius:8px;
         padding:32px; background:#0f1114; }
  h1 { font-size:20px; font-weight:600; margin:0 0 12px; }
  p { color:#9ea3aa; font-size:14px; line-height:1.6; margin:0 0 20px; }
  a { color:#5eead4; font-size:14px; }
</style>
</head>
<body>
<main>
  <h1>This link is not valid</h1>
  <p>It may have expired, or it may have been copied incompletely. Ask for a
     fresh link to the live sandbox.</p>
  <a href="https://ledger-chat.com/#sandbox">Request a new link</a>
</main>
</body>
</html>
"""


def _sandbox_failure(status_code: int = 401) -> HTMLResponse:
    """One generic answer for every failure — no email, no token, no reason."""
    return HTMLResponse(
        content=_SANDBOX_FAILURE_HTML,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/sandbox")
async def sandbox_landing():
    """The landing page. No session required; nothing is consumed on a GET."""
    page = UI_DIR / "sandbox.html"
    if not page.exists():
        return JSONResponse(
            status_code=503,
            content={"status": "error", "type": "ui_missing"},
        )
    return HTMLResponse(
        content=page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an address, tolerating brackets, a port and IPv4-mapped IPv6."""
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.startswith("["):
        raw = raw[1:].split("]", 1)[0]
    elif raw.count(":") == 1 and "." in raw:  # 127.0.0.1:5432
        raw = raw.rsplit(":", 1)[0]
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _trusted_proxy_networks() -> list[
    ipaddress.IPv4Network | ipaddress.IPv6Network
]:
    """The proxies whose ``X-Forwarded-For`` this process may believe.

    Deployment configuration, read at call time. ``TRUSTED_PROXIES`` is the
    chat-ui name; ``LOGIN_TRUSTED_PROXY_IPS`` is accepted too because the API
    already uses that convention for the same addresses. Unset means trust
    nobody: the forwarded header is then ignored (the API does the same).
    """
    raw = os.getenv("TRUSTED_PROXIES", "") or os.getenv(
        "LOGIN_TRUSTED_PROXY_IPS", ""
    )
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring an invalid trusted-proxy entry")
    return networks


def _sandbox_client_ip(request: Request) -> str:
    """The visitor's address for the API's per-address rate limit.

    chat-ui is the only caller of the redeem endpoint and the API sees this
    process, not the browser, so the visitor's address must be forwarded for
    the budget to mean anything. ``X-Forwarded-For`` is attacker-supplied
    until the direct peer proves otherwise: it is honoured only when
    ``request.client.host`` is inside ``TRUSTED_PROXIES``, and the header is
    walked from the right so a spoofed leftmost hop cannot choose the bucket.
    With an untrusted (or no parseable) peer the header is ignored — the
    legacy first-hop behaviour is kept only when there is no address at all
    to classify, as in an in-process test client.
    """
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    client = request.client
    peer_raw = getattr(client, "host", "") or ""
    peer = _parse_ip(peer_raw)

    if peer is None:
        # No socket peer to classify (ASGI test client): keep the historical
        # first-hop shape rather than silently changing test-only behaviour.
        if forwarded:
            return forwarded.split(",")[0].strip()[:64]
        return peer_raw[:64]

    trusted = _trusted_proxy_networks()
    if forwarded and trusted and any(peer in net for net in trusted):
        for part in reversed(
            [p.strip() for p in forwarded.split(",") if p.strip()]
        ):
            candidate = _parse_ip(part)
            if candidate is None:
                continue
            if not any(candidate in net for net in trusted):
                return str(candidate)[:64]
    return str(peer)[:64]


@app.post("/sandbox/redeem")
async def sandbox_redeem(data: dict, request: Request):
    """Exchange the fragment for an ``aa_session`` cookie.

    The browser reads the signed link out of its own fragment and POSTs the
    four fields as JSON, so no token ever enters a request line, a server log
    or a referrer. chat-ui adds the service secret the API demands, and on
    success copies the JWT into the cookie and sends the browser to the app
    with a 303 — the POST itself must not become the history entry.
    """
    if not _sandbox_mode():
        return _sandbox_failure()

    secret = os.getenv("SANDBOX_REDEEM_SECRET", "").strip()
    if not secret:
        return _sandbox_failure(503)

    if not isinstance(data, dict):
        return _sandbox_failure()
    payload = {
        "e": data.get("e", ""),
        "id": data.get("id", ""),
        "exp": data.get("exp", 0),
        "t": data.get("t", ""),
    }

    forwarded_for = _sandbox_client_ip(request)
    headers = {"X-Sandbox-Secret": secret}
    if forwarded_for:
        headers["X-Forwarded-For"] = forwarded_for

    try:
        client = _get_upstream_client()
        resp = await client.post(
            f"{API_BASE_URL}/api/v1/sandbox/redeem",
            json=payload,
            headers=headers,
        )
    except httpx.HTTPError:
        return _sandbox_failure(502)

    if resp.status_code != 200:
        return _sandbox_failure()

    try:
        body = resp.json()
    except ValueError:
        return _sandbox_failure(502)

    token = body.get("access_token") if isinstance(body, dict) else None
    expires_in = body.get("expires_in") if isinstance(body, dict) else None
    if not token:
        return _sandbox_failure(502)

    max_age = (
        int(expires_in)
        if isinstance(expires_in, int) and not isinstance(expires_in, bool)
        and expires_in > 0
        else None
    )
    redirect = RedirectResponse(url="/", status_code=303)
    redirect.set_cookie(
        "aa_session",
        token,
        max_age=max_age,
        httponly=True,
        secure=_cookie_secure(),
        # CSWSH defence in depth: the socket also checks Origin, but a
        # Strict cookie is never attached to a cross-site handshake at all.
        samesite="strict",
        path="/",
    )
    return redirect


UI_DIR = Path(__file__).parent


@app.post("/api/sandbox/event")
async def sandbox_event(data: dict):
    """Record one sandbox interaction (F2) — ``share`` or ``company_switch``.

    The payload is a single enum: no email, no token, nothing a visitor typed.
    The line is structured (``event=<name>``) so the nightly operator log can
    count shares without parsing prose. Outside sandbox mode the route does
    not exist, exactly like the redeem door.
    """
    if not _sandbox_mode():
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    event = (data or {}).get("event")
    if event not in ("share", "company_switch"):
        return JSONResponse(
            status_code=400,
            content={"status": "error", "type": "invalid_event"},
        )
    logger.info("sandbox_event event=%s", event)
    return {"status": "ok"}


@app.get("/")
async def root():
    """Serve the chat UI from disk."""
    index_path = UI_DIR / "index.html"
    if not index_path.exists():
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "type": "ui_missing",
                "message": "chat-ui/index.html not found next to server.py",
            },
        )
    content = index_path.read_text()
    # F62: the page reports the commit that rendered it. A bug report whose
    # version is "unknown" sends the fixing agent looking at the wrong tree, so
    # when the build was never recorded the page reports nothing at all: the
    # API prints a null app_version as "not captured", and a word invented here
    # would be the same lie one layer earlier.
    build = (os.getenv("AA_BUILD") or "").strip() or None
    content = content.replace('"__AA_BUILD__"', json.dumps(build))
    # F1: the page must be able to tell that a missing session means "find
    # your link", not "type your password", and F2 reads the same two globals
    # for the banner and the hidden admin controls. They are served, never
    # fetched, so the page knows before its first request answers.
    flag = "true" if _sandbox_mode() else "false"
    content = content.replace('"__AA_SANDBOX_VALUE__"', json.dumps(flag))
    content = content.replace(
        '"__AA_SITE_URL_VALUE__"', json.dumps(_sandbox_site_url())
    )
    # F2: the banner promises a reset time. Served, not invented in the page,
    # so the deployment that actually schedules the reset owns the sentence.
    content = content.replace(
        '"__AA_SANDBOX_RESET_VALUE__"', json.dumps(_sandbox_reset_label())
    )
    # The page IS the app, so it must revalidate on every load: no-cache
    # (not no-store) still permits a cached copy, but never one shown
    # without asking the server — so a deploy is picked up on the next load.
    headers = {
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    return HTMLResponse(content=content, headers=headers)


@app.get("/api/health")
async def health():
    """Check if the accounting API backend is reachable."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{API_BASE_URL}/health")
            return {
                "status": "ok",
                "backend": "connected" if resp.status_code == 200 else "unhealthy",
            }
    except Exception:
        return {"status": "ok", "backend": "unreachable"}


@app.patch("/api/transactions/{transaction_id}/counterparty")
async def set_transaction_counterparty(transaction_id: str, data: dict):
    """PATCH -> /api/v1/transactions/{id}/counterparty.

    The repair path for a ledger row recorded without a counterparty. Forwarded
    as the signed-in user so the change is attributed to a person.
    """
    url = f"{API_BASE_URL}/api/v1/transactions/{transaction_id}/counterparty"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.patch(url, headers=headers, json=data)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/session")
async def session_status():
    """Is the cookie in this browser still a valid session?

    The middleware only proves a cookie was *present*, and an access token
    expires (ACCESS_TOKEN_TTL, 15 minutes by default). Asking the API who the
    token belongs to is the only honest answer, and the page needs it: it is
    what decides whether to show the login form.
    """
    headers = _session_auth_headers()
    if not headers:
        return JSONResponse(
            status_code=401,
            content={"status": "error", "type": "unauthenticated"},
        )
    try:
        client = _get_upstream_client()
        resp = await client.get(f"{API_BASE_URL}/api/v1/auth/me", headers=headers)
    except httpx.HTTPError:
        # The API is down, not the session: do not throw the user out for it.
        return JSONResponse(
            status_code=503,
            content={"status": "error", "type": "upstream_unreachable"},
        )
    if resp.status_code == 401:
        expired = JSONResponse(
            status_code=401,
            content={"status": "error", "type": "session_expired"},
        )
        expired.delete_cookie("aa_session", path="/")
        return expired
    if resp.status_code != 200:
        return JSONResponse(
            status_code=502,
            content={"status": "error", "type": "upstream_error"},
        )
    try:
        user = resp.json()
    except ValueError:
        user = {}
    return {"status": "ok", "user": user}


@app.get("/api/account")
async def account():
    """Return backend connection info to a verified session.

    This route is answered locally, so the middleware's structural JWT check
    is not an authorisation: it cannot verify the signature. Ask the API who
    the token belongs to before disclosing the deployment's backend address.
    """
    refusal = await _require_verified_session()
    if refusal is not None:
        return refusal
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{API_BASE_URL}/health")
            return {
                "backend_configured": resp.status_code == 200,
                "api_base_url": API_BASE_URL,
                "runtime_api_url_override": bool(_configured_api_origins()),
            }
    except Exception:
        return {
            "backend_configured": False,
            "api_base_url": API_BASE_URL,
            "runtime_api_url_override": bool(_configured_api_origins()),
        }


# ---------------------------------------------------------------------------
# LLM Configuration — stored in memory, initialized from env
# ---------------------------------------------------------------------------

#: A provider URL is short. Longer input is not a provider URL.
LLM_API_URL_MAX = 2048

#: Names that are never a chat-completions provider, whatever DNS says.
_BLOCKED_LLM_HOSTS = frozenset(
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
_BLOCKED_LLM_SUFFIXES = (".localhost", ".local", ".internal")
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")


def _llm_host_is_public(host: str) -> bool:
    """False for loopback, private, link-local, metadata and single-label hosts."""
    if not host.isascii():
        # Normalise look-alike dots (U+3002 etc.) before classification; a
        # name the codec cannot canonicalise is refused.
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return False
    if host in _BLOCKED_LLM_HOSTS or host.endswith(_BLOCKED_LLM_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        try:
            # A resolver also accepts these legacy spellings; ``127.1`` and
            # ``2130706433`` are loopback even though they are not dotted quads.
            ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            # A single-label name is a compose/k8s service on this
            # deployment's private network; a public provider has a
            # registrable domain.
            return "." in host
    # The shared helper unwraps IPv4-mapped, NAT64 and IPv4-compatible IPv6:
    # ``64:ff9b::127.0.0.1`` carries loopback in its low 32 bits.
    return llm_vault.is_public_ip(host)


def _validate_llm_api_url(raw: str) -> tuple[str | None, dict | None]:
    """Refuse a runtime LLM endpoint that could reach this host or its network.

    The settings modal writes a process global that every later prompt — and
    the deployment's provider key — is sent to.  A self-hosted deployment may
    still name a local provider through ``LLM_API_URL`` at start-up; a
    RUNTIME change is validated here so it cannot point the process at
    loopback, a private network, a link-local address or a cloud metadata
    service (SSRF).
    """
    if not isinstance(raw, str):
        return None, _invalid_api_url("api_url must be a string")
    url = raw.strip()
    if not url:
        return None, _invalid_api_url("api_url must not be empty")
    if len(url) > LLM_API_URL_MAX:
        return None, _invalid_api_url("api_url is too long")
    if _CONTROL_OR_SPACE.search(url):
        return None, _invalid_api_url(
            "api_url must not contain whitespace or control characters"
        )
    try:
        parsed = urlsplit(url)
        parsed.port  # noqa: B018 — raises on a malformed port
    except ValueError:
        return None, _invalid_api_url("api_url is not a valid URL")
    if parsed.scheme not in ("http", "https"):
        return None, _invalid_api_url("api_url must use http or https")
    if not parsed.hostname:
        return None, _invalid_api_url("api_url must name a host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None, _invalid_api_url("api_url must not carry credentials")
    host = parsed.hostname.lower().rstrip(".")
    if not _llm_host_is_public(host):
        return None, _invalid_api_url(
            "api_url must target a public host, not loopback, a private "
            "network, a link-local address or a metadata service"
        )
    # Resolve the name and hold every answer to the same rule: a
    # public-looking name (``127.0.0.1.nip.io``, ``localtest.me``) must not
    # resolve onto this host or its network.  A resolver failure is not a
    # refusal here — there is no address to trust yet, and the shared LLM
    # transport re-checks at use (resolve-and-pin) before connecting.
    protocol_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    for address in llm_vault.resolve_addresses(host, protocol_port):
        if not llm_vault.is_public_ip(address):
            return None, _invalid_api_url(
                "api_url resolves to a loopback, private, link-local or "
                "metadata address"
            )
    return url, None


LLM_CONFIG = {
    "api_url": os.getenv("LLM_API_URL", "https://api.deepseek.com/v1/chat/completions"),
    "model": os.getenv("LLM_MODEL", "deepseek-flash"),
    "api_key": os.getenv("LLM_API_KEY", ""),
}

#: The API persists Settings-saved provider values here.  chat-ui reads the
#: same private file (mounted read-only) so a container restart cannot leave
#: the books pane with no key while chat still works from the API's copy.
LLM_CONFIG_PATH = os.getenv("LLM_CONFIG_PATH", "/data/llm_config.json")


def _saved_llm_config() -> dict:
    """The persisted provider config, or an empty dict when unreadable."""
    try:
        data = json.loads(Path(LLM_CONFIG_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _effective_llm_config() -> dict:
    """In-memory runtime config with the persisted saved values winning.

    F33: a value saved in Settings must survive a restart.  The API owns the
    write; chat-ui only reads the same file.
    """
    config = dict(LLM_CONFIG)
    saved = _saved_llm_config()
    for field in ("api_url", "model", "api_key"):
        value = saved.get(field)
        if isinstance(value, str) and value.strip():
            config[field] = value.strip()
    return config


@app.get("/api/llm-config")
async def get_llm_config():
    """Return current LLM configuration (key masked, never the key itself).

    Owner/admin only. The masked key is still eight characters of a credential
    and the response names the provider and model, so this is an
    administrator's view. In sandbox mode it is not served at all: a visitor
    has no business reading the deployment's LLM configuration.
    """
    if _sandbox_mode():
        return _sandbox_read_only()
    refusal = await _require_admin()
    if refusal is not None:
        return refusal
    source = llm_vault.key_source()
    effective = _effective_llm_config()
    key = effective["api_key"] if source != "katra-vault" else ""
    return {
        "api_url": effective["api_url"],
        "model": effective["model"],
        "api_key": key[:8] + "***" if key else "",
        "has_key": bool(key) or source == "katra-vault",
        "key_source": source,
    }


@app.post("/api/llm-config")
async def update_llm_config(data: dict):
    """Update LLM configuration; a key is refused while the vault owns it.

    ``api_url`` is validated before anything is applied: an administrator can
    change where every later prompt and the provider key go, so the target
    must be a public ``http(s)`` endpoint (no loopback, private network,
    link-local address or metadata service). A refused value leaves the
    previous configuration untouched.
    """
    if _sandbox_mode():
        # F2 — global credentials are administration, not a demo action.
        return _sandbox_read_only()
    refusal = await _require_admin()
    if refusal is not None:
        return refusal
    candidate_url = data.get("api_url")
    if candidate_url:
        validated_url, url_error = _validate_llm_api_url(candidate_url)
        if url_error is not None:
            return JSONResponse(status_code=400, content=url_error)
        data = {**data, "api_url": validated_url}
    global LLM_CONFIG
    source = llm_vault.key_source()
    ignored: list[str] = []
    for field in ("api_url", "model", "api_key"):
        if field not in data or not data[field]:
            continue
        if field == "api_key" and source == "katra-vault":
            ignored.append(field)
            continue
        LLM_CONFIG[field] = data[field]
    if source == "katra-vault":
        LLM_CONFIG["api_key"] = ""
    # Push to accounting API so the LLM chat can use the new config.  Only the
    # fields THIS request supplied travel: an env-configured local provider URL
    # (legitimate at start-up) must not be re-sent on a model-only save and
    # refused there, and the key is not re-transmitted for no reason.
    push = {
        field: data[field]
        for field in ("api_url", "model", "api_key")
        if data.get(field)
    }
    if source == "katra-vault":
        push.pop("api_key", None)
    if push:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"{API_BASE_URL}/api/v1/chat/llm-config",
                    json=push,
                    # The API route requires a signed-in user; without this the
                    # push is a 401 and the config never reaches the chat.
                    headers=_session_auth_headers(),
                )
        except Exception:
            pass
    config = {k: v for k, v in LLM_CONFIG.items() if k != "api_key"}
    config["key_source"] = source
    if ignored:
        config["ignored"] = ignored
    return {"status": "ok", "config": config}


# ---------------------------------------------------------------------------
# JEV (safety model) configuration — the same private file as the main LLM
# ---------------------------------------------------------------------------

#: The only fields this proxy forwards. Anything else in the browser's body
#: is dropped so a typo cannot grow into an API surface.
_JEV_CONFIG_FIELDS = (
    "jev_api_url",
    "jev_model",
    "jev_api_key",
    "clear_jev_api_key",
)


def _upstream_error_message(data, fallback: str) -> str:
    """The human-readable reason in an upstream error body, or ``fallback``.

    FastAPI answers validation errors as ``{"detail": "..."}`` (or a list of
    field errors); chat-ui maps either to one line the Settings modal can
    show.  The body never carries the key.
    """
    if isinstance(data, dict):
        detail = data.get("detail")
        if detail is None:
            detail = data.get("message")
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, dict):
            message = detail.get("message") or detail.get("type")
            if isinstance(message, str) and message:
                return message
        message = data.get("message")
        if isinstance(message, str) and message:
            return message
    return fallback


@app.get("/api/jev-config")
async def get_jev_config():
    """The accounting API's JEV view (key already masked upstream).

    Owner/admin only, and never served in sandbox mode: the endpoint names
    the safety provider and tells a visitor whether a key exists.  A failed
    read is reported as one, not as an empty configuration.
    """
    if _sandbox_mode():
        return _sandbox_read_only()
    refusal = await _require_admin()
    if refusal is not None:
        return refusal
    try:
        client = _get_upstream_client()
        resp = await client.get(
            f"{API_BASE_URL}/api/v1/chat/llm-config",
            headers=_session_auth_headers(),
        )
    except httpx.HTTPError:
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "upstream_unreachable",
                "message": "The accounting API is unreachable.",
            },
        )
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code != 200:
        status = resp.status_code if 400 <= resp.status_code < 600 else 502
        return JSONResponse(
            status_code=status,
            content={
                "status": "error",
                "type": "upstream_error",
                "message": _upstream_error_message(
                    data, "The accounting API refused the JEV configuration."
                ),
            },
        )
    jev = data.get("jev") if isinstance(data, dict) else None
    if not isinstance(jev, dict):
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "invalid_upstream_response",
                "message": "The accounting API did not return a JEV configuration.",
            },
        )
    return jev


@app.post("/api/jev-config")
async def update_jev_config(data: dict):
    """Forward the JEV fields to the API; surface its refusal.

    Only the four JEV fields travel, with the signed-in administrator's
    bearer token.  A validation failure (422) or transport failure (502) is
    returned as an error body — the page must never report "Saved" for a push
    the API rejected.
    """
    if _sandbox_mode():
        return _sandbox_read_only()
    refusal = await _require_admin()
    if refusal is not None:
        return refusal
    push = {field: data[field] for field in _JEV_CONFIG_FIELDS if field in data}
    if "clear_jev_api_key" in push:
        push["clear_jev_api_key"] = bool(push["clear_jev_api_key"])
    for field in ("jev_api_url", "jev_model", "jev_api_key"):
        if field in push and not isinstance(push[field], str):
            return JSONResponse(
                status_code=422,
                content={
                    "status": "error",
                    "type": "invalid_jev_config",
                    "message": f"{field} must be a string",
                },
            )
    try:
        client = _get_upstream_client()
        resp = await client.post(
            f"{API_BASE_URL}/api/v1/chat/llm-config",
            json=push,
            headers=_session_auth_headers(),
        )
    except httpx.HTTPError:
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "upstream_unreachable",
                "message": "The accounting API is unreachable; JEV settings were not saved.",
            },
        )
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if resp.status_code == 422:
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "type": "invalid_jev_config",
                "message": _upstream_error_message(
                    payload, "The accounting API refused the JEV configuration."
                ),
            },
        )
    if resp.status_code != 200:
        status = resp.status_code if 400 <= resp.status_code < 600 else 502
        return JSONResponse(
            status_code=status,
            content={
                "status": "error",
                "type": "upstream_error",
                "message": _upstream_error_message(
                    payload, "The accounting API could not save the JEV configuration."
                ),
            },
        )
    config = payload.get("config") if isinstance(payload, dict) else None
    jev = config.get("jev") if isinstance(config, dict) else None
    if not isinstance(jev, dict):
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "invalid_upstream_response",
                "message": "The accounting API did not return a JEV configuration.",
            },
        )
    return {"status": "ok", "jev": jev}


#: Hosts refused even when an operator allow-lists them: cloud metadata
#: services hand out credentials for the host itself, never an accounting API.
_ALWAYS_BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}


def _invalid_api_url(message: str) -> dict:
    return {"status": "error", "type": "invalid_api_url", "message": message}


def _normalise_origin(raw: str) -> tuple[str | None, dict | None]:
    """Parse ``raw`` as an absolute http(s) origin, or explain the refusal.

    Strict by construction: a scheme and a host, and nothing else. Userinfo is
    rejected (``https://good.test@evil.test`` reads as good.test), as are a
    query, a fragment and any path — the base URL is concatenated with API
    paths, so a path prefix would be silently rewritten on every forward.
    """
    if not raw:
        return None, _invalid_api_url("api_base_url must be an http(s) origin")
    try:
        parsed = httpx.URL(raw)
        port = parsed.port
        host = parsed.host
    except (httpx.InvalidURL, ValueError):
        return None, _invalid_api_url("api_base_url must be an http(s) origin")
    if parsed.scheme not in ("http", "https") or not host:
        return None, _invalid_api_url("api_base_url must be an http(s) origin")
    if parsed.userinfo:
        return None, _invalid_api_url("api_base_url must not carry credentials")
    if parsed.query or parsed.fragment:
        return None, _invalid_api_url(
            "api_base_url must not carry a query or fragment"
        )
    if parsed.path not in ("", "/"):
        return None, _invalid_api_url(
            "api_base_url must be an origin; set a path prefix in API_BASE_URL"
        )
    if host.lower() in _ALWAYS_BLOCKED_HOSTS:
        return None, _invalid_api_url(
            "api_base_url must not target a metadata service"
        )
    bracketed = f"[{host}]" if ":" in host else host
    origin = f"{parsed.scheme}://{bracketed}"
    if port is not None:
        origin += f":{port}"
    return origin, None


def _configured_api_origins() -> set[str]:
    """The origins an administrator may repoint this process at.

    Read from ``API_BASE_URL_ALLOWED_ORIGINS`` (comma-separated absolute
    origins) at call time, like every other deployment value here. Unset — the
    default — means the runtime override is DISABLED: the backend is whatever
    ``API_BASE_URL`` said at start-up and no session can move it.

    Allow-list entries are deployment configuration, not user input, so they
    are the only targets this process will ever attach a user's bearer token
    to. A host that is merely reachable is not thereby trusted.
    """
    origins: set[str] = set()
    for item in os.getenv("API_BASE_URL_ALLOWED_ORIGINS", "").split(","):
        origin, _ = _normalise_origin(item.strip())
        if origin is not None:
            origins.add(origin)
    return origins


@app.post("/api/settings")
async def update_settings(data: dict):
    """Point the process at a different API backend.

    Deployment configuration, not a per-session preference: this URL decides
    where every user's plaintext password, bearer token and LLM provider key
    is sent. It is owner/admin-only (the cookie is resolved against the API,
    not merely present), it is refused outright unless the deployment names
    the target in ``API_BASE_URL_ALLOWED_ORIGINS``, and the change is logged.
    """
    if _sandbox_mode():
        # F2 — a visitor must not be able to point the deployment elsewhere.
        return _sandbox_read_only()
    refusal = await _require_admin()
    if refusal is not None:
        return refusal
    global API_BASE_URL
    new_url = (data.get("api_base_url") or "").strip()
    if not new_url:
        return {"status": "ok", "updated": [], "message": "No settings changed."}
    origin, error = _normalise_origin(new_url)
    if error is not None:
        return JSONResponse(status_code=400, content=error)
    allowed = _configured_api_origins()
    if not allowed:
        return JSONResponse(
            status_code=403,
            content={
                "status": "error",
                "type": "runtime_override_disabled",
                "message": (
                    "The API base URL is deployment configuration. Set "
                    "API_BASE_URL and restart, or allow-list the target in "
                    "API_BASE_URL_ALLOWED_ORIGINS."
                ),
            },
        )
    if origin not in allowed:
        return JSONResponse(
            status_code=403,
            content={
                "status": "error",
                "type": "api_url_not_allowed",
                "message": "api_base_url is not in API_BASE_URL_ALLOWED_ORIGINS.",
            },
        )
    previous = API_BASE_URL
    API_BASE_URL = origin
    logger.warning(
        "API backend URL changed by an owner/admin: %s -> %s", previous, origin
    )
    return {
        "status": "ok",
        "updated": ["api_base_url"],
        "message": "Settings saved. Reconnect to use new URL.",
    }


# ---------------------------------------------------------------------------
# Orchestrator forwarding (Contract F7) — real pipeline only, NO mock fallback.
#
# These endpoints mirror the accounting API's /api/v1/orchestrator/* routes.
# Requests are forwarded over httpx with status codes and JSON passed through
# untouched.  If the upstream API is unreachable the response is 502 JSON.
#
# Test seam: assign an httpx.AsyncClient (e.g. one built on httpx.MockTransport)
# to server._upstream_client — the endpoints use it instead of a real socket.
# ---------------------------------------------------------------------------
_upstream_client: httpx.AsyncClient | None = None

_RETRY_BACKOFF_SECONDS = 0.6


class _ColdBootRetryTransport(httpx.AsyncBaseTransport):
    """One retry (short backoff) on connection-level failures.

    The API and UI restart together (Contract F32): the browser's first
    request can race the API's bind.  One quick retry absorbs that window;
    anything else surfaces as the usual 502 upstream_unreachable.  Retrying
    is safe here because every forwarded body is a buffered JSON dict.
    """

    def __init__(
        self, inner: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        last_exc: httpx.HTTPError | None = None
        for attempt in (0, 1):
            try:
                return await self._inner.handle_async_request(request)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
        assert last_exc is not None  # loop always runs both attempts
        raise last_exc

_ORCHESTRATOR_ROUTES = {
    "message": {"method": "POST", "path": "/api/v1/orchestrator/message"},
    "approve": {"method": "POST", "path": "/api/v1/orchestrator/approve"},
    "reject": {"method": "POST", "path": "/api/v1/orchestrator/reject"},
    "pending": {"method": "GET", "path": "/api/v1/orchestrator/pending"},
}


async def _inject_session(request: httpx.Request) -> None:
    """Attach the browser session's token to every upstream request."""
    token = _session_token_var.get()
    if token and "authorization" not in request.headers:
        request.headers["authorization"] = f"Bearer {token}"


def _get_upstream_client() -> httpx.AsyncClient:
    """Return the injectable upstream client (tests replace this seam)."""
    global _upstream_client
    if _upstream_client is None:
        _upstream_client = httpx.AsyncClient(
            timeout=10.0,
            # Internal service calls must never ride the host's HTTP_PROXY:
            # accounting-api:8000 is private, and NO_PROXY is not guaranteed
            # in the deploy environment. trust_env=False is the same intent,
            # applied once for every forward built on this seam.
            trust_env=False,
            transport=_ColdBootRetryTransport(),
            event_hooks={"request": [_inject_session]},
        )
    return _upstream_client


_llm_upstream_client: httpx.AsyncClient | None = None


def _get_llm_upstream_client() -> httpx.AsyncClient:
    """Client for the LLM-bearing forward (message) — the classify call can
    take ~30s (deepseek-flash + the prose retry); the shared 10s client
    would 502 mid-classify (Contract F36).  F69: the advice call may take up
    to 180s, so this client waits 180s."""
    global _llm_upstream_client
    if _llm_upstream_client is None:
        _llm_upstream_client = httpx.AsyncClient(
            timeout=180.0,
            transport=_ColdBootRetryTransport(),
            event_hooks={"request": [_inject_session]},
        )
    return _llm_upstream_client


async def _forward_orchestrator(
    action: str,
    body: dict | None,
    params: dict | None = None,
) -> JSONResponse:
    """Forward one orchestrator call to the accounting API.

    Status code and JSON body pass through untouched; upstream
    connection failures become a 502 JSON error.  ``params`` carries the
    browser's query string (e.g. ``entity_id`` — Contract F20) through to
    the upstream route untouched.
    """
    spec = _ORCHESTRATOR_ROUTES[action]
    url = f"{API_BASE_URL}{spec['path']}"
    try:
        # The message action runs the LLM classify (up to ~30s with the
        # prose retry) — it needs the long-read client; everything else
        # uses the shared 10s one (Contract F36).
        client = (
            _get_llm_upstream_client()
            if action == "message"
            else _get_upstream_client()
        )
        if spec["method"] == "GET":
            resp = await client.get(url, params=params)
        else:
            resp = await client.post(url, json=body, params=params)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


#: The chat message endpoint runs an LLM classify (and may run a tool), so
#: one authenticated session could otherwise drive an unbounded, billable
#: call stream (round-5 finding e4ca63e6).  The window is per session — the
#: hashed ``aa_session`` token, since one browser is one budget — with a
#: trusted-proxy-aware client-IP fallback when no session is present.  The
#: bucket map is hard-bounded so distinct sessions/addresses cannot grow it
#: without limit.  ``0`` disables the cap.
CHAT_RATE_LIMIT_REQUESTS = 30
CHAT_RATE_LIMIT_WINDOW_SECONDS = 60.0
CHAT_RATE_LIMIT_MAX_BUCKETS = 4096
_chat_rate_windows: "OrderedDict[str, deque[float]]" = OrderedDict()


def _chat_rate_settings() -> tuple[int, float]:
    """Read the limit at call time so a deployment (or a test) can set it."""
    try:
        limit = int(
            os.getenv("CHAT_RATE_LIMIT_REQUESTS", str(CHAT_RATE_LIMIT_REQUESTS))
        )
    except ValueError:
        limit = CHAT_RATE_LIMIT_REQUESTS
    try:
        window = float(
            os.getenv(
                "CHAT_RATE_LIMIT_WINDOW_SECONDS",
                str(CHAT_RATE_LIMIT_WINDOW_SECONDS),
            )
        )
    except ValueError:
        window = CHAT_RATE_LIMIT_WINDOW_SECONDS
    return max(limit, 0), max(window, 1.0)


def _chat_rate_key(request: Request) -> str:
    """One budget per session; the IP is only a fallback.

    Keying on the client address alone would collapse every user behind a
    reverse proxy into one bucket (the same defect as the API's login
    throttle), so the session token is preferred and merely fingerprinted.
    """
    token = _session_token_var.get() or request.cookies.get("aa_session", "")
    if token:
        return "session:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return "ip:" + (_sandbox_client_ip(request) or "unknown")


def _chat_rate_limited(request: Request) -> JSONResponse | None:
    """Record this message, or answer the clear 429 when the window is full."""
    limit, window = _chat_rate_settings()
    if limit <= 0:
        return None
    now = time.monotonic()
    key = _chat_rate_key(request)
    recent = _chat_rate_windows.get(key)
    if recent is None:
        while len(_chat_rate_windows) >= CHAT_RATE_LIMIT_MAX_BUCKETS:
            _chat_rate_windows.popitem(last=False)
        recent = deque()
        _chat_rate_windows[key] = recent
    else:
        _chat_rate_windows.move_to_end(key)
    while recent and now - recent[0] >= window:
        recent.popleft()
    if len(recent) >= limit:
        retry_after = max(1, int(window - (now - recent[0])))
        return JSONResponse(
            status_code=429,
            content={
                "status": "error",
                "type": "rate_limited",
                "message": "Too many chat messages; wait a moment and try again.",
                "retry_after": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )
    recent.append(now)
    return None


@app.post("/api/orchestrator/message")
async def orchestrator_message(data: dict, request: Request):
    """POST → /api/v1/orchestrator/message (LLM classify + construct preview).

    Rate-limited before the upstream call so a burst never reaches the
    billable LLM path.
    """
    limited = _chat_rate_limited(request)
    if limited is not None:
        return limited
    return await _forward_orchestrator("message", data)


#: The chat's document preview accepts 10MB of file (Contract F38); the
#: multipart framing around it is allowed for on top, exactly as the API's
#: own body guard does.
MAX_DOCUMENT_UPLOAD_BYTES = 10 * 1024 * 1024
MULTIPART_OVERHEAD_BYTES = 8 * 1024


def _too_large_upload(size: int) -> JSONResponse:
    """The 413 the API's body guard would answer, produced before buffering."""
    limit = MAX_DOCUMENT_UPLOAD_BYTES
    return JSONResponse(
        status_code=413,
        content={
            "type": "request_too_large",
            "detail": f"request body is {size} bytes; the limit is {limit} bytes",
            "limit_bytes": limit,
        },
    )


async def _read_document_body(request: Request) -> bytes | JSONResponse:
    """Buffer the multipart body under a hard cap (H8).

    ``await request.body()`` let a caller make this process hold an
    arbitrarily large upload before the API ever saw it.  The declared
    ``Content-Length`` is refused first (nothing is read), and a chunked or
    lying body is counted as it streams: the first chunk past the cap stops
    the read and answers 413, so the only bytes ever buffered are under the
    cap plus one chunk.
    """
    cap = MAX_DOCUMENT_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES

    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > cap:
                return _too_large_upload(int(declared))
        except ValueError:
            # A malformed length is not a reason to refuse a body the byte
            # counter below may still find legal.
            pass

    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > cap:
            return _too_large_upload(received)
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/orchestrator/document")
async def orchestrator_document(request: Request):
    """POST → /api/v1/orchestrator/document (multipart upload passthrough).

    Contract F38: the upload bytes pass through UNTOUCHED — the body is
    buffered and forwarded with the browser's own content-type header
    (multipart boundary included), so no form re-encoding can corrupt the
    file.  The browser's query string (entity_id — F20) passes through; the
    document classify is slow, so this uses the 65s LLM client, and an
    unreachable upstream is the usual 502 upstream_unreachable.  The body is
    buffered bytes, so the cold-boot retry transport stays safe.

    The buffer is bounded (H8): an oversized upload is a 413 before it is
    held, never an unbounded ``await request.body()``.
    """
    url = f"{API_BASE_URL}/api/v1/orchestrator/document"
    headers: dict[str, str] = {}
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = content_type
    body = await _read_document_body(request)
    if isinstance(body, JSONResponse):
        return body
    try:
        client = _get_llm_upstream_client()
        resp = await client.post(
            url, content=body, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


@app.post("/api/orchestrator/approve")
async def orchestrator_approve(data: dict, request: Request):
    """POST → /api/v1/orchestrator/approve (post the approved draft)."""
    return await _forward_orchestrator(
        "approve", data, params=dict(request.query_params)
    )


@app.post("/api/orchestrator/reject")
async def orchestrator_reject(data: dict, request: Request):
    """POST → /api/v1/orchestrator/reject (discard the draft)."""
    return await _forward_orchestrator(
        "reject", data, params=dict(request.query_params)
    )


@app.get("/api/orchestrator/pending")
async def orchestrator_pending(request: Request):
    """GET → /api/v1/orchestrator/pending (drafts awaiting approval)."""
    return await _forward_orchestrator(
        "pending", None, params=dict(request.query_params)
    )


# ---------------------------------------------------------------------------
# Entities forwarding (Contract F20/F23) — real pipeline only, NO mock fallback.
#
# GET /api/entities proxies to the accounting API's /api/v1/entities/ so the
# UI's entity switcher is fed by the real multi-entity list.  Contract F23:
# the trailing slash matters — the slash-less URL 307-redirects and the old
# proxy returned an empty body, which is why the dropdown never populated.
# Status and JSON pass through untouched; an unreachable upstream is 502.
# Reuses the same injectable _upstream_client test seam as the F7 routes.
# ---------------------------------------------------------------------------


@app.get("/api/entities/setup-options")
async def entity_setup_options():
    """GET → /api/v1/entities/setup-options (F63-3: public, no token).

    The Add Company form asks what the chosen jurisdiction offers before a
    company exists, so this forwards without the owner header — the upstream
    route is public for the same reason.

    Declared before /api/entities/{entity_id}-style paths would ever be
    added; FastAPI matches in declaration order and this literal wins.
    """
    url = f"{API_BASE_URL}/api/v1/entities/setup-options"
    try:
        client = _get_upstream_client()
        resp = await client.get(url)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/entities")
async def entities():
    """GET → /api/v1/entities/ (list accounting entities for the switcher)."""
    url = f"{API_BASE_URL}/api/v1/entities/"
    try:
        client = _get_upstream_client()
        resp = await client.get(url)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


@app.get("/api/entities/{entity_id}/tax-registrations")
async def entity_tax_registrations(entity_id: str):
    """GET → /api/v1/entities/{entity_id}/tax-registrations (F63-4).

    Feeds the invoice line's sales-tax jurisdiction <select>. The upstream
    route is guarded, so the browser's session token rides along — the owner
    service account is only the fallback the other admin-proxied entity
    calls already use.
    """
    url = f"{API_BASE_URL}/api/v1/entities/{entity_id}/tax-registrations"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


# ---------------------------------------------------------------------------
# Admin forwarding (Contract F27) — owner-token injection + proxies for
# entity creation/update, the contacts list and the users list.
# Real pipeline only, NO mock fallback.
#
# The owner logs in ONCE (lazy, cached — first admin-proxied request wins)
# with OWNER_EMAIL/OWNER_PASSWORD and the token rides as the Authorization
# header on every admin-proxied call.  A failed login logs a warning and
# degrades to EMPTY headers: the upstream answers 401 and the UI shows that
# message.  Contacts are unauthenticated upstream, so they forward WITHOUT a
# token; their list/read/update calls carry the selected company as
# ``?entity_id=`` (issue #6), and every proxy forwards the caller's query
# string untouched.  Status/JSON pass through untouched; an unreachable
# upstream is 502 upstream_unreachable.  Same injectable _upstream_client
# test seam as the F7 routes.
#
# SEC-F14: there is no default identity and no credential in this file.  This
# used to default to john@kolega.ai / TestAccounting123! in the source, which
# meant a deployment that forgot the variables logged in with a password every
# reader of the repository has — and the standard docker-compose passed
# neither variable, so that default WAS the deployment value.  Unset, or set to
# the retired default, the fallback is refused with an error rather than used.
# ---------------------------------------------------------------------------

#: The password this file used to carry as its default.  Kept only so the guard
#: can recognise and REFUSE it: a password printed in the source is a password
#: every reader of the source has.
_RETIRED_OWNER_PASSWORD = "TestAccounting123!"

#: Read once at import; empty string means "not configured".
OWNER_EMAIL = os.getenv("OWNER_EMAIL", "").strip()
OWNER_PASSWORD = os.getenv("OWNER_PASSWORD", "").strip()

_admin_token: str | None = None
_admin_login_tried: bool = False


def _owner_fallback_refusal(email: str, password: str) -> str | None:
    """Why the owner service-account fallback cannot be used, or None if it can.

    The fallback is optional — a deployment whose callers all hold sessions
    never needs it — but it must never run on a credential that ships in the
    source.  The message names the VARIABLE and never its value, so it can be
    logged verbatim.
    """
    if not email:
        return "OWNER_EMAIL is not set"
    if not password:
        return "OWNER_PASSWORD is not set"
    if password == _RETIRED_OWNER_PASSWORD:
        return (
            "OWNER_PASSWORD is the retired default published in this "
            "repository; set the owner's real password"
        )
    return None


async def _admin_login() -> str | None:
    """Log in with the owner credentials ONCE and cache the access token.

    The first call performs POST /api/v1/auth/login; every later call
    returns the cached token (or None).  A failed login logs a warning and
    returns None — no further attempts are made.  A refused fallback
    (unconfigured, or the retired default) logs an error at the one moment it
    matters — when a caller actually needs it — and makes no request at all.
    """
    global _admin_token, _admin_login_tried
    if _admin_token is not None or _admin_login_tried:
        return _admin_token
    _admin_login_tried = True
    refusal = _owner_fallback_refusal(OWNER_EMAIL, OWNER_PASSWORD)
    if refusal is not None:
        logger.error(
            "Owner service-account fallback refused (%s); admin-proxied "
            "routes will answer 401 for callers without a session",
            refusal,
        )
        return None
    try:
        client = _get_upstream_client()
        resp = await client.post(
            f"{API_BASE_URL}/api/v1/auth/login",
            json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD},
        )
        payload = resp.json()
    except httpx.HTTPError as exc:
        logger.warning("Owner login failed (upstream unreachable): %s", exc)
        return None
    except ValueError as exc:
        logger.warning("Owner login failed (non-JSON response): %s", exc)
        return None
    token = payload.get("access_token") if resp.status_code == 200 else None
    if not token:
        logger.warning(
            "Owner login failed (HTTP %s): %s", resp.status_code, payload
        )
        return None
    _admin_token = token
    return token


async def _admin_auth_headers() -> dict[str, str]:
    """Authorization for forwards: the caller's session, never a fallback.

    SEC-F14 removed the published owner credential; this removes the fallback
    shape itself. A request that reaches a proxy route without a session is a
    request the middleware already refused, so there is no legitimate
    "no cookie means a script" case on an HTTP-reachable route. Returning an
    empty mapping lets the API answer 401 rather than silently upgrading a
    caller to the deployment owner (Kolega finding 19).
    """
    return _session_auth_headers()


#: Anything that reads as an endpoint or host:port.  The client gets a reason,
#: never the deployment's topology.
_UPSTREAM_URLISH_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s'\"<>]+", re.I)
_UPSTREAM_HOST_RE = re.compile(
    r"\b(?:accounting-api|localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::\d+)?\b",
    re.I,
)
#: Any ``host:port``, whatever the deployment calls itself — not only the
#: shipped names above.  Requires a dotted/bracketed/single-label host with a
#: numeric port, so a reason such as ``connection refused`` survives.
_UPSTREAM_BARE_HOSTPORT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:"
    r"[A-Za-z0-9_.-]*[A-Za-z_][A-Za-z0-9_.-]*|"
    r"\d{1,3}(?:\.\d{1,3}){3}|"
    r"\[[0-9A-Fa-f:]+\]"
    r"):\d{1,5}(?![0-9])",
    re.I,
)
#: ``('[Errno 111] Connect call failed', ('172.18.0.5', 8000))`` — the
#: tuple-form host/port that httpx reports on some connection errors.
_UPSTREAM_TUPLE_RE = re.compile(r"\(\s*['\"][^'\"]+['\"]\s*,\s*\d{1,5}\s*\)")


def _safe_transport_detail(exc: Exception) -> str:
    """A bounded, URL-free summary of a transport failure.

    The exception text is useful ("connection refused") but httpx subclasses
    may embed the request URL; substituting every URL/host keeps the reason
    while never publishing where this process sends its traffic.
    """
    detail = " ".join(str(exc).split())[:300]
    detail = _UPSTREAM_URLISH_RE.sub("<upstream>", detail)
    detail = _UPSTREAM_HOST_RE.sub("<upstream>", detail)
    detail = _UPSTREAM_TUPLE_RE.sub("(<upstream>)", detail)
    detail = _UPSTREAM_BARE_HOSTPORT_RE.sub("<upstream>", detail)
    return detail or "transport failure"


def _admin_unreachable(exc: httpx.HTTPError) -> JSONResponse:
    """502 JSON for a transport failure reaching the accounting API.

    The full exception (including the internal base URL) is logged.  The
    browser receives the reason only when the base URL is the shipped
    default: any other base is deployment-specific (a host, a LAN address, a
    port) and the exception text may embed it verbatim, so the message is
    generic rather than scrubbed by a pattern that only knows the defaults.
    """
    logger.warning("Accounting API transport failure: %r", exc)
    if API_BASE_URL.rstrip("/") == API_BASE_URL_DEFAULT:
        message = (
            "The accounting service is unreachable: "
            f"{_safe_transport_detail(exc)}"
        )
    else:
        message = "The accounting service is unreachable."
    return JSONResponse(
        status_code=502,
        content={
            "status": "error",
            "type": "upstream_unreachable",
            "message": message,
        },
    )


def _admin_passthrough(resp: httpx.Response) -> JSONResponse:
    """Mirror the upstream status + JSON (non-JSON bodies become detail)."""
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


@app.post("/api/entities")
async def create_entity(data: dict, request: Request):
    """POST → /api/v1/entities/ (body + admin header; query string forwarded)."""
    if _sandbox_mode():
        # F2 — Add company is hidden in the sandbox, and refused if called.
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/entities/"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url, json=data, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.patch("/api/entities/{entity_id}")
async def update_entity(entity_id: str, data: dict):
    """PATCH → /api/v1/entities/{entity_id} (body + admin header)."""
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/entities/{entity_id}"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.patch(url, json=data, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.delete("/api/entities/{entity_id}")
async def delete_entity(entity_id: str):
    """DELETE → /api/v1/entities/{entity_id} (issue #9).

    Soft-deletes a company created by mistake. The upstream route is
    owner/admin only and refuses with 409 as soon as the company has any
    transaction; both status and JSON pass through untouched so the modal
    can show the exact reason.
    """
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/entities/{entity_id}"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.delete(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/contacts")
async def list_contacts(request: Request):
    """GET → /api/v1/contacts/ with the caller's session.

    ``?entity_id=`` is forwarded: the list is the SELECTED company's own
    contact book (issue #6). The API route is authenticated, so the session
    token must travel with the read.
    """
    url = f"{API_BASE_URL}/api/v1/contacts/"
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url,
            headers=_session_auth_headers(),
            params=dict(request.query_params),
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


def _contact_scope(request: Request, data: dict) -> dict[str, str]:
    """The selected company as a query parameter, not only a body field (H8).

    The page sends ``entity_id`` inside the JSON body, but the contacts API
    resolves its scope from ``?entity_id=`` / ``X-Entity-Id`` and IGNORES the
    body's copy.  Forwarding the same value as a query parameter is what
    actually scopes the write; a browser that only filled the body used to
    create the card in the wrong (or the legacy) book.
    """
    params = dict(request.query_params)
    entity_id = data.get("entity_id") if isinstance(data, dict) else None
    if entity_id and "entity_id" not in params:
        params["entity_id"] = str(entity_id)
    return params


@app.post("/api/contacts")
async def create_contact(request: Request, data: dict):
    """POST → /api/v1/contacts/ with the caller's session.

    The contacts API is mounted behind ``get_current_user``; forwarding no
    Authorization header made this proxy answer 401 for every browser. The
    selected company is forwarded BOTH ways: ``entity_id`` stays in the body
    (the page's payload) and is also sent as ``?entity_id=``, which is the
    only place the contacts API reads scope from (issue #6, H8).
    """
    url = f"{API_BASE_URL}/api/v1/contacts/"
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url,
            headers=_session_auth_headers(),
            params=_contact_scope(request, data),
            json=data,
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.patch("/api/contacts/{contact_id}")
async def patch_contact(contact_id: str, request: Request, data: dict):
    """PATCH → /api/v1/contacts/{contact_id} with the caller's session.

    ``?entity_id=`` is forwarded so the API refuses a card from another
    company (issue #6). The API route requires authentication, so the
    browser's token must travel with the write.
    """
    url = f"{API_BASE_URL}/api/v1/contacts/{contact_id}"
    try:
        client = _get_upstream_client()
        resp = await client.patch(
            url,
            headers=_session_auth_headers(),
            params=dict(request.query_params),
            json=data,
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/contacts/{contact_id}/merge")
async def merge_contact(contact_id: str, request: Request, data: dict):
    """POST → /api/v1/contacts/{contact_id}/merge (Contract F51).

    Forwards the CALLER's session token: merging two cards is owner/admin
    only and the API must refuse a bookkeeper rather than see the owner
    service account.  ``{contact_id}`` is the target; ``source_id`` is in
    the body.  ``?entity_id=`` scopes both cards to one company (issue #6);
    a body-only ``entity_id`` is promoted to that query parameter too (H8),
    because the API does not read scope from the body.  Nothing is deleted —
    the source is archived upstream.
    """
    url = f"{API_BASE_URL}/api/v1/contacts/{contact_id}/merge"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url,
            headers=headers,
            params=_contact_scope(request, data),
            json=data,
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


# ---------------------------------------------------------------------------
# Invoices (Contract F54, extended by F55/F56) — list, create a draft,
# preview the DR/CR, approve/reject, send, download the PDF.  Every route
# forwards with the CALLER's session token via _admin_auth_headers():
# approving posts to the ledger and sending issues the invoice, so the API
# must see the real person, never the owner service account.  JSON routes
# mirror status + body untouched (approve is 200 even when the body says
# pending_approval); the PDF route passes the upstream bytes, Content-Type
# and Content-Disposition through and keeps X-Invoice-PDF-Source
# (archived|rendered).  The collection path keeps its trailing slash:
# /api/v1/invoices 307-redirects to /invoices/, and a redirect to the
# private API host is unreachable from the browser.
# ---------------------------------------------------------------------------


@app.get("/vendor/html2canvas.min.js")
async def vendor_html2canvas():
    """F62: the screenshot renderer, served locally (no CDN at runtime).

    A bug reporter that depends on a third-party CDN is a reporter that fails
    exactly when the network is the thing that broke.
    """
    path = UI_DIR / "vendor" / "html2canvas.min.js"
    if not path.exists():
        return JSONResponse(
            status_code=404,
            content={"status": "error", "type": "vendor_missing"},
        )
    return FileResponse(
        path,
        media_type="application/javascript",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.post("/api/bug-reports")
async def create_bug_report(request: Request):
    """POST → /api/v1/bug-reports (F62).

    The body is read through a streaming byte counter, not FastAPI's
    ``dict`` parameter: a chunked request has no Content-Length, and the
    parser must never buffer an unbounded JSON body before the cap runs.
    The session token rides along, so the report is attributed to the account
    that filed it; the API triages and decides whether anything is published.
    """
    try:
        data = await _read_capped_json(request, _BUG_REPORT_MAX_BYTES)
    except _BugReportTooLarge:
        return JSONResponse(
            status_code=413,
            content={
                "status": "error",
                "type": "request_too_large",
                "message": "bug report is too large",
            },
        )
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "type": "invalid_json",
                "message": "bug report body is not valid JSON",
            },
        )
    if not isinstance(data, dict):
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "type": "invalid_bug_report",
                "message": "bug report body must be a JSON object",
            },
        )
    url = f"{API_BASE_URL}/api/v1/bug-reports"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(url, headers=headers, json=data)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/invoices")
async def list_invoices(request: Request):
    """GET → /api/v1/invoices/ (status/contact/date/entity + pagination pass through).

    ``?entity_id=`` is forwarded (issue #5): the list is the SELECTED
    company's invoice book, so a newly formed company starts empty.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/invoices/{invoice_id}")
async def get_invoice(invoice_id: str, request: Request):
    """GET → /api/v1/invoices/{id} (the aging drill-down's invoice read).

    The report pane may hold an invoice id outside the 50-row list cache;
    this read opens the selected company's invoice without widening every
    list query.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/invoices")
async def create_invoice(data: dict, request: Request):
    """POST → /api/v1/invoices/ (draft; line unit_price is INTEGER PENCE).

    F57: the entity the UI is switched to rides along — in the body
    (``entity_id``, as the page sends it) or as a query parameter — so the
    invoice is scoped where the user is working instead of being refused by
    a multi-entity book.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/"
    headers = await _admin_auth_headers()
    payload = dict(data or {})
    if not payload.get("entity_id"):
        entity_id = request.query_params.get("entity_id")
        if entity_id:
            payload["entity_id"] = entity_id
    try:
        client = _get_upstream_client()
        resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/transactions")
async def create_transaction(data: dict, request: Request):
    """POST → /api/v1/transactions/ (manual journal draft).

    The browser sends pence amounts and the entity it is switched to. The
    entity must go BOTH ways: ``X-Entity-Id`` is the selected-company context
    the API checks, and the ``entity_id`` QUERY is the scope argument the
    transaction service takes explicitly. Header only created a draft the
    scoped post could never find (404), so the query is forwarded too, never
    folded into the header.
    """
    url = f"{API_BASE_URL}/api/v1/transactions/"
    headers = await _admin_auth_headers()
    entity_id = request.query_params.get("entity_id") or request.headers.get(
        "x-entity-id"
    )
    if entity_id:
        headers["X-Entity-Id"] = entity_id
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url,
            headers=headers,
            params=dict(request.query_params),
            json=dict(data or {}),
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/transactions/{transaction_id}")
async def get_transaction(transaction_id: str, request: Request):
    """GET → /api/v1/transactions/{id} (read-only journal for AP drill-down)."""
    url = f"{API_BASE_URL}/api/v1/transactions/{transaction_id}"
    headers = await _admin_auth_headers()
    entity_id = request.query_params.get("entity_id") or request.headers.get(
        "x-entity-id"
    )
    if entity_id:
        headers["X-Entity-Id"] = entity_id
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/transactions/{transaction_id}/post")
async def post_transaction(transaction_id: str, request: Request):
    """POST → /api/v1/transactions/{id}/post (the approval gate may 409).

    The status and the typed detail pass through untouched: the journal
    modal needs the 409 ``approval_required`` to keep the saved draft and
    offer a retry after approval, instead of hiding the entry behind a 502.
    """
    url = f"{API_BASE_URL}/api/v1/transactions/{transaction_id}/post"
    headers = await _admin_auth_headers()
    entity_id = request.query_params.get("entity_id") or request.headers.get(
        "x-entity-id"
    )
    if entity_id:
        headers["X-Entity-Id"] = entity_id
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.patch("/api/invoices/{invoice_id}")
async def update_invoice(invoice_id: str, data: dict):
    """PATCH → /api/v1/invoices/{id} (F58: correct a draft in place).

    Only a draft with no journal entry is editable upstream; the typed 422
    ``invoice_not_editable`` (awaiting/holding an approval) and the 404 for
    an unknown invoice or contact pass through untouched, so the card can
    say why instead of guessing.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.patch(url, headers=headers, json=dict(data or {}))
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/invoices/{invoice_id}/preview")
async def preview_invoice(invoice_id: str):
    """GET → /api/v1/invoices/{id}/preview (F55).

    The DR/CR approving this invoice would post, built by the SAME service
    function the posting path calls, so the preview cannot drift from what
    posts. Read-only, but forwarded with the caller's token like the rest.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}/preview"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/invoices/{invoice_id}/approve")
async def approve_invoice(invoice_id: str):
    """POST → /api/v1/invoices/{id}/approve with the CALLER's token (F55).

    The response is 200 for BOTH outcomes: ``status: "posted"`` when the
    entry reached the ledger, and ``status: "pending_approval"`` when a
    second approver must grant the request first. The body's status is the
    contract — a client keying off 200 alone would offer download/send
    before anything posted.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}/approve"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/invoices/{invoice_id}/reject")
async def reject_invoice(invoice_id: str):
    """POST → /api/v1/invoices/{id}/reject (F55; 204, no body).

    A draft and its journal draft are discarded upstream. 204 has no JSON
    to mirror, so it is passed through as an empty response; every refusal
    (404, 422 ``invoice_already_posted``) keeps its status + JSON.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}/reject"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    if resp.status_code == 204:
        return Response(status_code=204)
    return _admin_passthrough(resp)


@app.post("/api/invoices/{invoice_id}/send")
async def send_invoice(invoice_id: str):
    """POST → /api/v1/invoices/{id}/send (approved Draft → Sent; F55: issue)."""
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}/send"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/invoices/{invoice_id}/pdf")
async def invoice_pdf(invoice_id: str):
    """GET → /api/v1/invoices/{id}/pdf (bytes + content headers pass through).

    A draft renders on demand (``rendered``); a sent invoice serves the
    archived copy (``archived``).  Non-200 replies are JSON (404 missing,
    422 seller identity incomplete) and pass through as such.
    """
    url = f"{API_BASE_URL}/api/v1/invoices/{invoice_id}/pdf"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    if resp.status_code != 200:
        return _admin_passthrough(resp)
    content_headers = {}
    source = resp.headers.get("x-invoice-pdf-source")
    if source:
        content_headers["X-Invoice-PDF-Source"] = source
    disposition = resp.headers.get("content-disposition")
    if disposition:
        content_headers["Content-Disposition"] = disposition
    return Response(
        content=resp.content,
        media_type=resp.headers.get("content-type", "application/pdf"),
        headers=content_headers,
    )


# ---------------------------------------------------------------------------
# Year end (Slice 7) — periods, close lifecycle, accounts pack and filing
# periods.  Every route forwards with the CALLER's session token (never the
# owner service account and never a token in the response): the API enforces
# owner/admin/accountant roles and returns the typed errors the UI renders.
# Status and JSON pass through untouched, including 409 approval_required,
# 409 close_blocked, 404 pack_not_built and 422 validation errors.  The
# sandbox is read-only here, exactly like the other administration writes:
# writes are refused locally and never reach the API.  Pack file bytes are
# streamed with the upstream Content-Type and Content-Disposition.
# ---------------------------------------------------------------------------


@app.get("/api/year-end/periods")
async def list_year_end_periods(request: Request):
    """GET → /api/v1/year-end/periods (query string forwarded, incl. entity_id)."""
    url = f"{API_BASE_URL}/api/v1/year-end/periods"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/year-end/periods")
async def open_year_end_period(data: dict, request: Request):
    """POST → /api/v1/year-end/periods (body: entity_id, year_ending)."""
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/year-end/periods"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url,
            headers=headers,
            params=dict(request.query_params),
            json=dict(data or {}),
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/year-end/periods/{close_id}/review")
async def review_year_end_period(close_id: str, request: Request):
    """POST → /api/v1/year-end/periods/{id}/review (checklist result)."""
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/year-end/periods/{close_id}/review"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/year-end/periods/{close_id}/close")
async def close_year_end_period(close_id: str, request: Request):
    """POST → /api/v1/year-end/periods/{id}/close.

    A dual-approval policy answers 409 ``detail.type == "approval_required"``
    with the request id; the UI keeps the dialog open and a second owner or
    admin calls this same route again to approve and close.
    """
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/year-end/periods/{close_id}/close"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/year-end/periods/{close_id}/reopen")
async def reopen_year_end_period(close_id: str, data: dict, request: Request):
    """POST → /api/v1/year-end/periods/{id}/reopen (body: reason)."""
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/year-end/periods/{close_id}/reopen"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url,
            headers=headers,
            params=dict(request.query_params),
            json=dict(data or {}),
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/year-end/periods/{close_id}/pack")
async def get_year_end_pack_metadata(close_id: str, request: Request):
    """GET → /api/v1/year-end/periods/{id}/pack (metadata; 404 pack_not_built)."""
    url = f"{API_BASE_URL}/api/v1/year-end/periods/{close_id}/pack"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/year-end/periods/{close_id}/pack/{filename}")
async def download_year_end_pack_file(close_id: str, filename: str):
    """GET → /api/v1/year-end/periods/{id}/pack/{filename} (bytes).

    A 200 streams the stored file with the upstream Content-Type and
    Content-Disposition; error statuses (404 pack_file_not_found, 403, 422)
    stay JSON and pass through untouched.  No upstream headers beyond the
    download framing are copied, so nothing sensitive can leak.
    """
    encoded = quote(filename, safe="")
    url = f"{API_BASE_URL}/api/v1/year-end/periods/{close_id}/pack/{encoded}"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    if resp.status_code != 200:
        return _admin_passthrough(resp)
    disposition = resp.headers.get("content-disposition")
    if not disposition:
        safe_name = filename.replace('"', "")
        disposition = f'attachment; filename="{safe_name}"'
    return Response(
        content=resp.content,
        media_type=resp.headers.get("content-type", "application/octet-stream"),
        headers={"Content-Disposition": disposition},
    )


@app.get("/api/entities/{entity_id}/filing-periods")
async def list_filing_periods(entity_id: str, request: Request):
    """GET → /api/v1/entities/{entity_id}/filing-periods."""
    url = f"{API_BASE_URL}/api/v1/entities/{entity_id}/filing-periods"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(
            url, headers=headers, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.post("/api/entities/{entity_id}/filing-periods")
async def create_filing_period(entity_id: str, data: dict, request: Request):
    """POST → /api/v1/entities/{entity_id}/filing-periods."""
    if _sandbox_mode():
        return _sandbox_read_only()
    url = f"{API_BASE_URL}/api/v1/entities/{entity_id}/filing-periods"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url,
            headers=headers,
            params=dict(request.query_params),
            json=dict(data or {}),
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.patch("/api/entities/{entity_id}/filing-periods/{filing_period_id}")
async def update_filing_period(
    entity_id: str, filing_period_id: str, data: dict, request: Request
):
    """PATCH → /api/v1/entities/{entity_id}/filing-periods/{id}."""
    if _sandbox_mode():
        return _sandbox_read_only()
    url = (
        f"{API_BASE_URL}/api/v1/entities/{entity_id}/filing-periods/"
        f"{filing_period_id}"
    )
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.patch(
            url,
            headers=headers,
            params=dict(request.query_params),
            json=dict(data or {}),
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


# ---------------------------------------------------------------------------
# Approval policy (the dual-approval switch and its threshold)
#
# The account's owner/admin decides it; the API enforces that. These routes
# forward with the session's own token, so the API sees the real caller and
# refuses a bookkeeper rather than upgrading them to the owner service account.
# ---------------------------------------------------------------------------


@app.post("/api/approvals/{approval_id}/approve")
async def approve_approval_request(approval_id: str, data: dict | None = None):
    """POST -> /api/v1/approvals/{id}/approve with the CALLER's token.

    The draft's "Approve" button posts an entry; posting above the threshold
    is refused until the *approval request* behind it is approved, and there
    was no control for that. This is it, forwarded as the signed-in user so
    the API's independence rules apply to the real person, not to the owner
    service account.
    """
    url = f"{API_BASE_URL}/api/v1/approvals/{approval_id}/approve"
    headers = await _admin_auth_headers()
    body = data or {}
    try:
        client = _get_upstream_client()
        resp = await client.post(url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/approval-settings")
async def get_approval_settings():
    """GET -> /api/v1/approval-settings/ (owner/admin only, upstream-enforced)."""
    url = f"{API_BASE_URL}/api/v1/approval-settings/"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.put("/api/approval-settings")
async def put_approval_settings(data: dict):
    """PUT -> /api/v1/approval-settings/ (body forwarded untouched)."""
    url = f"{API_BASE_URL}/api/v1/approval-settings/"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.put(url, headers=headers, json=data)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


@app.get("/api/users")
async def list_users():
    """GET → /api/v1/auth/users (admin header)."""
    url = f"{API_BASE_URL}/api/v1/auth/users"
    headers = await _admin_auth_headers()
    try:
        client = _get_upstream_client()
        resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    return _admin_passthrough(resp)


# ---------------------------------------------------------------------------
# Reports forwarding (Contract F10) — real pipeline only, NO mock fallback.
#
# GET /api/reports/formance/{report_type} proxies to the accounting API's
# /api/v1/reports/formance/{report_type} with query params passed through
# untouched.  If the upstream API is unreachable the response is 502 JSON.
# Reuses the same injectable _upstream_client test seam as the F7 routes.
# ---------------------------------------------------------------------------


@app.get("/api/reports/formance/{report_type}")
async def forward_formance_report(report_type: str, request: Request):
    """GET → /api/v1/reports/formance/{report_type} (query params pass through)."""
    url = f"{API_BASE_URL}/api/v1/reports/formance/{report_type}"
    try:
        client = _get_upstream_client()
        resp = await client.get(url, params=dict(request.query_params))
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


# ---------------------------------------------------------------------------
# Account drill-down forwarding (Contract F37) — real pipeline only.
#
# GET /api/accounts/{code}/transactions proxies to the accounting API's
# /api/v1/accounts/{code}/transactions with query params passed through
# untouched (entity_id, date_from, date_to, limit).  If the upstream API is
# unreachable the response is 502 JSON.  Uses the standard 10s client and
# the same injectable _upstream_client test seam as the F7 routes.
# ---------------------------------------------------------------------------


@app.get("/api/accounts/{code}/transactions")
async def forward_account_transactions(code: str, request: Request):
    """GET → /api/v1/accounts/{code}/transactions (query params pass through)."""
    url = f"{API_BASE_URL}/api/v1/accounts/{code}/transactions"
    try:
        client = _get_upstream_client()
        resp = await client.get(url, params=dict(request.query_params))
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


# ---------------------------------------------------------------------------
# Chart of Accounts CRUD forwarding (Contract F39) — real pipeline only.
#
# The report pane's Chart of Accounts report lets John add / rename / delete
# accounts; these proxies forward to the accounting API's CoA endpoints
# (/api/v1/coa/…).  Query params (incl. entity_id) and JSON bodies pass
# through untouched; the upstream status rides through so a 409 (account
# has transactions) and 422 (bad code/category) reach the UI.  An
# unreachable upstream is 502 JSON.  Same injectable _upstream_client test
# seam as the F7 routes.
# ---------------------------------------------------------------------------


@app.get("/api/accounts")
async def forward_accounts_list(request: Request):
    """GET → /api/v1/coa/ (query params pass through, incl. entity_id)."""
    url = f"{API_BASE_URL}/api/v1/coa/"
    try:
        client = _get_upstream_client()
        resp = await client.get(url, params=dict(request.query_params))
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


@app.post("/api/accounts")
async def forward_account_create(data: dict, request: Request):
    """POST → /api/v1/coa/ (JSON body; query params pass through)."""
    url = f"{API_BASE_URL}/api/v1/coa/"
    try:
        client = _get_upstream_client()
        resp = await client.post(
            url, json=data, params=dict(request.query_params)
        )
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


@app.patch("/api/accounts/{account_id}")
async def forward_account_update(account_id: str, data: dict):
    """PATCH → /api/v1/coa/{account_id} (JSON body; status passthrough)."""
    url = f"{API_BASE_URL}/api/v1/coa/{account_id}"
    try:
        client = _get_upstream_client()
        resp = await client.patch(url, json=data)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


@app.delete("/api/accounts/{account_id}")
async def forward_account_delete(account_id: str):
    """DELETE → /api/v1/coa/{account_id} (409 passes through to the UI)."""
    url = f"{API_BASE_URL}/api/v1/coa/{account_id}"
    try:
        client = _get_upstream_client()
        resp = await client.delete(url)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    try:
        payload = resp.json()
    except ValueError:
        payload = {"detail": resp.text}
    return JSONResponse(status_code=resp.status_code, content=payload)


# ---------------------------------------------------------------------------
# Books in plain English (Contract F23) — real pipeline only, NO mock fallback.
#
# GET /api/books?entity_id=<uuid> fetches the REAL Formance P&L and balance
# sheet for the entity, then asks the LLM (env LLM_API_URL / LLM_API_KEY /
# LLM_MODEL, same convention as the API — falling back to the runtime
# LLM_CONFIG) for a plain-English explanation.  Upstream or LLM failure is a
# 502 {status:"error", type:"upstream_unreachable"|"llm_error"} — there is
# no fabricated fallback data anywhere in this server.
#
# Every figure is narrated in the ENTITY's currency (F63-5): the entity list
# names the code, ``src.services.currency`` formats each amount, and the
# prompt states the code and symbol.  A books pane that assumed pounds is
# exactly what issue #11 reported ($50 read as £50.00), so a currency the
# API cannot name is a 502, never a silent GBP.
# ---------------------------------------------------------------------------


class _BooksLLMError(Exception):
    """The LLM explanation call failed (transport or response shape)."""


def _display_amount(amount, currency: str) -> str:
    """One report amount as money in the entity's currency.

    Integer minor units in, display string out (``-5000`` in a USD book is
    ``-$50.00``). An unreadable amount degrades to zero rather than crashing
    the pane. Formatting goes through ``src.services.currency`` — the ONE
    money formatter (F63-5) — so this pane cannot invent its own symbol table.
    """
    try:
        return format_money(int(amount), currency)
    except (ValueError, TypeError, ArithmeticError):
        return format_money(0, currency)


def _books_summary(pl: dict, bs: dict, currency: str) -> dict:
    """Deterministic summary of the two raw reports, in the entity's currency.

    The LLM NEVER does money math or currency selection: every amount it sees
    is already formatted in ``currency`` with two decimals, its symbol and its
    sign, so a USD company's books read ``$50.00`` and never ``£50.00``.
    """
    resolved = currency_for(currency)
    pl_r = pl.get("report", {}) if isinstance(pl, dict) else {}
    bs_r = bs.get("report", {}) if isinstance(bs, dict) else {}

    def pl_lines() -> list[dict]:
        out: list[dict] = []
        for sec, lines in (pl_r.get("sections") or {}).items():
            for line in lines or []:
                out.append({
                    "section": sec,
                    "name": line.get("name"),
                    "amount": _display_amount(line.get("amount", 0), currency),
                })
        return out

    def bs_lines() -> list[dict]:
        out: list[dict] = []
        for sec, lines in (bs_r.get("sections") or {}).items():
            for line in lines or []:
                out.append({
                    "section": sec,
                    "name": line.get("name"),
                    "code": line.get("code"),
                    "amount": _display_amount(line.get("amount", 0), currency),
                })
        return out

    totals = bs_r.get("totals") or {}
    pl_totals = pl_r.get("totals") or {}
    return {
        "currency": resolved.code,
        "currency_symbol": resolved.symbol,
        "period": pl_r.get("period"),
        "as_at": bs_r.get("as_at"),
        "profit_or_loss": _display_amount(pl_r.get("profit", 0), currency),
        "revenue_total": _display_amount(pl_totals.get("revenue", 0), currency),
        "expenses_total": _display_amount(
            pl_totals.get("expenses", pl_totals.get("direct_costs", 0)), currency
        ),
        "pl_lines": pl_lines(),
        "bs_lines": bs_lines(),
        "bs_totals": {k: _display_amount(v, currency) for k, v in totals.items()},
        "vat_net": _display_amount(bs_r.get("vat_net", 0), currency),
    }


async def _entity_currency(
    client: httpx.AsyncClient, entity_id: str
) -> str | None:
    """The entity's ISO currency code — the only thing an amount can mean.

    ``entities.currency`` is authoritative (F63-5: one currency per company,
    nothing converts), and the entity list already carries it. Asking is not
    optional: assuming pounds is exactly what made issue #11's $50 expense
    read £50.00. ``None`` means the API could not answer — the caller turns
    that into an upstream error rather than a fabricated GBP.
    """
    resp = await client.get(f"{API_BASE_URL}/api/v1/entities/")
    if resp.status_code != 200:
        return None
    try:
        entities = resp.json()
    except ValueError:
        return None
    if not isinstance(entities, list):
        return None
    wanted = entity_id.strip().lower()
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        if str(entity.get("id", "")).lower() != wanted:
            continue
        stored = entity.get("currency")
        if isinstance(stored, str) and stored.strip():
            return stored.strip()
        return None
    return None


async def _llm_explain_books(pl: dict, bs: dict, currency: str) -> str:
    """Ask the configured LLM to explain the entity's books in plain English.

    ``currency`` is the entity's own code (F63-5) — the prompt names it and
    every amount arrives pre-formatted in it, so the explanation cannot come
    back in a currency the company does not keep its books in (issue #11:
    a $50 expense was narrated as £50.00).

    LLM_CONFIG is initialized from env at import; the settings modal updates
    it at runtime, so the SAVED config wins here (Contract F33 — the old
    ``os.getenv(...) or LLM_CONFIG[...]`` precedence made saves ineffective
    whenever env vars were set, which is always, on deploy).
    """
    effective = _effective_llm_config()
    llm_url = effective["api_url"]
    llm_key = effective["api_key"] if llm_vault.key_source() != "katra-vault" else ""
    llm_model = effective["model"]

    resolved = currency_for(currency)
    # An unknown code's "symbol" IS the code plus a space (currency.py), so
    # strip it for the prose: "with its symbol (JPY)".
    symbol = resolved.symbol.strip() or resolved.code
    system_prompt = (
        "You explain the books of a small business in plain English for "
        "a non-accountant owner. Use ONLY the figures supplied — never "
        "invent numbers. IMPORTANT: every amount in the supplied summary is "
        f"ALREADY formatted in the company's currency ({resolved.code}), "
        f"with its symbol ({symbol}) and two decimals — copy each "
        "amount exactly as written, symbol and sign included; do not "
        "multiply, divide, convert, or re-symbol any figure, and never write "
        "an amount in a different currency. Keep it short: a 2-3 sentence "
        "summary, then 3-5 '- ' bullets with the key figures (**bold**), then "
        "one sentence of practical advice."
    )
    summary = _books_summary(pl, bs, currency)
    user_message = (
        f"Books summary (all amounts already formatted in {resolved.code}):\n"
        # ensure_ascii=False: the symbol and any accented account name reach
        # the model as themselves rather than as \uXXXX escapes.
        + json.dumps(summary, indent=2, ensure_ascii=False)
    )
    payload = {
        "model": llm_model,
        "temperature": 0,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
    }
    try:
        response = await llm_vault.post_chat(
            llm_url, payload, timeout=60.0, api_key=llm_key
        )
        response.raise_for_status()
        data = response.json()
        content = data["choices"][0]["message"]["content"]
        return str(content).strip()
    except (llm_vault.LLMTransportError, httpx.HTTPError) as exc:
        # The transport error names the provider URL (and with `llm_vault`
        # possibly the broker's); it belongs in the log, not in the page.
        logger.warning("LLM transport failure for /api/books: %r", exc)
        raise _BooksLLMError(
            "The language model is unreachable. Try again shortly."
        ) from exc
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("LLM returned an unusable answer: %r", exc)
        raise _BooksLLMError(
            "The language model returned an unusable answer."
        ) from exc


@app.get("/api/books")
async def books(entity_id: str = ""):
    """Explain the entity's REAL books in plain English (Contract F23).

    Fetches `/api/v1/reports/formance/pl` and
    `/api/v1/reports/formance/balance-sheet` for the entity from the
    accounting API, reads the entity's currency from the public entity list,
    then asks the LLM to explain them in that currency.  No mock fallback:
    upstream failure (including a currency the API cannot name) → 502
    upstream_unreachable, LLM failure → 502 llm_error.
    """
    entity_id = (entity_id or "").strip()
    if not entity_id:
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "type": "missing_entity_id",
                "message": "entity_id query parameter is required",
            },
        )

    params = {"entity_id": entity_id}
    pl_url = f"{API_BASE_URL}/api/v1/reports/formance/pl"
    bs_url = f"{API_BASE_URL}/api/v1/reports/formance/balance-sheet"
    try:
        client = _get_upstream_client()
        pl_resp = await client.get(pl_url, params=params)
        bs_resp = await client.get(bs_url, params=params)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    if pl_resp.status_code != 200 or bs_resp.status_code != 200:
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "upstream_unreachable",
                "message": (
                    "Accounting API reports failed: "
                    f"pl={pl_resp.status_code}, balance_sheet={bs_resp.status_code}"
                ),
            },
        )
    try:
        pl = pl_resp.json()
        bs = bs_resp.json()
    except ValueError:
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "upstream_unreachable",
                "message": "Accounting API returned non-JSON reports",
            },
        )

    # The entity's own currency — never an assumed GBP (issue #11). Read
    # after the reports so an unknown entity still fails the way it did;
    # a valid, reportable entity always has a currency (NOT NULL, GBP
    # default), so an answer of None is an upstream fault, not a fact.
    try:
        currency = await _entity_currency(client, entity_id)
    except httpx.HTTPError as exc:
        return _admin_unreachable(exc)
    if currency is None:
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "upstream_unreachable",
                "message": (
                    "Accounting API did not report a currency for entity "
                    f"{entity_id}"
                ),
            },
        )

    try:
        markdown = await _llm_explain_books(pl, bs, currency)
    except _BooksLLMError as exc:
        return JSONResponse(
            status_code=502,
            content={"status": "error", "type": "llm_error", "message": str(exc)},
        )
    except Exception as exc:  # noqa: BLE001 — never leak a traceback to the UI
        logger.warning("LLM explanation failed: %r", exc, exc_info=True)
        return JSONResponse(
            status_code=502,
            content={
                "status": "error",
                "type": "llm_error",
                "message": "The explanation could not be generated.",
            },
        )

    return {
        "status": "ok",
        "markdown": markdown,
        "sources": {
            "pl": f"{pl_url}?entity_id={entity_id}",
            "balance_sheet": f"{bs_url}?entity_id={entity_id}",
        },
    }


# ---------------------------------------------------------------------------
# Server launcher
# ---------------------------------------------------------------------------

def start_server(host: str = "0.0.0.0", port: int = 3000):
    """Start the uvicorn server. index.html must sit next to server.py."""
    ui_path = UI_DIR / "index.html"
    if not ui_path.exists():
        raise FileNotFoundError(
            f"{ui_path} missing — deploy chat-ui/index.html alongside server.py"
        )

    print(f"🚀 Agentic Accounting Chat UI starting at http://{host}:{port}")
    print("Press Ctrl+C to stop.")

    uvicorn.run(
        "server:app",
        host=host,
        port=port,
        log_level="warning",
    )


if __name__ == "__main__":
    start_server()
