"""Tool Executor — maps skill IDs from the registry to actual async service method
calls.  This is the bridge between LLM-selected tools and the real accounting
infrastructure.  No simulation — every call hits the database.
"""

from __future__ import annotations

import contextvars
import logging
import re
import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from src.services.instrument import log_event

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Display currency for one request (F63-5)
# ---------------------------------------------------------------------------
# Chat and MCP answers are the company's books on screen, so their money must
# print in the company's currency.  ``ToolExecutor.execute`` resolves the single
# active entity ONCE per request (the same lookup the invoice path makes) and
# points this context at its currency; every money cell below goes through
# ``_money`` so a USD deployment never reads "£".  No entity, an ambiguous
# deployment, or a code that cannot be read is GBP, exactly as before.
_DISPLAY_CURRENCY: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tool_display_currency", default="GBP"
)

# The tax word for the same request (issue #17). A chat answer is the
# company's books on screen, so a table header that says VAT must say Sales
# tax for a US book — the same rule the invoice PDF follows.
_DISPLAY_TAX_LABELS: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "tool_display_tax_labels", default=None
)


async def _request_display(db: AsyncSession) -> tuple[str, dict[str, str]]:
    """The active entity's ``(currency, tax_labels)`` for one request.

    Display only: a lookup that cannot answer must never turn a working tool
    call into an error, so anything unexpected lands on the legacy GBP/VAT
    pair, exactly as before.
    """
    from src.services.entity_service import get_active_entity
    from src.services.report_presentation import tax_labels_for

    try:
        entity = await get_active_entity(db)
    except Exception:  # noqa: BLE001 — ambiguous or unreadable: legacy
        entity = None
    stored = getattr(entity, "currency", None)
    currency = stored if isinstance(stored, str) and stored.strip() else "GBP"
    return currency, tax_labels_for(
        getattr(entity, "jurisdiction", None),
        getattr(entity, "tax_system", None),
    )


def _tax_labels() -> dict[str, str]:
    """The request's tax words (legacy VAT when the context set none)."""
    from src.services.report_presentation import DEFAULT_TAX_SYSTEM, TAX_LABELS

    labels = _DISPLAY_TAX_LABELS.get()
    return labels if labels else TAX_LABELS[DEFAULT_TAX_SYSTEM]


async def _active_entity_scope(
    db: AsyncSession,
) -> tuple[uuid.UUID | None, str]:
    """(entity_id, currency) for a money tool's entry.

    The single active entity's book is the one these tools write to, so the
    row it creates is stamped with that entity and its currency instead of
    an unscoped GBP row. None (legacy mode), an ambiguous deployment, or an
    unreadable lookup keeps the old unscoped GBP entry: a failed look-up
    must never turn a working tool call into an error.
    """
    from src.services.entity_service import get_active_entity

    try:
        entity = await get_active_entity(db)
    except Exception:  # noqa: BLE001 — ambiguous or unreadable: legacy
        return None, "GBP"
    if entity is None:
        return None, "GBP"
    raw_id = getattr(entity, "id", None)
    stored = getattr(entity, "currency", None)
    return (
        raw_id if isinstance(raw_id, uuid.UUID) else None,
        stored if isinstance(stored, str) and stored.strip() else "GBP",
    )


def _money(pence: Any) -> str:
    """Format pence in the request's display currency."""
    from src.services.formatting import format_pence

    return format_pence(pence, currency=_DISPLAY_CURRENCY.get())


def _symbol() -> str:
    """The request's display symbol (for column headers)."""
    from src.services.currency import symbol_for

    return symbol_for(_DISPLAY_CURRENCY.get())


# ---------------------------------------------------------------------------
# What a failed tool may say to the client
# ---------------------------------------------------------------------------
# A driver error keeps its DSN in the message ("connection to server at
# 'db' …, password authentication failed for user …", a full
# postgresql://user:secret@host/db URL), and a library ValueError keeps
# whatever it was parsing. Both used to travel to the chat socket and the REST
# answer verbatim, so a failed connection handed the client the database
# credentials. The detail belongs in the log; the client gets one sentence.
_GENERIC_TOOL_FAILURE = (
    "The tool could not complete because of an internal error. "
    "The details were written to the server log."
)

#: Credential-shaped fragments that may survive inside an otherwise
#: user-facing refusal (a service error that wraps a lower-level one).
_CREDENTIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:secret@host — a connection string's userinfo.
    (
        re.compile(r"(?i)([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@"),
        r"\1\2:<redacted>@",
    ),
    # password=…, api_key: …, access_token=…
    (
        re.compile(
            r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token"
            r"|private[_-]?key|token)\b(\s*[=:]\s*)[^\s\"',;]+"
        ),
        r"\1\2<redacted>",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer <redacted>"),
)


class ToolExecutorError(Exception):
    """A tool execution failed at the service layer."""


def redact_internal_detail(text: str) -> str:
    """Strip credential-shaped fragments from text that may reach a client."""
    for pattern, replacement in _CREDENTIAL_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def client_error_message(exc: BaseException) -> str:
    """What a chat/MCP client may be told about a failed tool call.

    Two kinds of failure reach :meth:`ToolExecutor.execute`'s handler:

    * a **product refusal** — ``ToolExecutorError``, or any error class the
      service layer defines in ``src.services``.  These messages are written
      for the person using the app ("no counterparty given", "multiple active
      entities"), so they are kept — with any credential-shaped fragment
      redacted, because a service may wrap a lower-level message.
    * an **internal failure** — a SQLAlchemy/asyncpg/httpx/builtin error.  Its
      text is an implementation detail and may contain a DSN or a secret, so
      the client gets one generic sentence instead.

    The caller logs ``exc`` with its traceback; nothing here is a substitute
    for that.
    """
    module = type(exc).__module__ or ""
    if module.startswith("src."):
        message = redact_internal_detail(str(exc)).strip()
        if message:
            return message
    return _GENERIC_TOOL_FAILURE


async def _scoped_entity(
    db: AsyncSession,
    params: dict | None = None,
) -> uuid.UUID | None:
    """The book a scoped tool reads or writes; ambiguity is a refusal.

    ``_active_entity_scope`` collapses "no active entity" and "several
    active entities" to ``None``, which is correct for a display lookup but
    wrong for a read/write scope: on a multi-company deployment it would
    serve the caller the global, unscoped result — one company's book mixed
    with another's. An explicit ``entity_id`` wins (and must name an ACTIVE
    entity); otherwise exactly one active entity resolves; zero keeps the
    legacy unscoped behaviour; more than one refuses instead of guessing.
    """
    from src.services.entity_service import (
        AmbiguousEntityError,
        EntityNotFoundError,
        require_active_entity,
        resolve_entity_scope,
    )

    explicit = (params or {}).get("entity_id")
    if explicit:
        try:
            parsed = uuid.UUID(str(explicit))
        except (TypeError, ValueError) as exc:
            raise ToolExecutorError("entity_id must be a UUID") from exc
        try:
            await require_active_entity(db, parsed)
        except EntityNotFoundError as exc:
            raise ToolExecutorError(exc.message) from exc
        return parsed
    try:
        return await resolve_entity_scope(db)
    except AmbiguousEntityError as exc:
        raise ToolExecutorError(exc.message) from exc


# ---------------------------------------------------------------------------
# SEC-F5 — what a tool REQUIRES, decided at the sink.
#
# The chat WebSocket authorises its connection once (``chat:read`` → viewer)
# and then this executor runs whatever the model names; the REST tool route
# runs the SAME executor behind ``tools:write`` (accountant). Two doors, one
# room, different locks — so a viewer reached posting tools through chat that
# the REST route refuses.
#
# The set below is the READ half. Everything else — including every tool added
# later — requires ``tools:write``, so the default is CLOSED: a new tool is
# gated until someone declares it read-only, and forgetting to classify
# something cannot open a write.
#
# A tool belongs here only if its handler cannot change stored state. Reads
# are checked against ``tools:read`` (viewer), which is what the socket
# already required, so a viewer's chat keeps working for questions.
# ---------------------------------------------------------------------------
_READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "memory.search",
        # Chart of accounts — reading the list and one account's detail.
        "coa.list",
        "coa.detail",
        # Ledger reads.
        "gl.list_transactions",
        "gl.transaction_detail",
        # Contacts.
        "contact.list",
        "contact.detail",
        # Bank reads (importing or categorising is a write, below).
        "bank.list_accounts",
        "bank.transactions",
        # Reconciliation reads: starting or matching is a write.
        "recon.status",
        "recon.report",
        # Invoice reads; sending, paying and crediting are writes.
        "invoice.list",
        "invoice.overdue",
        # VAT reads. ``vat.preview_return`` is NOT here: the handler stores
        # the return ("Calculate (and store)").
        "vat.transaction_detail",
        "vat.audit_trail",
        # Reports: running one computes and returns, it persists nothing.
        "report.run",
        "report.list",
        "report.trial_balance",
        # Mode A: capabilities/validate/verify compute without writing;
        # staging, committing and rolling back are writes.
        "migration.capabilities",
        "migration.validate",
        "migration.verify",
    }
)


def tool_access(skill_id: str) -> str:
    """``read`` or ``write`` for a tool; unknown tools are writes (SEC-F5)."""
    return "read" if skill_id in _READ_ONLY_TOOLS else "write"


#: Tools that are ADMINISTRATIVE acts, not bookkeeping (M23).
#:
#: Creating a scheduled report is a standing order to mail P&L or
#: balance-sheet data to an address of the caller's choosing. ``tools:write``
#: is held by accountants and the ``reports`` module grants write to every
#: authenticated role, so neither matrix says who may do it. The owner/admin
#: pair does — and this check is an authorisation boundary, so it runs
#: regardless of ``PERMISSION_MODE`` (that switch governs the module matrix,
#: not "may this role perform this act at all").
_ADMIN_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "report.schedule",
        # A cutover is an administrative act, not bookkeeping: staging,
        # committing or rolling back a migration batch replaces (or unwinds)
        # a company's opening balances. ``tools:write`` is held by
        # accountants, so without this the chat path let an accountant do it.
        "migration.stage_bundle",
        "migration.approve",
        "migration.commit",
        "migration.rollback",
        # Settling a migrated opening item posts a receipt/payment against
        # opening balances; the REST route already requires owner/admin, so
        # the chat/MCP door must hold the same lock.
        "migration.settle_opening_item",
    }
)
_ADMIN_ROLES: frozenset[str] = frozenset({"owner", "admin"})


# Tools whose handler takes the authenticated user as a third argument.
# Everything that moves money is in here: the handler can then apply the
# posting gate and attribute the draft (review finding 20). ``memory.search``
# is here because its results are per-user memory: the handler must be told
# WHOSE memory to read, or it cannot scope the query at all.
_USER_AWARE: set[str] = {
    "gl.record_expense",
    "gl.record_income",
    "gl.record_transfer",
    "gl.journal_entry",
    # A reversal is a new posting; it needs the actor for the same approval
    # gate every other posting passes.
    "gl.undo_transaction",
    "recon.create_and_match",
    "migration.commit",
    "migration.approve",
    "migration.rollback",
    # Settling an opening item posts a receipt/payment and records the
    # authenticated caller on the settlement.
    "migration.settle_opening_item",
    "memory.search",
}

#: Reads that are still unsafe without an identity. A read cannot change the
#: book, but ``memory.search`` reads a person's remembered conversations; with
#: nobody behind the call there is no "whose" to scope to, and the Katra
#: endpoint it talks to would answer with everyone's events.
_IDENTITY_REQUIRED_READS: frozenset[str] = frozenset({"memory.search"})


async def _post_with_approval(
    db: AsyncSession,
    transaction_id: uuid.UUID,
    user_id: uuid.UUID | None,
    tool_name: str,
):
    """Post a draft through the approval gate, never around it.

    ``ToolExecutor`` used to call ``post_transaction`` directly, so the chat
    path could post anything an LLM produced. It now takes the same gate as
    the REST routes: below the threshold it posts, at or above it the draft
    stays a draft and ``ApprovalRequiredError`` carries the request id.
    """
    from src.services.orchestrator import ApprovalRequiredError, ensure_approved
    from src.services.transaction_service import TransactionService

    if user_id is None:
        raise ToolExecutorError(
            f"{tool_name} moves money and needs an authenticated user; "
            "the chat path cannot post anonymously"
        )
    await ensure_approved(db, transaction_id, user_id)
    return await TransactionService.post_transaction(db, transaction_id)


