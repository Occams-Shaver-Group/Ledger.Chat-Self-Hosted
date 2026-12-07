"""Module-level authorisation for business routes (H12).

``MODULE_PERMISSIONS`` in :mod:`src.middleware.auth` reserves module writes to
particular roles, but only the two LLM-config routes ever consulted it: every
other business router was mounted with authentication alone, so a ``viewer``
could POST a transaction, journal or bank import that the matrix reserves for
``accountant`` or ``bookkeeper``.

This middleware maps a request's path prefix and HTTP method onto that same
matrix — ``GET``/``HEAD``/``OPTIONS`` are reads, every other method is a write
— and answers 403 when the caller's role is not allowed. Keeping the mapping
here, in one place, is what stops the next router from being mounted without
its permission check.

Authentication is *not* this layer's job. A missing or unusable bearer token
steps aside: the route's own ``get_current_user`` dependency still answers
401, and a request that was never authenticated must not be turned into a 403
(which would say "you are known and refused"). The user is resolved from the
database, not from the token's ``role`` claim, so a demotion takes effect on
the next request rather than on the next login.

``PERMISSION_MODE`` is honoured: ``log`` records the denial and lets the
request through, ``off`` skips the check, and ``enforce`` (the default)
refuses it — the same switch the tool executor reads.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

from src.middleware.auth import check_module_permission
from src.middleware.permissions import permission_mode, record_would_be_denial
from src.services.auth_service import decode_access_token

#: Methods that never change state. Everything else is a write.
SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class ModuleRule:
    """One path prefix and the ``MODULE_PERMISSIONS`` key that owns it."""

    prefix: str
    module: str


#: Every prefix that can create or post a financial record maps onto the
#: module the matrix already reserves the verb for. ``/api/v1/bank`` also
#: owns ``/api/v1/bank/rules`` and the ``/api/v1/bank/feeds`` open-banking
#: routes; ``/api/v1/transactions`` also mounts ``/api/v1/accounts``.
#:
#: Kolega H12 — the chat's posting paths were the gap: ``orchestrator``
#: drafts (and approves) ledger entries and ``bills`` settles a posted bill
#: with a payment journal, so both are transactions writes. Approvals,
#: recurring runs, FX revaluations, tools and the ledger outbox post or
#: release money too, and a migration import writes a whole opening book.
MODULE_ROUTES: tuple[ModuleRule, ...] = (
    ModuleRule("/api/v1/transactions", "transactions"),
    ModuleRule("/api/v1/accounts", "coa"),
    ModuleRule("/api/v1/bank", "bank"),
    ModuleRule("/api/v1/invoices", "invoices"),
    ModuleRule("/api/v1/coa", "coa"),
    ModuleRule("/api/v1/vat", "vat"),
    # H12 — filing a VAT return with HMRC is a financial write even though it
    # creates no journal; the vat write is reserved to ``accountant`` and the
    # prefix was absent here, so a viewer could reach the submission.
    ModuleRule("/api/v1/mtd", "vat"),
    ModuleRule("/api/v1/reports", "reports"),
    ModuleRule("/api/v1/contacts", "contacts"),
    # H8/H12 — receipts and archived invoice copies are the evidence behind
    # the books. Upload/extract/confirm are writes; listing and reading keep
    # the viewer read the other business modules grant.
    ModuleRule("/api/v1/documents", "documents"),
    # Reloading the skill registry swaps the tool surface every chat request
    # is offered: an administrative action, never a bookkeeping one.
    ModuleRule("/api/v1/skills/reload", "admin"),
    ModuleRule("/api/v1/orchestrator", "transactions"),
    ModuleRule("/api/v1/bills", "transactions"),
    # Approvals and the tool executor are deliberately NOT here: their writes
    # are decided per request (a level-1 approver may be a bookkeeper; a tool
    # is checked against its own module), and both already enforce that
    # before touching a record.  Gating the whole prefix would lock out the
    # very roles those checks admit.
    ModuleRule("/api/v1/approval-settings", "admin"),
    ModuleRule("/api/v1/recurring", "invoices"),
    ModuleRule("/api/v1/fx", "transactions"),
    ModuleRule("/api/v1/reconciliation", "reconciliation"),
    ModuleRule("/api/v1/tax", "vat"),
    ModuleRule("/api/v1/ledger-outbox", "transactions"),
    ModuleRule("/api/v1/migration", "admin"),
)


def resolve_rule(path: str, method: str) -> tuple[str, str] | None:
    """Return ``(module, action)`` for a request, or None when ungated.

    The match is anchored at a path boundary, not a bare ``startswith``: a
    future ``/api/v1/transactions-archive`` must not inherit the
    transactions rule, and ``/api/v1/bank/...`` must.
    """
    normalized = path.rstrip("/") or "/"
    for rule in MODULE_ROUTES:
        if normalized == rule.prefix or normalized.startswith(rule.prefix + "/"):
            action = "read" if method.upper() in SAFE_METHODS else "write"
            return rule.module, action
    return None


def _bearer_token(request: Request) -> str | None:
    """Return the bearer token, or None when the header is absent/malformed."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def _load_user(request: Request):
    """Resolve the caller from the token, or None when it is not usable.

    ``None`` is not a denial: it means this layer has no identity to judge
    and the route's own authentication dependency should answer. The row is
    read from the database on every request so a role change is enforced
    immediately; the JWT's ``role`` claim is only the role at login time.
    """
    token = _bearer_token(request)
    if token is None:
        return None

    payload = decode_access_token(token)
    if payload is None:
        return None

    try:
        user_id = uuid.UUID(str(payload.get("sub")))
    except (TypeError, ValueError):
        return None

    from src.config.database import get_session_factory
    from src.models.user import User

    async with get_session_factory()() as session:
        user = await session.get(User, user_id)

    if user is None or not user.is_active:
        return None
    return user


class ModulePermissionMiddleware(BaseHTTPMiddleware):
    """Refuse a role the module matrix does not allow, before routing."""

    async def dispatch(
        self,
        request: Request,
        call_next: RequestResponseEndpoint,
    ) -> Response:
        rule = resolve_rule(request.url.path, request.method)
        if rule is None:
            return await call_next(request)

        mode = permission_mode()
        if mode == "off":
            return await call_next(request)

        module, action = rule
        user = await _load_user(request)
        if user is None:
            return await call_next(request)

        if check_module_permission(user.role, module, action):
            return await call_next(request)

        if mode == "log":
            record_would_be_denial(
                module=module,
                access=action,
                role=user.role,
                path=request.url.path,
            )
            return await call_next(request)

        return JSONResponse(
            status_code=403,
            content={
                "detail": f"Insufficient permissions for {action} on {module}"
            },
        )
