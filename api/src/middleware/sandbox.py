"""Contract F2 — the API half of the live-sandbox guard.

A normal self-hosted install never reaches any of this: the middleware is
registered on every install but answers only when ``SANDBOX_MODE=1``. When it
does, it refuses the small set of writes that would let a visitor administer
the deployment or trigger an external side effect, and answers the same
sentence the UI shows:

    403 {"detail": "This action is disabled in the live sandbox."}

Everything else — invoices, bills, journals, reconciliations, bank imports,
VAT summaries, reports, chat, documents, contacts, approvals and the bug
reporter — stays available.

Reads are never refused here. The contract's ``*`` rows (MTD, open banking,
auth user writes) mean "every write on this prefix"; a GET cannot administer
the deployment and is what the demo exists to show. That also keeps
``GET /api/v1/entities/setup-options`` and the per-entity read routes
untouched.

Patterns are anchored and matched against the raw request path (no query
string), so ``/api/v1/entities/setup-options`` cannot be mistaken for
``/api/v1/entities/{id}`` and a prefix such as ``/api/v1/mtdx`` cannot be
mistaken for ``/api/v1/mtd``.
"""

from __future__ import annotations

import hmac
import os
import re
from typing import Pattern

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

#: The one sentence the contract fixes for every refusal.
SANDBOX_DISABLED_DETAIL = "This action is disabled in the live sandbox."

#: Writes. GET/HEAD/OPTIONS are deliberately absent: reads are never blocked.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: (allowed methods, anchored path pattern). A match refuses the request.
_BLOCKED: tuple[tuple[frozenset[str], Pattern[str]], ...] = (
    # Company creation and administration. ``/?`` accepts the declared route
    # (with slash) and the bare form chat-ui forwards.
    (frozenset({"POST"}), re.compile(r"^/api/v1/entities/?$")),
    (frozenset({"PATCH", "DELETE"}), re.compile(r"^/api/v1/entities/[^/]+/?$")),
    (frozenset({"POST"}), re.compile(r"^/api/v1/entities/[^/]+/setup/?$")),
    # Auth: a visitor must not mint users. /login stays available (chat-ui
    # closes it itself in sandbox mode).
    (frozenset(_WRITE_METHODS), re.compile(r"^/api/v1/auth/(?:register|signup)/?$")),
    (frozenset(_WRITE_METHODS), re.compile(r"^/api/v1/auth/users(?:/.*)?$")),
    # Approval policy is admin-only and global.
    (frozenset({"PUT"}), re.compile(r"^/api/v1/approval-settings/?$")),
    # MTD filings reach HMRC — no external side effects in the sandbox.
    (frozenset(_WRITE_METHODS), re.compile(r"^/api/v1/mtd(?:/.*)?$")),
    # Open banking: connecting or syncing a real bank feed is external.
    # The contract names the logical prefix; the routes are mounted at
    # /api/v1/bank/feeds (src/routes/open_banking.py), so both are guarded.
    (frozenset(_WRITE_METHODS), re.compile(r"^/api/v1/open-banking(?:/.*)?$")),
    (frozenset(_WRITE_METHODS), re.compile(r"^/api/v1/bank/feeds(?:/.*)?$")),
    # Recurring schedules outlive the demo and could fire after it.
    (frozenset({"POST", "PATCH", "DELETE"}), re.compile(r"^/api/v1/recurring(?:/.*)?$")),
    # Outbound invoice email.
    (frozenset({"POST"}), re.compile(r"^/api/v1/invoices/[^/]+/send/?$")),
    # Global LLM credentials and hot-reloading the tool surface.
    (frozenset({"POST"}), re.compile(r"^/api/v1/chat/llm-config/?$")),
    (frozenset({"POST"}), re.compile(r"^/api/v1/skills/reload/?$")),
)


def sandbox_mode() -> bool:
    """True only for the exact value ``SANDBOX_MODE=1``."""
    return os.getenv("SANDBOX_MODE", "0").strip() == "1"