def _pending_approval(transaction: Any, exc: Any) -> dict[str, Any]:
    """The result a tool returns when the draft is waiting for approval.

    It says how to finish, not only what blocked it: an account with one user
    can approve its own draft, and telling the user that is the difference
    between a control and a wall.
    """
    solo = bool(getattr(exc, "solo_approver", False))
    levels = max(1, int(getattr(exc, "levels", 1)))
    if solo:
        next_step = (
            "You are the only user on this account, so your own approval "
            "completes the request; approving the draft then posts it."
        )
    elif levels > 1:
        next_step = (
            f"This account requires {levels} approvals from different people; "
            "the person who raised it cannot be one of them."
        )
    else:
        next_step = (
            "One approval from another user completes it; the person who "
            "raised it cannot approve their own request."
        )
    return {
        "status": "pending_approval",
        "transaction_id": str(transaction.id),
        "approval_id": str(exc.approval_id),
        "amount": transaction.total_amount,
        "levels_required": levels,
        "solo_approver": solo,
        "message": (
            "Created as a DRAFT. It is at or above the auto-approval "
            f"threshold, so it needs an approved request before it can post. "
            f"{next_step} Request id: {exc.approval_id}."
        ),
    }


class ToolExecutor:
    """Stateless executor that dispatches skill IDs to the correct service."""

    # Map of supported tool IDs — everything in the registry that has a
    # corresponding service method.
    SUPPORTED_TOOLS: set[str] = {
        "business.set_profile",
        "memory.search",
        "coa.list", "coa.add_account", "coa.edit_account", "coa.delete_account",
        "coa.set_vat_rate",
        "coa.load_template",
        "coa.detail",
        "gl.record_expense", "gl.record_income", "gl.record_transfer",
        "gl.journal_entry", "gl.list_transactions", "gl.transaction_detail",
        "gl.undo_transaction",
        "contact.create", "contact.edit", "contact.list", "contact.detail",
        "contact.archive",
        "bank.import_csv", "bank.import_ofx", "bank.list_accounts",
        "bank.add_account", "bank.transactions", "bank.categorize",
        "recon.start", "recon.match", "recon.create_and_match",
        "recon.status", "recon.report",
        "invoice.create", "invoice.send", "invoice.list", "invoice.mark_paid",
        "invoice.credit_note", "invoice.overdue",
        "vat.preview_return", "vat.transaction_detail", "vat.adjustment",
        "vat.audit_trail",
        "report.run", "report.list", "report.schedule",
        "report.trial_balance",
        "migration.capabilities", "migration.stage_bundle",
        "migration.validate", "migration.approve", "migration.commit",
        "migration.verify", "migration.rollback",
        "migration.settle_opening_item",
    }

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    @staticmethod
    async def _caller_role(
        db: AsyncSession,
        skill_id: str,
        user_id: uuid.UUID | None,
        user_role: str | None,
    ) -> str | None:
        """The caller's role, resolved from the database when not supplied."""
        if user_role is not None:
            return user_role.lower() if isinstance(user_role, str) else user_role
        if user_id is None:
            return None
        # Resolve it rather than trust the caller's silence. A caller that
        # forgot to pass a role gets the truth, not a free pass.
        from src.models.user import User

        try:
            user = await db.get(User, user_id)
        except Exception:  # noqa: BLE001 — an unreadable user is not a role
            logger.warning("tool %s: user lookup failed", skill_id, exc_info=True)
            user = None
        role = getattr(user, "role", None)
        return role.lower() if isinstance(role, str) else role

    @staticmethod
    async def _refuse_unauthorised(
        db: AsyncSession,
        skill_id: str,
        *,
        user_id: uuid.UUID | None,
        user_role: str | None,
        permission_path: str | None,
    ) -> dict[str, Any] | None:
        """The SEC-F5 gate: may this caller run this tool, here?

        Returns a refusal dict, or ``None`` to proceed. Mirrors
        ``PERMISSION_MODE`` exactly as the routes do — ``off`` adds nothing,
        ``log`` records a would-be denial and allows, ``enforce`` refuses — so
        one environment variable describes the whole deployment's posture.

        M23 — an administrative tool additionally requires owner/admin. That
        check is above the ``PERMISSION_MODE`` switch on purpose: ``off``
        turns off the module matrix during a rollout, not the rule that an
        accountant may not set up a standing delivery of the accounts.
        """
        from src.middleware.auth import check_module_permission
        from src.middleware.permissions import permission_mode, record_would_be_denial

        access = tool_access(skill_id)

        # A READ passes. It cannot change the book, and both doors to this
        # executor already required a session — except for the reads that are
        # themselves personal data (M18): ``memory.search`` has no meaning
        # without a caller, and an unscoped call reads every user's events.
        if access == "read":
            if skill_id in _IDENTITY_REQUIRED_READS and user_id is None:
                return {
                    "success": False,
                    "error": (
                        f"{skill_id} reads the caller's own memory and needs "
                        "an authenticated user; an anonymous call has no "
                        "identity to scope the search to"
                    ),
                    "type": "unauthenticated_tool",
                }
            return None

        # A write with nobody behind it is not attributable, and every money
        # tool already said so; this makes it true for the rest of the writes.
        if user_id is None:
            return {
                "success": False,
                "error": (
                    f"{skill_id} writes to the book and needs an "
                    "authenticated user; the chat path cannot post "
                    "anonymously"
                ),
                "type": "unauthenticated_tool",
            }

        role = await ToolExecutor._caller_role(db, skill_id, user_id, user_role)

        if skill_id in _ADMIN_ONLY_TOOLS and role not in _ADMIN_ROLES:
            return {
                "success": False,
                "error": (
                    f"{skill_id} is an administrative tool; it requires an "
                    f"owner or admin, and role {role!r} does not hold either"
                ),
                "type": "permission_denied",
            }

        mode = permission_mode()
        if mode == "off":
            return None

        # A role we cannot read as a string grants nothing.
        if isinstance(role, str) and check_module_permission(role, "tools", access):
            return None

        if mode == "log":
            record_would_be_denial(
                module="tools",
                access=access,
                role=str(role),
                path=permission_path or f"tool:{skill_id}",
            )
            return None

        return {
            "success": False,
            "error": (
                f"{skill_id} needs the {access} permission on tools, which "
                f"role {role!r} does not hold"
            ),
            "type": "permission_denied",
        }

    @staticmethod
    async def execute(
        db: AsyncSession,
        skill_id: str,
        params: dict[str, Any],
        user_id: uuid.UUID | None = None,
        user_role: str | None = None,
        permission_path: str | None = None,
    ) -> dict[str, Any]:
        """Execute a tool by skill_id with the given params.

        ``user_id`` is the authenticated caller. Money-moving tools require
        it and route through the posting gate; read-only tools ignore it.

        SEC-F5 — ``user_role`` is what the caller may do. A write tool needs
        ``tools:write`` (accountant), checked HERE rather than at each door,
        because this is the one place every door passes: the REST route, the
        socket and the chat pipeline. The role is resolved from the database
        when the caller did not supply it, so a caller cannot skip the check
        by omitting it.

        Returns a dict with at least {"success": True, "result": ...}
        or {"success": False, "error": "..."}.
        """
        if skill_id not in ToolExecutor.SUPPORTED_TOOLS:
            return {"success": False, "error": f"Unknown tool: {skill_id}"}

        refusal = await ToolExecutor._refuse_unauthorised(
            db,
            skill_id,
            user_id=user_id,
            user_role=user_role,
            permission_path=permission_path,
        )
        if refusal is not None:
            return refusal

        approval_required: dict[str, Any] | None = None
        token: contextvars.Token | None = None
        tax_token: contextvars.Token | None = None
        try:
            handler = _HANDLERS.get(skill_id)
            if handler is None:
                return {"success": False, "error": f"No handler for tool: {skill_id}"}
            # The anonymous refusal for money tools moved into
            # ``_refuse_unauthorised`` above: it now covers every WRITE tool
            # rather than the money ones only, so there is one statement of
            # "no identity, no write" instead of two that could drift.
            # One lookup per request: every money cell below formats in
            # the active entity's currency (F63-5), and every tax label in
            # its words (issue #17).
            display_currency, display_tax_labels = await _request_display(db)
            token = _DISPLAY_CURRENCY.set(display_currency)
            tax_token = _DISPLAY_TAX_LABELS.set(display_tax_labels)
            # ── I6: tool execution path ──────────────────────────────
            log_event(
                module="tool_executor", function="execute", event="entry",
                state_snapshot={
                    "skill_id": skill_id,
                    "params_keys": list(params.keys()) if params else [],
                    "handler_exists": handler is not None,
                    "via_mcp_gateway": False,
                    "authenticated": user_id is not None,
                },
            )
            if skill_id in _USER_AWARE:
                result = await handler(db, params, user_id)
            else:
                result = await handler(db, params)
            if isinstance(result, dict) and result.get("status") == "pending_approval":
                approval_required = result
            log_event(
                module="tool_executor", function="execute", event="exit",
                state_snapshot={
                    "skill_id": skill_id,
                    "success": True,
                    "approval_required": approval_required is not None,
                },
            )
            payload: dict[str, Any] = {"success": True, "result": result}
            if approval_required is not None:
                payload["approval_required"] = approval_required
            return payload
        except Exception as exc:
            # F63-6 H2: a cash book has no honest P&L — an expected refusal,
            # not a crash — so it takes the ordinary failure shape and no
            # traceback is logged for it.
            from src.services.report_service import CashBasisReportUnavailableError

            if isinstance(exc, CashBasisReportUnavailableError):
                return {"success": False, "error": exc.message}
            logger.exception("Tool %s failed: %s", skill_id, exc)
            failure: dict[str, Any] = {
                "success": False,
                # The catalogued refusal keeps its text; anything internal —
                # a driver error, a DSN, a library ValueError — becomes one
                # generic sentence. The detail is in the log above.
                "error": client_error_message(exc),
            }
            # A service refusal carries a stable type (``duplicate``,
            # ``approval_required``, ...); keep it on the answer so the chat
            # and the gateway can act on it instead of matching prose.
            error_type = getattr(exc, "error_type", None)
            if isinstance(error_type, str) and error_type:
                failure["error_type"] = error_type
            # A typed refusal may carry the evidence behind it — the verify
            # report on ``migration_verify_failed`` — so the chat/MCP caller
            # can show the residuals, not only the refusal sentence.
            details = getattr(exc, "details", None)
            if isinstance(details, dict) and details:
                failure["details"] = details
            return failure
        finally:
            if token is not None:
                _DISPLAY_CURRENCY.reset(token)
            if tax_token is not None:
                _DISPLAY_TAX_LABELS.reset(tax_token)


# ---------------------------------------------------------------------------
# Handler registry — one async function per skill_id
# ---------------------------------------------------------------------------
# Each handler: async (db: AsyncSession, params: dict) -> Any

async def _coa_list(db: AsyncSession, params: dict) -> Any:
    from src.services.coa_service import CoaService
    from src.services.formatting import render_table
    include = params.get("include_inactive", False)
    # The listing is one company's chart, never the deployment's (Kolega
    # fa263106): the same resolved scope the bank and GL tools use.
    scope = await _scoped_entity(db, params)
    accounts = await CoaService.list_accounts(
        db, include_inactive=include, entity_id=scope
    )
    return render_table(
        [a.model_dump() for a in accounts],
        columns=[
            ("code", "Code"),
            ("name", "Account Name"),
            ("category", "Category"),
            ("type", "Type"),
            # Issue #17 — the account's default tax rate column is named in
            # the active company's words, not the UK literal.
            ("vat_rate", _tax_labels()["tax"]),
        ],
    )


async def _coa_add_account(db: AsyncSession, params: dict) -> Any:
    from src.services.coa_service import CoaService
    from src.validators.account import AccountCreate

    # An account belongs to a book. The same resolver the other money tools
    # use: an explicit entity_id wins (and must name an active company),
    # exactly one active company resolves, and several active companies
    # refuse instead of writing an account nobody can attribute. Zero active
    # companies also refuses: a NULL-scoped account is exactly the migration
    # defect this resolver was added to close.
    scope = await _scoped_entity(db, params)
    if scope is None:
        raise ToolExecutorError(
            "An active company is required to add an account; "
            "activate or select one first"
        )
    data = AccountCreate(
        code=str(params["code"]),
        name=str(params["name"]),
        category=str(params["category"]),
        type=str(params["type"]),
        vat_rate=params.get("vat_rate"),
        parent_id=uuid.UUID(params["parent_id"]) if params.get("parent_id") else None,
    )
    account = await CoaService.create_account(db, data, entity_id=scope)
    return account.model_dump()


#: Fields the chat/MCP account-edit tool may write. ``is_active`` is a
#: separate delete/restore action, and ``entity_id``/``id``/``code`` are
#: identity, never model-controlled data. An unknown key is refused rather
#: than silently dropped by Pydantic.
_COA_EDITABLE_FIELDS = frozenset(
    {"name", "category", "type", "vat_rate", "parent_id"}
)


async def _scoped_account(
    db: AsyncSession,
    *,
    account_id: Optional[uuid.UUID] = None,
    code: Optional[str] = None,
    entity_id: Optional[uuid.UUID] = None,
) -> "Any":
    """Load an account in the resolved book, or None.

    The account lookup and the update both carry the entity predicate. A code
    repeated in two companies therefore resolves to the caller's own account;
    an id copied from another book is simply not found.
    """
    from src.models.account import Account
    from sqlalchemy import select

    stmt = select(Account)
    if account_id is not None:
        stmt = stmt.where(Account.id == account_id)
    elif code is not None:
        stmt = stmt.where(Account.code == code)
    else:
        return None
    if entity_id is not None:
        stmt = stmt.where(Account.entity_id == entity_id)
    else:
        # Legacy/NULL book, not "any book": an entity-owned account is out of
        # reach when the request has no company scope.
        stmt = stmt.where(Account.entity_id.is_(None))
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def _coa_edit_account(db: AsyncSession, params: dict) -> Any:
    """Edit an account — accepts either account_id (UUID) or code (string)."""
    from src.services.coa_service import CoaService
    from src.validators.account import AccountUpdate

    scope = await _scoped_entity(db, params)
    unknown = sorted(
        set(params) - _COA_EDITABLE_FIELDS - {"account_id", "code", "entity_id"}
    )
    if unknown:
        return {
            "edited": False,
            "reason": f"Unsupported account fields: {', '.join(unknown)}",
        }

    account_id = params.get("account_id")
    parsed_id: Optional[uuid.UUID] = None
    if account_id:
        try:
            parsed_id = uuid.UUID(str(account_id))
        except (TypeError, ValueError):
            return {"edited": False, "reason": "account_id must be a UUID"}

    acct = await _scoped_account(
        db,
        account_id=parsed_id,
        code=str(params["code"]) if not parsed_id and "code" in params else None,
        entity_id=scope,
    )
    if acct is None:
        return {
            "edited": False,
            "reason": "No account in this book for the supplied id/code",
        }

    update_fields = {
        k: v
        for k, v in params.items()
        if k in _COA_EDITABLE_FIELDS and v is not None
    }
    data = AccountUpdate(**update_fields)
    account = await CoaService.update_account(
        db, acct.id, data, entity_id=scope
    )
    return account.model_dump()


async def _coa_delete_account(db: AsyncSession, params: dict) -> Any:
    """Soft-delete an account by code — only allowed for accounts with no transactions."""
    from src.services.coa_service import CoaService
    from src.models.transaction import Posting
    from sqlalchemy import select, func

    scope = await _scoped_entity(db, params)
    code = str(params["code"])
    account = await _scoped_account(db, code=code, entity_id=scope)
    if account is None:
        return {"deleted": False, "reason": f"No account with code {code}"}

    # Guard: refuse deletion if any postings reference this account. The
    # service repeats this check with the account's own entity; this count is
    # the explanatory number returned to the caller.
    tx_count = await db.scalar(
        select(func.count()).where(Posting.account_id == account.id)
    )
    if tx_count and tx_count > 0:
        return {
            "deleted": False,
            "reason": (
                f"Account {code} ({account.name}) has {tx_count} "
                f"posting(s).  To preserve immutable provenance, this "
                f"account cannot be deleted.  Use coa.edit_account to rename "
                f"it or mark it inactive instead."
            ),
            "posting_count": tx_count,
        }

    deleted = await CoaService.soft_delete_account(
        db, account.id, entity_id=scope
    )
    return {"deleted": True, "code": code, "name": deleted.name}


async def _coa_load_template(db: AsyncSession, params: dict) -> Any:
    from src.services.coa_service import CoaService

    # A template load creates a chart of accounts, so it lands in the same
    # resolved book as every other scoped write — never in entity_id=NULL
    # while the deployment has an active company. With no active company
    # there is no book to own the rows, so refuse rather than repeat the
    # unscoped-write bug.
    scope = await _scoped_entity(db, params)
    if scope is None:
        raise ToolExecutorError(
            "An active company is required to load a chart of accounts; "
            "activate or select one first"
        )
    accounts = await CoaService.load_template(
        db, str(params["template_name"]), entity_id=scope
    )
    return {
        "loaded": len(accounts),
        "template": params["template_name"],
        "accounts": [{"code": a.code, "name": a.name, "category": a.category} for a in accounts],
    }


async def _coa_detail(db: AsyncSession, params: dict) -> Any:
    from src.services.coa_service import CoaService
    from src.services.transaction_service import TransactionService
    scope = await _scoped_entity(db, params)
    code = str(params["code"])
    account = await CoaService.get_account_by_code(
        db, code, entity_id=scope
    )
    if not account:
        return {"error": f"Account {code} not found in this book"}
    acct_data = account.model_dump()
    # Also get recent transactions for this account, never another book's.
    transactions, total = await TransactionService.list_transactions(
        db, limit=10, entity_id=scope
    )
    recent = []
    for tx in transactions:
        txd = TransactionService._transaction_to_response(tx).model_dump()
        for p in txd.get("postings", []):
            if p.get("account_code") == code:
                recent.append({
                    "date": str(txd.get("effective_date", "")),
                    "description": txd.get("description", ""),
                    "reference": txd.get("reference", ""),
                    "debit": p.get("debit_amount", 0),
                    "credit": p.get("credit_amount", 0),
                })
    return {
        "account": acct_data,
        "recent_transactions": recent[:20],
        "total_transactions": total,
    }


async def _coa_set_vat_rate(db: AsyncSession, params: dict) -> Any:
    from src.services.coa_service import CoaService
    account = await CoaService.set_vat_rate(
        db, uuid.UUID(params["account_id"]), str(params["vat_rate"])
    )
    return account.model_dump()


# ── GL ──────────────────────────────────────────────────────────────