def is_blocked(method: str, path: str) -> bool:
    """Whether the sandbox guard refuses this method/path combination.

    Pure: it reads no environment and no request. The caller decides whether
    the deployment is a sandbox at all.
    """
    verb = method.upper()
    if verb not in _WRITE_METHODS:
        return False
    return any(
        verb in methods and pattern.match(path) is not None
        for methods, pattern in _BLOCKED
    )


#: The only blocked writes the nightly seed needs: create the owner,
#: create the three demo companies, and run each company's setup.  The
#: bypass used to exempt EVERY blocked write, so one shared header turned
#: into a general admin door (round-5 finding 4d9bfb21).
_SEED_OPERATIONS: tuple[tuple[frozenset[str], Pattern[str]], ...] = (
    (frozenset({"POST"}), re.compile(r"^/api/v1/auth/register/?$")),
    (frozenset({"POST"}), re.compile(r"^/api/v1/entities/?$")),
    (frozenset({"POST"}), re.compile(r"^/api/v1/entities/[^/]+/setup/?$")),
)

#: Values that are configuration samples, not secrets.  A deployment that
#: copied ``.env.sandbox.example`` without replacing one must fail closed
#: rather than accept a publicly known bypass secret.
_WEAK_SEED_SECRETS = frozenset(
    {"changeme", "change-me", "default", "password", "secret", "replace_me"}
)


def is_seed_operation(method: str, path: str) -> bool:
    """Whether this request is one the seed script legitimately performs.

    Pure, like :func:`is_blocked`.  The bypass is scoped to this set so the
    header can never re-enable company deletion, MTD filing, outbound mail or
    any other write the sandbox contract forbids.
    """
    verb = method.upper()
    return any(
        verb in methods and pattern.match(path) is not None
        for methods, pattern in _SEED_OPERATIONS
    )


def seed_secret() -> str:
    """The configured seed bypass secret, or ``""`` when it is unusable.

    ``SANDBOX_SEED_SECRET`` is the dedicated name; ``SANDBOX_REDEEM_SECRET``
    remains a fallback because the deployed seed script and chat-ui already
    use it.  Unset, blank, sample (``REPLACE_ME…``) and obviously weak values
    all return ``""`` — the middleware then refuses every blocked write,
    which is the fail-closed direction.
    """
    dedicated = (os.getenv("SANDBOX_SEED_SECRET") or "").strip()
    configured = dedicated or (os.getenv("SANDBOX_REDEEM_SECRET") or "").strip()
    if not configured:
        return ""
    lowered = configured.lower()
    if lowered in _WEAK_SEED_SECRETS or lowered.startswith("replace_me"):
        return ""
    return configured


def _seed_bypass(request: Request) -> bool:
    """The nightly seed runs inside the sandbox and must create the companies.

    It presents a service secret only the host-side seed script knows, and
    only for :data:`_SEED_OPERATIONS`.  A browser cannot set this header:
    chat-ui never forwards arbitrary request headers to the API.  The check
    is constant-time, and every failure mode (unset secret, sample secret,
    wrong secret, non-seed path) returns False.
    """
    expected = seed_secret()
    provided = (request.headers.get("x-sandbox-seed-secret") or "").strip()
    if not expected or not provided:
        return False
    if not is_seed_operation(request.method, request.url.path):
        return False
    try:
        return hmac.compare_digest(expected, provided)
    except TypeError:
        return False


class SandboxGuardMiddleware(BaseHTTPMiddleware):
    """Answer 403 for the blocked writes while ``SANDBOX_MODE=1``."""

    async def dispatch(self, request: Request, call_next):
        if (
            sandbox_mode()
            and not _seed_bypass(request)
            and is_blocked(request.method, request.url.path)
        ):
            return JSONResponse(
                status_code=403, content={"detail": SANDBOX_DISABLED_DETAIL}
            )
        return await call_next(request)