async def _gl_record_expense(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    from src.services.coa_service import CoaService
    from src.services.contact_service import resolve_counterparty
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    # The counterparty is part of the record, not an optional extra — and it is
    # checked FIRST, so a refusal costs nothing and the model must go back and
    # ask the user rather than posting a blank that cannot be audited.
    contact_name = str(params.get("contact") or "").strip()
    if not contact_name:
        raise ToolExecutorError(
            "No counterparty given. Ask the user who the payment went to "
            "before recording it — a supplier name, or 'cash' if it was a "
            "private seller or a cash purchase. Then call gl.record_expense "
            "again with contact set."
        )

    # Find or resolve accounts
    expense_acct = await CoaService.get_account_by_code(db, "5000")
    if not expense_acct:
        # fallback: look for first Expense account
        all_accts = await CoaService.list_accounts(db)
        expense_acct = next((a for a in all_accts if a.category == "Expense"), None)
    if not expense_acct:
        raise ToolExecutorError("No expense account found — set up chart of accounts first")

    bank_accts = await CoaService.list_accounts(db)
    bank_acct = next((a for a in bank_accts if a.category == "Asset" and a.type == "Bank"), None)
    if not bank_acct:
        raise ToolExecutorError("No bank account found — add a bank account first")

    entity_id, currency = await _active_entity_scope(db)
    contact, _ = await resolve_counterparty(
        db, contact_name, default_type="supplier", entity_id=entity_id
    )
    contact_id = contact.id

    amount = int(params["amount"])
    description = str(params.get("description", "Expense"))
    vat_rate = params.get("vat_rate", "20%")

    postings = [
        PostingCreate(account_id=expense_acct.id, debit_amount=amount, credit_amount=0, description=description),
        PostingCreate(account_id=bank_acct.id, debit_amount=0, credit_amount=amount, description=description),
    ]

    tx_data = TransactionCreate(
        idempotency_key=uuid.uuid4(),
        description=description,
        contact_id=contact_id,
        effective_date=date.fromisoformat(params["date"]) if params.get("date") else date.today(),
        currency=currency,
        postings=postings,
    )
    from src.services.orchestrator import ApprovalRequiredError

    tx = await TransactionService.create_transaction(
        db, tx_data, entity_id=entity_id
    )
    try:
        posted = await _post_with_approval(db, tx.id, user_id, "gl.record_expense")
    except ApprovalRequiredError as exc:
        return _pending_approval(tx, exc)
    return TransactionService._transaction_to_response(posted).model_dump()


async def _gl_record_income(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    from src.services.coa_service import CoaService
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    # Same rule as an expense, checked first: money in has a payer. "cash" is a
    # sale to a private buyer, and the contact is typed `customer`, not
    # `supplier` — the default that used to be applied to income.
    contact_name = str(params.get("contact") or "").strip()
    if not contact_name:
        raise ToolExecutorError(
            "No counterparty given. Ask the user who paid before recording "
            "the income — a customer name, or 'cash' for a private/cash sale. "
            "Then call gl.record_income again with contact set."
        )
    from src.services.contact_service import resolve_counterparty

    all_accts = await CoaService.list_accounts(db)
    income_acct = next((a for a in all_accts if a.category == "Revenue"), None)
    if not income_acct:
        raise ToolExecutorError("No revenue account found")
    bank_acct = next((a for a in all_accts if a.category == "Asset" and a.type == "Bank"), None)
    if not bank_acct:
        raise ToolExecutorError("No bank account found")

    entity_id, currency = await _active_entity_scope(db)
    contact, _ = await resolve_counterparty(
        db, contact_name, default_type="customer", entity_id=entity_id
    )
    contact_id = contact.id

    amount = int(params["amount"])
    description = str(params.get("description", "Income"))

    postings = [
        PostingCreate(account_id=bank_acct.id, debit_amount=amount, credit_amount=0, description=description),
        PostingCreate(account_id=income_acct.id, debit_amount=0, credit_amount=amount, description=description),
    ]
    tx_data = TransactionCreate(
        idempotency_key=uuid.uuid4(),
        description=description,
        contact_id=contact_id,
        effective_date=date.fromisoformat(params["date"]) if params.get("date") else date.today(),
        currency=currency,
        postings=postings,
    )
    from src.services.orchestrator import ApprovalRequiredError

    tx = await TransactionService.create_transaction(
        db, tx_data, entity_id=entity_id
    )
    try:
        posted = await _post_with_approval(db, tx.id, user_id, "gl.record_income")
    except ApprovalRequiredError as exc:
        return _pending_approval(tx, exc)
    return TransactionService._transaction_to_response(posted).model_dump()


async def _gl_record_transfer(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    from src.services.coa_service import CoaService
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    from_acct = await CoaService.get_account_by_code(db, str(params.get("from_account", "")))
    to_acct = await CoaService.get_account_by_code(db, str(params.get("to_account", "")))
    if not from_acct or not to_acct:
        raise ToolExecutorError("Source or destination account not found")

    amount = int(params["amount"])
    postings = [
        PostingCreate(account_id=to_acct.id, debit_amount=amount, credit_amount=0, description="Transfer in"),
        PostingCreate(account_id=from_acct.id, debit_amount=0, credit_amount=amount, description="Transfer out"),
    ]
    entity_id, currency = await _active_entity_scope(db)
    tx_data = TransactionCreate(
        idempotency_key=uuid.uuid4(),
        description=params.get("description", "Bank transfer"),
        effective_date=date.fromisoformat(params["date"]) if params.get("date") else date.today(),
        currency=currency,
        postings=postings,
    )
    from src.services.orchestrator import ApprovalRequiredError

    tx = await TransactionService.create_transaction(
        db, tx_data, entity_id=entity_id
    )
    try:
        posted = await _post_with_approval(db, tx.id, user_id, "gl.record_transfer")
    except ApprovalRequiredError as exc:
        return _pending_approval(tx, exc)
    return TransactionService._transaction_to_response(posted).model_dump()


async def _gl_journal_entry(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    postings_data = params.get("postings", [])
    postings = []
    for p in postings_data:
        # Resolve account — accept UUID or code
        acct_id = p.get("account_id")
        if acct_id and len(str(acct_id)) < 32:  # looks like a code, not UUID
            from src.services.coa_service import CoaService
            acct = await CoaService.get_account_by_code(db, str(acct_id))
            if acct:
                acct_id = str(acct.id)
            else:
                return {"success": False, "error": f"Account code {acct_id} not found"}

        amount = int(p.get("amount", 0) or 0)
        side = str(p.get("side", "")).lower()

        if side == "credit":
            debit_amt, credit_amt = 0, amount
        elif side == "debit":
            debit_amt, credit_amt = amount, 0
        else:
            # Explicit debit_amount / credit_amount (no side field)
            debit_amt = int(p.get("debit_amount", 0) or 0)
            credit_amt = int(p.get("credit_amount", 0) or 0)
            # If only amount given without side, treat as debit
            if not debit_amt and not credit_amt and amount:
                debit_amt = amount

        postings.append(PostingCreate(
            account_id=uuid.UUID(acct_id),
            debit_amount=debit_amt,
            credit_amount=credit_amt,
            description=p.get("description", ""),
        ))
    entity_id, currency = await _active_entity_scope(db)
    tx_data = TransactionCreate(
        idempotency_key=uuid.uuid4(),
        description=params.get("description", "Journal entry"),
        reference=params.get("reference"),
        effective_date=date.fromisoformat(params["date"]) if params.get("date") else date.today(),
        currency=currency,
        postings=postings,
    )
    from src.services.orchestrator import ApprovalRequiredError

    tx = await TransactionService.create_transaction(
        db, tx_data, entity_id=entity_id
    )
    try:
        posted = await _post_with_approval(db, tx.id, user_id, "gl.journal_entry")
    except ApprovalRequiredError as exc:
        return _pending_approval(tx, exc)
    return TransactionService._transaction_to_response(posted).model_dump()


async def _gl_list_transactions(db: AsyncSession, params: dict) -> Any:
    from src.services.transaction_service import TransactionService
    from datetime import date

    date_from = date.fromisoformat(params["start_date"]) if params.get("start_date") else None
    date_to = date.fromisoformat(params["end_date"]) if params.get("end_date") else None
    contact_id = uuid.UUID(params["contact_id"]) if params.get("contact_id") else None
    limit = int(params.get("limit", 50))
    # The listing is one company's book. Without this the chat answered a
    # multi-company deployment with every company's transactions summed
    # together (and an ambiguous deployment is refused, not guessed).
    entity_id = await _scoped_entity(db, params)

    from src.services.formatting import render_table
    items, total = await TransactionService.list_transactions(
        db,
        date_from=date_from,
        date_to=date_to,
        contact_id=contact_id,
        entity_id=entity_id,
        limit=limit,
    )
    rows = []
    for t in items:
        d = TransactionService._transaction_to_response(t).model_dump()
        d["amount"] = _money(d.get("total_amount"))
        rows.append(d)
    return render_table(
        rows,
        columns=[
            ("reference", "Ref"),
            ("description", "Description"),
            ("amount", "Amount"),
            ("status", "Status"),
            ("effective_date", "Date"),
        ],
    )


async def _gl_transaction_detail(db: AsyncSession, params: dict) -> Any:
    from src.services.transaction_service import TransactionService, TransactionNotFoundError
    from src.services.formatting import render_table

    tx_id = params.get("transaction_id") or params.get("ref")
    # A detail read is scoped to one company's book: a row stamped with
    # another entity (or the legacy NULL scope) is "not found", never a
    # read that confirms the id exists elsewhere (Kolega H13).
    entity_id = await _scoped_entity(db, params)
    tx = None
    if tx_id:
        # Try UUID first
        try:
            tx = await TransactionService.get_transaction(
                db, uuid.UUID(str(tx_id)), entity_id=entity_id
            )
        except (ValueError, TypeError):
            pass
        # Fallback: look up by reference string
        if tx is None:
            from src.models.transaction import Transaction
            from sqlalchemy import select
            stmt = select(Transaction).where(Transaction.reference == str(tx_id))
            if entity_id is not None:
                stmt = stmt.where(Transaction.entity_id == entity_id)
            result = await db.execute(stmt)
            tx = result.scalar_one_or_none()
    if tx is None:
        raise TransactionNotFoundError(str(tx_id))
    d = TransactionService._transaction_to_response(tx).model_dump()
    postings = d.get("postings", [])
    if not postings:
        return {"reference": d.get("reference"), "description": d.get("description"),
                "postings": [], "message": "No postings found"}

    rows = []
    for p in postings:
        pd = dict(p)
        pd["debit_fmt"] = _money(pd.get("debit_amount", 0)) if pd.get("debit_amount") else ""
        pd["credit_fmt"] = _money(pd.get("credit_amount", 0)) if pd.get("credit_amount") else ""
        rows.append(pd)

    return render_table(
        rows,
        columns=[
            ("account_code", "Code"),
            ("account_name", "Account"),
            ("debit_fmt", f"Debit ({_symbol()})"),
            ("credit_fmt", f"Credit ({_symbol()})"),
            ("description", "Description"),
        ],
    )


async def _gl_undo_transaction(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Reverse a posted transaction — the same gate the REST route uses.

    A reversal is a new journal entry, so it is a posting like any other:
    the row is loaded with the request's entity scope (a row in another
    company's book is "not found", never reversed), an invoice's journal is
    refused because the invoice owns its lifecycle, and the posting gate must
    be satisfied by the authenticated actor before anything is written.
    """
    from src.services.orchestrator import ensure_approved
    from src.services.transaction_service import (
        TransactionNotFoundError,
        TransactionOwnedByInvoiceError,
        TransactionOwnedByMigrationError,
        TransactionService,
    )

    try:
        tx_id = uuid.UUID(str(params["transaction_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolExecutorError(
            "gl.undo_transaction needs a transaction_id (the UUID of the "
            "posted transaction to reverse)"
        ) from exc

    entity_id = await _scoped_entity(db, params)
    original = await TransactionService.get_transaction(
        db, tx_id, entity_id=entity_id
    )
    if original is None:
        raise TransactionNotFoundError(tx_id)

    invoice_id = await TransactionService._invoice_owner_id(db, tx_id)
    if invoice_id is not None:
        raise TransactionOwnedByInvoiceError(tx_id, invoice_id)

    batch_id = getattr(original, "migration_batch_id", None)
    if isinstance(batch_id, uuid.UUID):
        raise TransactionOwnedByMigrationError(tx_id, batch_id)

    if user_id is None:
        raise ToolExecutorError(
            "gl.undo_transaction posts a reversing entry and needs an "
            "authenticated user; the chat path cannot reverse anonymously"
        )
    await ensure_approved(db, tx_id, user_id)

    reversed_tx = await TransactionService.reverse_transaction(
        db, tx_id, entity_id=entity_id
    )
    return TransactionService._transaction_to_response(reversed_tx).model_dump()


# ── Contacts ─────────────────────────────────────────────────────────

async def _contact_entity_id(db: AsyncSession) -> uuid.UUID | None:
    """The company a contact tool writes to (issue #6).

    The same resolution the money tools use for their journal entry: the
    single active entity.  Several active entities (or none) keep the legacy
    NULL scope rather than guessing a company.
    """
    entity_id, _currency = await _active_entity_scope(db)
    return entity_id


async def _contact_create(db: AsyncSession, params: dict) -> Any:
    from src.services.contact_service import ContactService
    from src.validators.contact import ContactCreate
    data = ContactCreate(
        name=str(params["name"]),
        type=str(params.get("type", "customer")),
        email=params.get("email"),
        phone=params.get("phone"),
        address_line1=params.get("address_line1"),
        city=params.get("city"),
        postcode=params.get("postcode"),
        notes=params.get("notes"),
    )
    contact = await ContactService.create_contact(
        db, data, entity_id=await _contact_entity_id(db)
    )
    return contact.model_dump()


async def _contact_edit(db: AsyncSession, params: dict) -> Any:
    from src.services.contact_service import ContactService
    from src.validators.contact import ContactUpdate

    unknown = sorted(
        set(params) - ContactService.UPDATABLE_FIELDS - {"contact_id"}
    )
    if unknown:
        return {
            "edited": False,
            "reason": f"Unsupported contact fields: {', '.join(unknown)}",
        }
    data = ContactUpdate(
        **{
            k: v
            for k, v in params.items()
            if k in ContactService.UPDATABLE_FIELDS and v is not None
        }
    )
    contact = await ContactService.update_contact(
        db,
        uuid.UUID(params["contact_id"]),
        data,
        entity_id=await _contact_entity_id(db),
    )
    return contact.model_dump()


async def _contact_list(db: AsyncSession, params: dict) -> Any:
    from src.services.contact_service import ContactService
    from src.services.formatting import render_table
    items, total = await ContactService.list_contacts(
        db,
        type=params.get("type"),
        search=params.get("search"),
        entity_id=await _contact_entity_id(db),
    )
    return render_table(
        [c.model_dump() for c in items],
        columns=[
            ("name", "Name"),
            ("type", "Type"),
            ("email", "Email"),
            ("phone", "Phone"),
            ("city", "City"),
            ("status", "Status"),
        ],
    )


async def _contact_detail(db: AsyncSession, params: dict) -> Any:
    from src.services.contact_service import ContactService, ContactNotFoundError
    contact = await ContactService.get_contact(
        db,
        uuid.UUID(params["contact_id"]),
        entity_id=await _contact_entity_id(db),
    )
    if contact is None:
        raise ContactNotFoundError(params["contact_id"])
    return contact.model_dump()


async def _contact_archive(db: AsyncSession, params: dict) -> Any:
    from src.services.contact_service import ContactService
    contact = await ContactService.archive_contact(
        db,
        uuid.UUID(params["contact_id"]),
        entity_id=await _contact_entity_id(db),
    )
    return contact.model_dump()


# ── Bank ─────────────────────────────────────────────────────────────

#: Parameter names a caller may use to hand over statement BYTES. The tool
#: never accepts a filesystem path: ``BankService`` takes uploaded content,
#: and a path from an LLM is an SSRF/local-file probe, not an upload.
_BANK_CONTENT_PARAMS = ("file_content_base64", "content_base64")
_BANK_PATH_PARAMS = ("file_path", "path", "local_path")


async def _bank_statement_bytes(db: AsyncSession, params: dict, tool: str) -> bytes:
    """Resolve the statement content from the upload, never from disk.

    Three accepted forms, in this order:

    * ``file_content_base64`` / ``content_base64`` — the uploaded bytes,
      base64-encoded (the gateway has no multipart channel).
    * ``document_id`` — a document already stored through the upload route;
      its bytes are read from the row (entity-scoped, not from the disk).
    * anything naming a local path — refused outright. A traversal or an
      absolute path is exactly the shape that used to reach
      ``BankService.import_csv(file_content: bytes)`` as a string.
    """
    import base64
    import binascii

    for name in _BANK_PATH_PARAMS:
        if params.get(name):
            raise ToolExecutorError(
                f"{tool} does not read local files; upload the statement and "
                "pass its content as file_content_base64, or pass a "
                "document_id from the upload route"
            )

    for name in _BANK_CONTENT_PARAMS:
        encoded = params.get(name)
        if encoded:
            if not isinstance(encoded, str):
                raise ToolExecutorError(
                    f"{tool}: {name} must be a base64-encoded string"
                )
            try:
                content = base64.b64decode("".join(encoded.split()), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ToolExecutorError(
                    f"{tool}: {name} is not valid base64"
                ) from exc
            if not content:
                raise ToolExecutorError(f"{tool}: the uploaded statement is empty")
            return content

    document_id = params.get("document_id")
    if document_id:
        from src.services.document_service import DocumentService

        try:
            parsed_id = uuid.UUID(str(document_id))
        except (TypeError, ValueError) as exc:
            raise ToolExecutorError(
                f"{tool}: document_id is not a UUID"
            ) from exc
        entity_id, _currency = await _active_entity_scope(db)
        document = await DocumentService.get_document_raw(
            db, parsed_id, entity_id=entity_id
        )
        if document is None:
            raise ToolExecutorError(
                f"{tool}: document {document_id} was not found in this book"
            )
        content = getattr(document, "content", None)
        if not content:
            raise ToolExecutorError(
                f"{tool}: document {document_id} has no stored content; "
                "upload it again"
            )
        return content

    raise ToolExecutorError(
        f"{tool} needs the uploaded statement: pass file_content_base64, or a "
        "document_id from the upload route. A local file path is not accepted."
    )


async def _bank_import_csv(db: AsyncSession, params: dict) -> Any:
    from src.services.bank_service import BankService

    content = await _bank_statement_bytes(db, params, "bank.import_csv")
    entity_id = await _scoped_entity(db, params)
    result = await BankService.import_csv(
        db,
        uuid.UUID(params["bank_account_id"]),
        content,
        template_name=params.get("template_name"),
        entity_id=entity_id,
    )
    return {"imported": result.get("imported", 0), "skipped": result.get("skipped", 0)}


async def _bank_import_ofx(db: AsyncSession, params: dict) -> Any:
    from src.services.bank_service import BankService

    content = await _bank_statement_bytes(db, params, "bank.import_ofx")
    entity_id = await _scoped_entity(db, params)
    result = await BankService.import_ofx(
        db,
        uuid.UUID(params["bank_account_id"]),
        content,
        entity_id=entity_id,
    )
    return {"imported": result.get("imported", 0), "skipped": result.get("skipped", 0)}


async def _bank_list_accounts(db: AsyncSession, params: dict) -> Any:
    from src.services.bank_service import BankService
    # A bank account names its company and carries the account number/sort
    # code, so the listing is scoped like every other read tool.  An
    # ambiguous deployment is refused by _scoped_entity, never served the
    # whole deployment's accounts.
    entity_id = await _scoped_entity(db, params)
    accounts = await BankService.list_accounts(db, entity_id=entity_id)
    return [a.model_dump() for a in accounts]


async def _bank_add_account(db: AsyncSession, params: dict) -> Any:
    from src.services.bank_service import BankService
    from src.services.entity_service import get_active_entity
    from src.validators.bank import BankAccountCreate

    # A bank account belongs to the active entity and keeps that entity's
    # currency. The old default was a bare GBP (and an unscoped row), so a
    # USD deployment got a GBP account that every reconciliation refused.
    # An ambiguous deployment keeps the legacy unscoped fallback rather than
    # failing the tool.
    entity = None
    try:
        entity = await get_active_entity(db)
    except Exception:  # noqa: BLE001 — ambiguous/unreadable: legacy fallback
        entity = None
    entity_id = getattr(entity, "id", None)
    if not isinstance(entity_id, uuid.UUID):
        entity_id = None
    stored = getattr(entity, "currency", None)
    default_currency = (
        stored if isinstance(stored, str) and stored.strip() else "GBP"
    )
    requested = str(params.get("currency") or "").strip().upper()
    data = BankAccountCreate(
        name=str(params["name"]),
        account_number=params.get("account_number", ""),
        sort_code=params.get("sort_code", ""),
        currency=requested or default_currency,
        opening_balance=int(params.get("opening_balance", 0)),
    )
    account = await BankService.create_account(db, data, entity_id=entity_id)
    return account.model_dump()


async def _bank_transactions(db: AsyncSession, params: dict) -> Any:
    from src.services.bank_service import BankService
    from datetime import date
    entity_id = await _scoped_entity(db, params)
    date_from = date.fromisoformat(params["start_date"]) if params.get("start_date") else None
    date_to = date.fromisoformat(params["end_date"]) if params.get("end_date") else None
    items, total = await BankService.list_transactions(
        db, uuid.UUID(params["bank_account_id"]),
        date_from=date_from, date_to=date_to, status=params.get("status", "all"),
        entity_id=entity_id,
    )
    return {"transactions": [t.model_dump() for t in items], "total": total}


async def _bank_categorize(db: AsyncSession, params: dict) -> Any:
    from src.services.bank_service import BankService
    result = await BankService.categorize_transaction(
        db,
        uuid.UUID(params["bank_transaction_id"]),
        uuid.UUID(params["account_id"]),
        contact_id=uuid.UUID(params["contact_id"]) if params.get("contact_id") else None,
        vat_rate=params.get("vat_rate"),
        entity_id=await _scoped_entity(db, params),
    )
    return result.model_dump()


# ── Reconciliation ──────────────────────────────────────────────────

async def _recon_start(db: AsyncSession, params: dict) -> Any:
    """Open a reconciliation session in the caller's book.

    The service takes a ``StartReconciliation``; this handler used to pass a
    bare account id plus ``statement_date``/``statement_balance`` kwargs the
    service does not accept, so every call raised ``TypeError``. Build the
    request from the parameters the model did supply — ``statement_date`` is
    the end of the statement period — and refuse clearly when the period is
    missing rather than guessing one.
    """
    from src.services.reconciliation_service import ReconciliationService
    from src.validators.reconciliation import StartReconciliation

    try:
        bank_account_id = uuid.UUID(str(params["bank_account_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolExecutorError("recon.start needs bank_account_id (a UUID)") from exc

    start_date = params.get("start_date")
    end_date = params.get("end_date") or params.get("statement_date")
    if not start_date or not end_date:
        raise ToolExecutorError(
            "recon.start needs start_date and end_date (ISO dates) for the "
            "reconciliation period"
        )
    try:
        data = StartReconciliation(
            bank_account_id=bank_account_id,
            start_date=date.fromisoformat(str(start_date)),
            end_date=date.fromisoformat(str(end_date)),
            opening_balance=int(params.get("opening_balance", 0)),
            closing_balance=int(
                params.get("closing_balance", params.get("statement_balance", 0))
            ),
        )
    except ValueError as exc:
        raise ToolExecutorError(
            "recon.start needs ISO dates and integer pence amounts: "
            f"{exc}"
        ) from exc

    session = await ReconciliationService.start_session(
        db, data, entity_id=await _scoped_entity(db, params)
    )
    return session.model_dump()


async def _recon_match(db: AsyncSession, params: dict) -> Any:
    from src.services.reconciliation_service import ReconciliationService
    result = await ReconciliationService.match_one_to_one(
        db, uuid.UUID(params["reconciliation_id"]),
        uuid.UUID(params["bank_transaction_id"]),
        uuid.UUID(params["transaction_id"]),
        entity_id=await _scoped_entity(db, params),
    )
    return result.model_dump() if result else None


async def _recon_create_and_match(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Create the missing ledger entry and match it to a bank line.

    ``create_and_match`` takes a ``CreateAndMatchRequest`` — both legs of the
    entry — and the authenticated actor, not the four loose kwargs this
    handler used to send (which raised ``TypeError`` on every call). The
    caller may name both legs; with the registry's single ``account_id`` the
    named account is the non-bank leg and the bank side is the book's Bank
    asset account, exactly as ``gl.record_expense`` resolves its own bank leg.
    """
    from src.services.coa_service import CoaService
    from src.services.reconciliation_service import ReconciliationService
    from src.validators.reconciliation import CreateAndMatchRequest

    debit_account_id = params.get("debit_account_id")
    credit_account_id = params.get("credit_account_id")
    account_id = params.get("account_id")

    if not debit_account_id or not credit_account_id:
        if not account_id:
            raise ToolExecutorError(
                "recon.create_and_match needs the account to post the other "
                "side of the entry to: pass account_id (with both "
                "debit_account_id and credit_account_id when you know them)"
            )
        try:
            named = uuid.UUID(str(account_id))
        except (TypeError, ValueError) as exc:
            raise ToolExecutorError("account_id must be a UUID") from exc
        if debit_account_id:
            credit_account_id = named
        elif credit_account_id:
            debit_account_id = named
        else:
            # Direction follows the money: a statement debit (money out) is
            # expensed, a statement credit (money in) is income.
            bank_tx_id = uuid.UUID(str(params["bank_transaction_id"]))
            bank_tx = await ReconciliationService._get_bank_transaction(
                db, bank_tx_id
            )
            amount = int(getattr(bank_tx, "amount", 0) or 0)
            all_accounts = await CoaService.list_accounts(db)
            bank_account = next(
                (
                    a
                    for a in all_accounts
                    if a.category == "Asset" and a.type == "Bank"
                ),
                None,
            )
            if bank_account is None:
                raise ToolExecutorError(
                    "No bank account found in the chart of accounts — add a "
                    "Bank asset account before reconciling"
                )
            if amount < 0:
                debit_account_id, credit_account_id = named, bank_account.id
            else:
                debit_account_id, credit_account_id = bank_account.id, named

    try:
        amount = int(params["amount"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolExecutorError(
            "recon.create_and_match needs amount (positive pence)"
        ) from exc

    data = CreateAndMatchRequest(
        bank_transaction_id=uuid.UUID(str(params["bank_transaction_id"])),
        description=str(params.get("description") or "Reconciliation entry"),
        debit_account_id=uuid.UUID(str(debit_account_id)),
        credit_account_id=uuid.UUID(str(credit_account_id)),
        amount=amount,
        vat_rate=params.get("vat_rate"),
    )
    result = await ReconciliationService.create_and_match(
        db,
        uuid.UUID(str(params["reconciliation_id"])),
        data,
        user_id=user_id,
        entity_id=await _scoped_entity(db, params),
    )
    return result.model_dump()


async def _recon_status(db: AsyncSession, params: dict) -> Any:
    from src.services.reconciliation_service import ReconciliationService
    status = await ReconciliationService.get_session_status(
        db,
        uuid.UUID(params["reconciliation_id"]),
        entity_id=await _scoped_entity(db, params),
    )
    return status.model_dump()


async def _recon_report(db: AsyncSession, params: dict) -> Any:
    from src.services.reconciliation_service import ReconciliationService
    report = await ReconciliationService.generate_report(
        db,
        uuid.UUID(params["reconciliation_id"]),
        entity_id=await _scoped_entity(db, params),
    )
    return report.model_dump()


# ── Invoices ────────────────────────────────────────────────────────

async def _invoice_create(db: AsyncSession, params: dict) -> Any:
    from src.services.invoice_service import InvoiceService
    from src.validators.invoice import InvoiceCreate, InvoiceLineCreate
    from src.models.contact import Contact
    from sqlalchemy import select
    from datetime import date, timedelta

    # Resolve contact by name or ID
    contact_id = params.get("contact_id")
    if not contact_id or len(str(contact_id)) < 32:
        contact_name = params.get("contact_name", str(contact_id or ""))
        stmt = select(Contact).where(Contact.name.ilike(f"%{contact_name}%"))
        result = await db.execute(stmt)
        contact = result.scalar_one_or_none()
        if contact:
            contact_id = str(contact.id)
        else:
            return {"success": False, "error": f"Contact '{contact_name}' not found"}

    today = date.today()
    lines_data = params.get("lines", [])
    data = InvoiceCreate(
        contact_id=uuid.UUID(str(contact_id)),
        issue_date=date.fromisoformat(params["issue_date"]) if params.get("issue_date") else today,
        due_date=date.fromisoformat(params["due_date"]) if params.get("due_date") else (today + timedelta(days=30)),
        lines=[InvoiceLineCreate(
            description=l.get("description", "Services"),
            quantity=int(l.get("quantity", 1)),
            unit_price=int(l.get("unit_price", 0)),
            vat_rate=l.get("vat_rate", "20%"),
            # F63-4c — a forwarded line may name the US state it is taxed in
            # instead of an opaque jurisdiction id.
            tax_state=l.get("tax_state"),
            # F57 — a forwarded line keeps its own revenue account.
            revenue_account_code=l.get("revenue_account_code"),
        ) for l in lines_data] if lines_data else [
            InvoiceLineCreate(
                description="Services",
                quantity=1,
                unit_price=0,
                vat_rate="20%",
            )
        ],
        notes=params.get("notes"),
        # F64-3 — a foreign invoice is expressed with its currency and the
        # caller's rate; omitted, the invoice is the entity's currency.
        currency=params.get("currency"),
        exchange_rate=params.get("exchange_rate"),
        # F57 — a forwarded scope is honoured; omitted, the single active
        # entity applies (and several active entities are the usual 409).
        entity_id=(
            uuid.UUID(str(params["entity_id"]))
            if params.get("entity_id")
            else None
        ),
    )
    invoice = await InvoiceService.create_invoice(db, data)
    return invoice.model_dump()


async def _invoice_send(db: AsyncSession, params: dict) -> Any:
    from src.services.invoice_service import InvoiceService
    invoice = await InvoiceService.send_invoice(db, uuid.UUID(params["invoice_id"]))
    return invoice.model_dump()


async def _invoice_list(db: AsyncSession, params: dict) -> Any:
    from src.services.invoice_service import InvoiceService
    from src.services.formatting import render_table
    items, total = await InvoiceService.list_invoices(
        db,
        status=params.get("status", "all"),
        contact_id=uuid.UUID(params["contact_id"]) if params.get("contact_id") else None,
        # The Invoices panel is one company's; the chat listing must be too.
        # An ambiguous deployment is refused rather than shown every book.
        entity_id=await _scoped_entity(db, params),
    )
    rows = []
    for inv in items:
        d = inv.model_dump()
        d["amount"] = _money(d.get("total_amount"))
        rows.append(d)
    return render_table(
        rows,
        columns=[
            ("reference", "Invoice"),
            ("status", "Status"),
            ("amount", "Amount"),
            ("issue_date", "Issued"),
            ("due_date", "Due"),
        ],
    )


async def _invoice_mark_paid(db: AsyncSession, params: dict) -> Any:
    from src.services.invoice_service import InvoiceService
    invoice = await InvoiceService.mark_as_paid(db, uuid.UUID(params["invoice_id"]))
    return invoice.model_dump()


async def _invoice_credit_note(db: AsyncSession, params: dict) -> Any:
    """Credit an invoice.

    ``create_credit_note`` reverses the original total, or computes from
    ``lines``. There is no ``amount`` argument, and inventing one here would
    mean choosing a VAT rate for the user — so the tool refuses it by name
    instead of silently crediting the wrong figure (review finding 20).
    """
    from src.services.invoice_service import InvoiceService
    from src.validators.invoice import InvoiceLineCreate

    if params.get("amount") is not None and not params.get("lines"):
        raise ToolExecutorError(
            "invoice.credit_note does not take a bare amount: a partial credit "
            "needs its own VAT rate. Pass lines[{description, quantity, "
            "unit_price, vat_rate}], or omit both for a full reversal."
        )
    lines = None
    if params.get("lines"):
        lines = [
            InvoiceLineCreate(
                description=ln.get("description", "Credit"),
                quantity=int(ln.get("quantity", 1)),
                unit_price=int(ln.get("unit_price", 0)),
                vat_rate=ln.get("vat_rate", "20%"),
            )
            for ln in params["lines"]
        ]
    cn = await InvoiceService.create_credit_note(
        db, uuid.UUID(params["invoice_id"]),
        reason=params.get("reason"),
        lines=lines,
    )
    return cn.model_dump()


async def _invoice_overdue(db: AsyncSession, params: dict) -> Any:
    from src.services.invoice_service import InvoiceService
    overdue_list = await InvoiceService.check_overdue(db)
    return [i.model_dump() for i in overdue_list]


# ── VAT ─────────────────────────────────────────────────────────────

async def _vat_entity_scope(db: AsyncSession, params: dict) -> Any:
    """The company a VAT tool acts on (Kolega M29).

    An explicit ``entity_id`` wins and must name an active company; omitted
    resolves the single active entity, and several active entities is a
    refusal rather than a guess — the same rule the VAT routes apply. A VAT
    return is one company's statement, so a multi-company deployment must say
    which book the tool is reading or amending.
    """
    from src.services.vat_service import VatServiceError, resolve_vat_scope

    raw = params.get("entity_id")
    try:
        return await resolve_vat_scope(db, uuid.UUID(str(raw)) if raw else None)
    except (VatServiceError, ValueError) as exc:
        message = getattr(exc, "message", str(exc))
        raise ToolExecutorError(message) from exc


async def _vat_preview_return(db: AsyncSession, params: dict) -> Any:
    """Calculate (and store) the return for a period.

    ``calculate_return`` takes a PERIOD id, not two dates. Given dates, find
    the period that contains them; if none does, say so and list the periods
    rather than inventing one (review finding 20).
    """
    from src.services.vat_service import VatService

    # M29 — every read/write below is scoped to one company. Resolve it once
    # so the date lookup, the calculation and the authorisation check all use
    # the same book; a chat user on a multi-company deployment must name one.
    scope = await _vat_entity_scope(db, params)

    period_id = params.get("vat_period_id") or params.get("period_id")
    if not period_id:
        start = date.fromisoformat(params["start_date"]) if params.get("start_date") else None
        end = date.fromisoformat(params["end_date"]) if params.get("end_date") else None
        if start is None or end is None:
            raise ToolExecutorError(
                "vat.preview_return needs vat_period_id, or both start_date "
                "and end_date of an existing period"
            )
        periods, _ = await VatService.list_periods(db, entity_id=scope)
        match = next(
            (p for p in periods if p.start_date == start and p.end_date == end),
            None,
        )
        if match is None:
            available = ", ".join(
                f"{p.start_date}..{p.end_date}" for p in periods[:8]
            ) or "none"
            raise ToolExecutorError(
                f"No VAT period runs {start}..{end}. Existing periods: {available}"
            )
        period_id = match.id
    vat_return = await VatService.calculate_return(
        db, uuid.UUID(str(period_id)), entity_id=scope
    )
    return vat_return.model_dump()


async def _vat_transaction_detail(db: AsyncSession, params: dict) -> Any:
    """A calculated return, by return id or by its period."""
    from src.services.vat_service import VatService

    scope = await _vat_entity_scope(db, params)
    return_id = params.get("vat_return_id")
    if return_id:
        details = await VatService.get_return(
            db, uuid.UUID(str(return_id)), entity_id=scope
        )
    else:
        details = await VatService.get_return_for_period(
            db, uuid.UUID(str(params["vat_period_id"])), entity_id=scope
        )
    if details is None:
        raise ToolExecutorError(
            "No calculated VAT return for that id/period — run "
            "vat.preview_return first"
        )
    return details.model_dump()


async def _vat_adjustment(db: AsyncSession, params: dict) -> Any:
    """Adjust one box of a calculated return (the return, not the period)."""
    from src.services.vat_service import VatService
    from src.validators.vat import VatAdjustmentCreate

    scope = await _vat_entity_scope(db, params)
    return_id = params.get("vat_return_id") or params.get("vat_period_id")
    if not return_id:
        raise ToolExecutorError("vat.adjustment needs vat_return_id")
    data = VatAdjustmentCreate(
        box_number=int(params.get("box_number", params.get("box", 0))),
        amount=int(params["amount"]),
        reason=str(params["reason"]),
    )
    result = await VatService.add_adjustment(
        db, uuid.UUID(str(return_id)), data, entity_id=scope
    )
    return result.model_dump()


async def _vat_audit_trail(db: AsyncSession, params: dict) -> Any:
    from src.services.vat_service import VatService

    scope = await _vat_entity_scope(db, params)
    return_id = params.get("vat_return_id") or params.get("vat_period_id")
    if not return_id:
        raise ToolExecutorError("vat.audit_trail needs vat_return_id")
    trail = await VatService.get_audit_trail(
        db, uuid.UUID(str(return_id)), entity_id=scope
    )
    return trail.model_dump()


# ── Business ───────────────────────────────────────────────────────

async def _business_set_profile(db: AsyncSession, params: dict) -> Any:
    from src.services.contact_service import ContactService
    from src.validators.contact import ContactCreate, ContactUpdate
    name = str(params.get("company_name", "My Business"))
    entity_id = await _contact_entity_id(db)

    # First check if this business is already stored (in this company's book)
    existing = await ContactService.find_or_create(
        db, name=name, email=None, vat_number=None, entity_id=entity_id
    )
    contact, is_new = existing

    if is_new:
        # Newly auto-created by find_or_create as type="supplier" — fix the type
        update = ContactUpdate(
            type="other",
            company=params.get("company_name"),
            address_line1=params.get("address_line1"),
            address_line2=params.get("address_line2"),
            city=params.get("city"),
            postcode=params.get("postcode"),
            country=params.get("country", "GB"),
        )
        updated = await ContactService.update_contact(
            db, contact.id, update, entity_id=entity_id
        )
        return updated.model_dump()
    else:
        # Already exists — update address if provided
        update_data = {}
        for field in ("address_line1", "address_line2", "city", "postcode", "country"):
            if params.get(field):
                update_data[field] = params[field]
        if params.get("company_name"):
            update_data["company"] = params["company_name"]
        if update_data:
            update = ContactUpdate(**update_data)
            updated = await ContactService.update_contact(
                db, contact.id, update, entity_id=entity_id
            )
            return updated.model_dump()
    return contact.model_dump()


# ── Memory ─────────────────────────────────────────────────────────

#: The identity a call with no authenticated user is scoped to. It is a
#: namespace of its own, never the ABSENCE of one: Katra treats an omitted
#: user_id as "everybody", so an unscoped read must not look like that.
_MEMORY_ANONYMOUS_IDENTITY = "anonymous"


async def _memory_search(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Search the caller's episodic memory, scoped to the caller.

    The tool used to send ``?limit=N`` to Katra's episodic-events endpoint:
    the query was ignored (every call returned recent events, ranked by
    nothing) and, because the admin key is trusted, no ``user_id`` meant
    every user's events. This now asks the memory-search endpoint, which
    honours a keyword query, and always carries an identity — the ledger
    user's uuid — so two users cannot see each other's history.

    Without an identity the search is scoped to :data:`_MEMORY_ANONYMOUS_IDENTITY`,
    an empty namespace, rather than to everyone. The executor additionally
    refuses an unauthenticated ``memory.search`` before reaching here.
    """
    import os
    from urllib.parse import urlencode

    import httpx

    katra_url = os.getenv("KATRA_MCP_URL", "http://accounting-katra-server:3113")
    admin_url = (
        katra_url.replace("/mcp", "").replace(":3113", ":9013")
        + "/api/v1/admin/memory-search"
    )
    query = str(params.get("query") or "").strip()
    try:
        limit = max(1, min(int(params.get("limit", 5)), 50))
    except (TypeError, ValueError):
        limit = 5
    scope = (
        str(user_id) if user_id is not None else _MEMORY_ANONYMOUS_IDENTITY
    )
    # No hardcoded credential (review finding 32): the key comes from the
    # environment. Unset means the tool is not configured — say so instead
    # of sending a guess to whatever host KATRA_MCP_URL points at.
    katra_key = os.getenv("KATRA_ADMIN_KEY") or os.getenv("KATRA_API_KEY")
    if not katra_key:
        return {
            "found": 0,
            "events": [],
            "error": (
                "memory search is not configured: set KATRA_ADMIN_KEY "
                "(or KATRA_API_KEY) in the API environment"
            ),
        }
    parameters = urlencode(
        [
            ("limit", limit),
            ("query", query),
            ("collection", "episodic"),
            ("user_id", scope),
        ]
    )
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{admin_url}?{parameters}",
                headers={"Authorization": f"Bearer {katra_key}"},
            )
            resp.raise_for_status()
            data = resp.json()
            results = data.get("results", data.get("events", []))
            return {
                "found": len(results),
                "events": [
                    {
                        "timestamp": e.get("timestamp", ""),
                        "content": e.get("content", ""),
                        "session_id": e.get("session_id", ""),
                    }
                    for e in (results if isinstance(results, list) else [results])
                ],
            }
    except Exception as exc:
        # The endpoint URL and the provider's error body are internal; the
        # caller gets an empty result and one generic reason, the detail goes
        # to the log (a transport error can echo the request, key included).
        logger.warning("memory.search failed: %s", exc, exc_info=True)
        return {
            "found": 0,
            "events": [],
            "error": client_error_message(exc),
        }


# ── Reports ─────────────────────────────────────────────────────────

async def _report_trial_balance(db: AsyncSession, params: dict) -> Any:
    from src.services.coa_service import CoaService
    from src.services.formatting import render_table
    from sqlalchemy import select, func
    from src.models.transaction import Posting
    accounts = await CoaService.list_accounts(db)
    rows = []
    total_debits = 0
    total_credits = 0
    for acct in accounts:
        # Sum debits and credits for this account
        in_scope = select(Transaction.id).where(
            Transaction.status.in_(("posted", "reversed"))
        )
        debit_result = await db.execute(
            select(func.coalesce(func.sum(Posting.debit_amount), 0))
            .where(
                Posting.account_id == acct.id,
                Posting.transaction_id.in_(in_scope),
            )
        )
        credit_result = await db.execute(
            select(func.coalesce(func.sum(Posting.credit_amount), 0))
            .where(
                Posting.account_id == acct.id,
                Posting.transaction_id.in_(in_scope),
            )
        )
        debits = debit_result.scalar() or 0
        credits = credit_result.scalar() or 0
        net = debits - credits
        total_debits += max(net, 0)
        total_credits += max(-net, 0) if net < 0 else 0
        rows.append({
            "code": acct.code,
            "name": acct.name,
            "category": acct.category,
            "debit": _money(net) if net > 0 else "",
            "credit": _money(abs(net)) if net < 0 else "",
        })
    # Add totals row
    rows.append({
        "code": "", "name": "**TOTALS**", "category": "",
        "debit": _money(total_debits), "credit": _money(total_credits),
    })
    return render_table(
        rows,
        columns=[
            ("code", "Code"),
            ("name", "Account"),
            ("category", "Category"),
            ("debit", f"Debit ({_symbol()})"),
            ("credit", f"Credit ({_symbol()})"),
        ],
    )


def _report_request(
    template: str, start_date: date, end_date: date, entity_id
):
    """The ReportRunRequest the REST endpoint would receive (F63-6)."""
    from src.validators.report import ReportRunRequest

    return ReportRunRequest(
        template_name=template,
        start_date=start_date,
        end_date=end_date,
        entity_id=entity_id,
    )


def _format_pl(report) -> dict:
    """A P&L table built from ``ProfitAndLossReport`` — the rest endpoint's numbers.

    F63-6 H2: the chat tool used to sum postings itself — no entity scope, no
    basis gate, no framework labels — so a cash entity's chat user got accrual
    figures pooled across the whole database. It now formats the report the
    service returned, so a chat P&L and a REST P&L cannot disagree.

    D8: ``report.caveats`` are surfaced on both output surfaces — as warning
    rows at the foot of the table and as a structured ``caveats`` list beside
    ``formatted`` — so an inventory-unmanaged company's chat/MCP P&L carries
    the same visible qualification as ``POST /api/v1/reports/run``.
    """
    from src.services.formatting import render_table

    rows = [{"account": f"**{report.revenue.section_name.upper()}**", "amount": ""}]
    for line in report.revenue.accounts:
        rows.append({"account": "  " + line.account_name, "amount": _money(line.amount)})
    rows.append(
        {"account": f"**Total {report.revenue.section_name}**", "amount": _money(report.revenue.subtotal)}
    )
    rows.append({"account": f"**{report.direct_costs.section_name.upper()}**", "amount": ""})
    for line in report.direct_costs.accounts:
        rows.append({"account": "  " + line.account_name, "amount": _money(line.amount)})
    rows.append(
        {"account": f"**Total {report.direct_costs.section_name}**", "amount": _money(report.direct_costs.subtotal)}
    )
    rows.append({"account": f"**{report.gross_profit_label}**", "amount": _money(report.gross_profit)})
    rows.append({"account": f"**{report.expenses.section_name.upper()}**", "amount": ""})
    for line in report.expenses.accounts:
        rows.append({"account": "  " + line.account_name, "amount": _money(line.amount)})
    rows.append(
        {"account": f"**Total {report.expenses.section_name}**", "amount": _money(report.expenses.subtotal)}
    )
    rows.append({"account": "", "amount": ""})
    rows.append({"account": f"**{report.net_profit_label.upper()}**", "amount": _money(report.net_profit)})
    cash_basis = getattr(report, "cash_basis", None)
    if report.basis == "cash" and cash_basis is not None:
        rows.append({"account": "", "amount": ""})
        rows.append({"account": f"Basis: {cash_basis.label}", "amount": ""})
        rows.append(
            {
                "account": "Accrual net profit",
                "amount": _money(cash_basis.accrual.net_profit),
            }
        )
        rows.append(
            {
                "account": "Cash adjustment",
                "amount": _money(cash_basis.adjustment.net_profit),
            }
        )
        if cash_basis.complete is False:
            rows.append(
                {
                    "account": "INCOMPLETE — some rows could not be classified",
                    "amount": "",
                }
            )
    caveats = list(getattr(report, "caveats", None) or [])
    if caveats:
        rows.append({"account": "", "amount": ""})
        for caveat in caveats:
            severity = str(getattr(caveat, "severity", "warning") or "warning").upper()
            rows.append(
                {
                    "account": f"**{severity}**: {getattr(caveat, 'message', '')}",
                    "amount": "",
                }
            )
    rendered = render_table(rows, [("account", "Account"), ("amount", f"Amount ({_symbol()})")])
    rendered["caveats"] = [
        {
            "code": getattr(caveat, "code", ""),
            "message": getattr(caveat, "message", ""),
            "severity": getattr(caveat, "severity", "warning"),
        }
        for caveat in caveats
    ]
    return rendered


def _format_tb(report) -> dict:
    """A trial-balance table built from ``TrialBalanceReport`` (F63-6)."""
    from src.services.formatting import render_table

    rows = [
        {
            "account": f"{line.account_code} {line.account_name}",
            "debit": _money(line.debit_amount),
            "credit": _money(line.credit_amount),
            "balance": _money(line.net_amount),
        }
        for line in report.accounts
    ]
    rows.append({"account": "**Totals**", "debit": _money(report.total_debits),
                 "credit": _money(report.total_credits), "balance": ""})
    return render_table(
        rows,
        [("account", "Account"), ("debit", "Debit"), ("credit", "Credit"),
         ("balance", f"Balance ({_symbol()})")],
    )


def _format_bs(report) -> dict:
    """A balance-sheet table built from ``BalanceSheetReport`` (F63-6 H2)."""
    from src.services.formatting import render_table

    rows: list[dict] = []
    for section in (
        report.current_assets,
        report.fixed_assets,
        report.current_liabilities,
        report.long_term_liabilities,
        report.equity,
    ):
        rows.append({"account": f"**{section.section_name.upper()}**", "amount": ""})
        for line in section.accounts:
            rows.append({"account": "  " + line.account_name, "amount": _money(line.amount)})
        rows.append(
            {"account": f"**Total {section.section_name}**", "amount": _money(section.subtotal)}
        )
        rows.append({"account": "", "amount": ""})
    rows.append({"account": "**Total assets**", "amount": _money(report.total_assets)})
    rows.append({"account": "**Total liabilities**", "amount": _money(report.total_liabilities)})
    rows.append(
        {
            "account": "**Total liabilities and equity**",
            "amount": _money(report.total_liabilities_and_equity),
        }
    )
    return render_table(rows, [("account", "Account"), ("amount", f"Amount ({_symbol()})")])


def _format_aging(report, report_type: str) -> dict:
    """An aging table built from ``AgedARReport`` / ``AgedAPReport`` (F63-6 H2)."""
    from src.services.formatting import render_table

    rows = []
    for line in report.lines:
        name = getattr(line, "contact_name", None) or getattr(
            line, "account_name", ""
        )
        rows.append(
            {
                "name": name,
                "bucket": line.bucket,
                "days": str(line.days_overdue),
                "outstanding": _money(line.outstanding),
            }
        )
    rows.append(
        {
            "name": "**TOTAL**",
            "bucket": "",
            "days": "",
            "outstanding": f"**{_money(report.total_outstanding)}**",
        }
    )
    return render_table(
        rows,
        [
            ("name", "Contact"),
            ("bucket", "Bucket (days)"),
            ("days", "Days overdue"),
            ("outstanding", f"Outstanding ({_symbol()})"),
        ],
    )


async def _report_run(db: AsyncSession, params: dict) -> Any:
    """Route to the correct report handler based on report_type.

    F63-6 H2: the statements run through :class:`ReportService` with the
    ACTIVE entity's id — the same call the REST endpoint makes — so the chat
    and MCP paths inherit the entity scope, the basis gate and the framework
    labels instead of summing postings across every entity.
    """
    from src.services.report_service import ReportService

    report_type = str(params.get("report_type", "profit_and_loss"))
    start_date = date.fromisoformat(params["start_date"]) if params.get("start_date") else date.today().replace(month=1, day=1)
    end_date = date.fromisoformat(params["end_date"]) if params.get("end_date") else date.today()
    as_at = date.fromisoformat(params["as_at_date"]) if params.get("as_at_date") else end_date

    # One book per answer: the strict resolver refuses an ambiguous
    # deployment instead of returning ``None`` and letting the report sum
    # every company's postings together. Zero active entities keeps the
    # legacy unscoped behaviour.
    entity_id = await _scoped_entity(db, params)

    if report_type == "profit_and_loss":
        report = await ReportService.run_pl(
            db, _report_request("profit_and_loss", start_date, end_date, entity_id), entity_id=entity_id
        )
        return _format_pl(report)
    if report_type == "balance_sheet":
        report = await ReportService.run_bs(
            db, _report_request("balance_sheet", start_date, as_at, entity_id), entity_id=entity_id
        )
        return _format_bs(report)
    if report_type == "trial_balance":
        # A trial balance is basis-independent, so it stays available to a
        # cash entity — but it must still be the ENTITY's, not every entity's
        # postings summed together (the direct path here was also dead code:
        # it referenced an unimported Transaction and raised NameError).
        report = await ReportService.run_tb(
            db, _report_request("trial_balance", start_date, as_at, entity_id),
            entity_id=entity_id,
        )
        return _format_tb(report)
    if report_type in ("aged_receivables", "aged_payables"):
        template = "aged_ar" if report_type == "aged_receivables" else "aged_ap"
        builder = (
            ReportService.run_ar_aging
            if report_type == "aged_receivables"
            else ReportService.run_ap_aging
        )
        report = await builder(
            db, _report_request(template, start_date, as_at, entity_id), entity_id=entity_id
        )
        return _format_aging(report, report_type)
    return {"error": f"Unknown report type: {report_type}"}


async def _report_list(db: AsyncSession, params: dict) -> Any:
    return {
        "reports": [
            {"name": "Profit & Loss", "type": "profit_and_loss", "description": "Revenue minus expenses over a date range"},
            {"name": "Balance Sheet", "type": "balance_sheet", "description": "Assets, liabilities, and equity as at a date"},
            {"name": "Trial Balance", "type": "trial_balance", "description": "All accounts with debit and credit balances"},
            {"name": "Aged Receivables", "type": "aged_receivables", "description": "Outstanding customer invoices by age"},
            {"name": "Aged Payables", "type": "aged_payables", "description": "Outstanding supplier bills by age"},
        ],
        "usage": "Use report.run with the report_type field to generate any of these reports."
    }


async def _report_schedule(db: AsyncSession, params: dict) -> Any:
    """Create a scheduled report.

    ``create_schedule`` takes a ``ScheduleReportCreate``: a TEMPLATE id and a
    concrete ``next_run``. The old call passed three kwargs that do not exist
    (review finding 20), so every schedule request raised TypeError.
    """
    from src.services.report_service import ReportService
    from src.validators.report import ScheduleReportCreate

    report_type = str(params.get("report_type") or params.get("template_name") or "")
    if not report_type:
        raise ToolExecutorError("report.schedule needs report_type")

    templates, _ = await ReportService.list_templates(db, limit=200)
    template = next(
        (t for t in templates if t.name == report_type),
        None,
    )
    if template is None:
        names = ", ".join(sorted(t.name for t in templates)) or "none"
        raise ToolExecutorError(
            f"No report template named '{report_type}'. Available: {names}"
        )

    schedule = str(params.get("frequency") or params.get("schedule") or "monthly")
    if params.get("next_run"):
        next_run = datetime.fromisoformat(str(params["next_run"]))
    else:
        from src.scheduler.mailer import next_run_after  # local: avoids a cycle

        next_run = next_run_after(schedule, datetime.now(timezone.utc))
    data = ScheduleReportCreate(
        template_id=template.id,
        schedule=schedule,
        next_run=next_run,
        recipient_email=params.get("email_to") or params.get("recipient_email"),
        format=str(params.get("format", "json")),
    )
    created = await ReportService.create_schedule(db, data)
    return created.model_dump()


# ── Migration (F-MA-04) ─────────────────────────────────────────────

#: What this build's Mode A cutover can do. Dimensions and inventory are
#: deliberately absent: the product has no dimension or inventory posting
#: path, and a capability probe must not promise one.
_MIGRATION_CAPABILITIES: dict[str, Any] = {
    "version": "0.1",
    "cmif_version": "1",
    "supports_atomic_commit": True,
    "supports_schedules": True,
    "supports_dimensions": False,
    "supports_inventory": False,
    "supports_opening_items": True,
}


async def _migration_capabilities(db: AsyncSession, params: dict) -> Any:
    """Return the cutover capability flags without touching the book."""
    return dict(_MIGRATION_CAPABILITIES)


async def _migration_stage_bundle(db: AsyncSession, params: dict) -> Any:
    """Open a staged cutover batch and commit the batch row.

    ``entity_id`` is optional only when the deployment has exactly one active
    entity: several active entities is a refusal (the resolver does not guess
    a book for a cutover), and an explicit id must name an active company.
    """
    from src.services.opening_item_service import OpeningItemService
    from src.validators.migration import MigrationBatchCreate

    supplied_entity = params.get("entity_id")
    if supplied_entity:
        try:
            entity_id: uuid.UUID | None = uuid.UUID(str(supplied_entity))
        except (TypeError, ValueError) as exc:
            raise ToolExecutorError(
                "migration.stage_bundle: entity_id must be a UUID"
            ) from exc
        # An explicit id must name an ACTIVE company: staging a cutover into
        # a deleted/inactive book would create opening balances nobody can
        # read. The resolver enforces the same rule for the implicit path.
        from src.services.entity_service import (
            EntityNotFoundError,
            require_active_entity,
        )

        try:
            await require_active_entity(db, entity_id)
        except EntityNotFoundError as exc:
            raise ToolExecutorError(exc.message) from exc
    else:
        entity_id = await _scoped_entity(db)
    if entity_id is None:
        raise ToolExecutorError(
            "migration.stage_bundle needs entity_id, or exactly one active "
            "entity to resolve; this deployment has none or more than one"
        )

    data = MigrationBatchCreate(
        entity_id=entity_id,
        source_platform=str(params["source_platform"]),
        cutover_date=params["cutover_date"],
        currency=str(params["currency"]),
        clearing_account_code=str(
            params.get("clearing_account_code") or "3200"
        ),
        idempotency_key=params["idempotency_key"],
        tax_basis=params.get("tax_basis"),
        manifest_hash=params.get("manifest_hash"),
        freeze_proof_hash=params.get("freeze_proof_hash"),
    )
    batch = await OpeningItemService.create_batch(db, data)
    # A staged batch is a real job the skill can come back to: stage owns its
    # batch row's commit. A duplicate idempotency key refuses above, so this
    # never creates a second batch for one key.
    await db.commit()
    return {
        "job_id": str(batch.id),
        "status": batch.status,
        "counts": {
            str(key): int(value)
            for key, value in (batch.counts or {}).items()
        },
    }


async def _migration_approve(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Record a second authenticated user's approval of a staged cutover.

    This is the MCP/chat door onto the same service the REST approve route
    calls: the caller's authenticated id is the approver written to the
    batch row. Commit then requires that id to name a *different* active
    user, so the same person cannot approve the cutover they post.
    """
    from src.services.migration_batch_service import MigrationBatchService
    from src.validators.migration import MigrationApprovalRequest

    if user_id is None:
        raise ToolExecutorError(
            "migration.approve records who approved a cutover and needs an "
            "authenticated user; an anonymous approval proves nothing"
        )
    raw_scope = params.get("scope") or params.get("reason")
    if raw_scope is None or not str(raw_scope).strip():
        raise ToolExecutorError(
            "migration.approve needs scope (or reason): what the approver "
            "reviewed, e.g. 'batch <job_id>, cutover 2026-06-30, source sage'"
        )
    payload_hash = str(params.get("payload_hash") or "").strip()
    if not payload_hash:
        raise ToolExecutorError(
            "migration.approve needs payload_hash: the SHA-256 of the exact "
            "opening TB, items, schedules and freeze proof the approver saw"
        )
    batch_id = uuid.UUID(str(params["job_id"]))
    scope = await _scoped_entity(db, params)
    data = MigrationApprovalRequest(
        scope=str(raw_scope), payload_hash=payload_hash
    )
    result = await MigrationBatchService.approve_batch(
        db, batch_id, data, user_id, entity_id=scope
    )
    return result.model_dump(mode="json")


async def _migration_validate(db: AsyncSession, params: dict) -> Any:
    """Dry-run the financial checks on a staged batch, posting nothing."""
    from pydantic import ValidationError

    from src.services.migration_batch_service import MigrationBatchService
    from src.validators.migration import MigrationValidateRequest

    batch_id = uuid.UUID(str(params["job_id"]))
    scope = await _scoped_entity(db, params)
    batch = await MigrationBatchService.get_batch(
        db, batch_id, entity_id=scope
    )
    payload = {key: value for key, value in params.items() if key != "job_id"}
    try:
        data = MigrationValidateRequest(**payload)
    except ValidationError as exc:
        return {
            "valid": False,
            "errors": [
                (
                    f"{'.'.join(str(part) for part in error['loc'])}: "
                    f"{error['msg']}"
                    if error.get("loc")
                    else str(error["msg"])
                )
                for error in exc.errors()
            ],
            "counts": {},
        }
    return await MigrationBatchService.validate_payload(db, batch, data)


async def _migration_commit(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Commit a staged cutover through the F-MA-03 atomic service.

    The payload's named approval and freeze proof are the controls; the
    authenticated user is the caller's identity, never a substitute for the
    payload's approval.
    """
    from src.services.migration_batch_service import MigrationBatchService
    from src.validators.migration import MigrationCommitRequest

    batch_id = uuid.UUID(str(params["job_id"]))
    scope = await _scoped_entity(db, params)
    payload = {key: value for key, value in params.items() if key != "job_id"}
    data = MigrationCommitRequest(**payload)
    result = await MigrationBatchService.commit_batch(
        db, batch_id, data, user_id, entity_id=scope
    )
    return result.model_dump(mode="json")


async def _migration_verify(db: AsyncSession, params: dict) -> Any:
    """Prove a cutover from its own batch-stamped journals."""
    from src.services.migration_batch_service import MigrationBatchService
    from src.services.migration_verify_service import MigrationVerifyService

    scope = await _scoped_entity(db, params)
    batch = await MigrationBatchService.get_batch(
        db, uuid.UUID(str(params["job_id"])), entity_id=scope
    )
    report = await MigrationVerifyService.verify(
        db, batch, statement_balances=params.get("statement_balances")
    )
    return report.model_dump(mode="json")


async def _migration_rollback(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Reverse a posted batch and void its opening items atomically."""
    from src.services.migration_batch_service import MigrationBatchService
    from src.validators.migration import MigrationRollbackRequest

    batch_id = uuid.UUID(str(params["job_id"]))
    scope = await _scoped_entity(db, params)
    payload = {key: value for key, value in params.items() if key != "job_id"}
    data = MigrationRollbackRequest(**payload)
    result = await MigrationBatchService.rollback_batch(
        db, batch_id, data, user_id, entity_id=scope
    )
    return result.model_dump(mode="json")


async def _migration_settle_opening_item(
    db: AsyncSession, params: dict, user_id: uuid.UUID | None = None,
) -> Any:
    """Post a receipt/payment clearing part or all of an opening item.

    The caller's authenticated id is passed to the service: a settlement
    posts a real journal and records who did it. ``entity_id`` is optional;
    when supplied it must name an active company and the item must be in
    that book.
    """
    from pydantic import ValidationError

    from src.services.opening_item_service import OpeningItemService
    from src.validators.migration import OpeningItemSettleRequest

    if user_id is None:
        raise ToolExecutorError(
            "migration.settle_opening_item posts a receipt or payment and "
            "needs an authenticated user; an anonymous settlement cannot be "
            "attributed"
        )
    try:
        item_id = uuid.UUID(str(params["item_id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolExecutorError(
            "migration.settle_opening_item needs item_id (a UUID)"
        ) from exc

    scope = await _scoped_entity(db, params)
    payload = {
        key: params.get(key)
        for key in (
            "bank_account_id",
            "amount_minor",
            "settled_on",
            "idempotency_key",
            "reference",
        )
    }
    try:
        data = OpeningItemSettleRequest(**payload)
    except ValidationError as exc:
        errors = "; ".join(
            (
                f"{'.'.join(str(part) for part in error['loc'])}: "
                f"{error['msg']}"
                if error.get("loc")
                else str(error["msg"])
            )
            for error in exc.errors()
        )
        raise ToolExecutorError(
            f"migration.settle_opening_item: {errors}"
        ) from exc

    result = await OpeningItemService.settle_item(
        db, item_id, data, user_id, entity_id=scope
    )
    return result.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Handler lookup table
# ---------------------------------------------------------------------------
_HANDLERS: dict[str, Any] = {
    "coa.list": _coa_list,
    "coa.add_account": _coa_add_account,
    "coa.edit_account": _coa_edit_account,
    "coa.delete_account": _coa_delete_account,
    "coa.load_template": _coa_load_template,
    "coa.detail": _coa_detail,
    "coa.set_vat_rate": _coa_set_vat_rate,
    "gl.record_expense": _gl_record_expense,
    "gl.record_income": _gl_record_income,
    "gl.record_transfer": _gl_record_transfer,
    "gl.journal_entry": _gl_journal_entry,
    "gl.list_transactions": _gl_list_transactions,
    "gl.transaction_detail": _gl_transaction_detail,
    "gl.undo_transaction": _gl_undo_transaction,
    "contact.create": _contact_create,
    "contact.edit": _contact_edit,
    "contact.list": _contact_list,
    "contact.detail": _contact_detail,
    "contact.archive": _contact_archive,
    "bank.import_csv": _bank_import_csv,
    "bank.import_ofx": _bank_import_ofx,
    "bank.list_accounts": _bank_list_accounts,
    "bank.add_account": _bank_add_account,
    "bank.transactions": _bank_transactions,
    "bank.categorize": _bank_categorize,
    "recon.start": _recon_start,
    "recon.match": _recon_match,
    "recon.create_and_match": _recon_create_and_match,
    "recon.status": _recon_status,
    "recon.report": _recon_report,
    "invoice.create": _invoice_create,
    "invoice.send": _invoice_send,
    "invoice.list": _invoice_list,
    "invoice.mark_paid": _invoice_mark_paid,
    "invoice.credit_note": _invoice_credit_note,
    "invoice.overdue": _invoice_overdue,
    "vat.preview_return": _vat_preview_return,
    "vat.transaction_detail": _vat_transaction_detail,
    "vat.adjustment": _vat_adjustment,
    "vat.audit_trail": _vat_audit_trail,
    "report.trial_balance": _report_trial_balance,
    "report.run": _report_run,
    "report.list": _report_list,
    "report.schedule": _report_schedule,
    "business.set_profile": _business_set_profile,
    "memory.search": _memory_search,
    "migration.capabilities": _migration_capabilities,
    "migration.stage_bundle": _migration_stage_bundle,
    "migration.validate": _migration_validate,
    "migration.approve": _migration_approve,
    "migration.commit": _migration_commit,
    "migration.verify": _migration_verify,
    "migration.rollback": _migration_rollback,
    "migration.settle_opening_item": _migration_settle_opening_item,
}
