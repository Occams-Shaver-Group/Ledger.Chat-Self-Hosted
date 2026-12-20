"""FastAPI application entry point — Agentic Accounting MVP."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress
from typing import AsyncGenerator, Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.config.database import close_db_connection
from src.routes.approvals import router as approvals_router
from src.routes.approvals import settings_router as approval_settings_router
from src.middleware.auth import get_current_user
from src.middleware.body_limit import BodyLimitMiddleware
from src.middleware.module_permission import ModulePermissionMiddleware
from src.middleware.sandbox import SandboxGuardMiddleware
from src.routes.auth import router as auth_router
from src.routes.bank import router as bank_router
from src.routes.bank_rules import router as bank_rules_router
from src.routes.bills import router as bills_router
from src.routes.bug_reports import router as bug_reports_router
from src.routes.chat import router as chat_router, ws_router as chat_ws_router
from src.routes.coa import router as coa_router
from src.routes.contacts import router as contacts_router
from src.routes.documents import router as documents_router
from src.routes.entities import public_router as entities_public_router
from src.routes.entities import router as entities_router
from src.routes.formance_reports import router as formance_reports_router
from src.routes.fx import router as fx_router
from src.routes.invoices import router as invoices_router
from src.routes.inventory import router as inventory_router
from src.routes.ledger_outbox import router as ledger_outbox_router
from src.routes.migration import router as migration_router
from src.routes.open_banking import router as open_banking_router
from src.routes.mtd import router as mtd_router
from src.routes.orchestrator import router as orchestrator_router
from src.routes.reconciliation import router as reconciliation_router
from src.routes.recurring import router as recurring_router
from src.routes.reports import router as reports_router
from src.routes.sandbox import router as sandbox_router
from src.routes.tax import router as tax_return_router
from src.routes.tools import router as tools_router
from src.routes.transactions import router as transactions_router
from src.routes.vat import router as vat_router
from src.routes.year_end import filings_router as year_end_filings_router
from src.routes.year_end import router as year_end_router
from src.services.ledger_outbox import LedgerOutboxService
from src.services import llm_vault
from src.services.egress_policy import validate_llm_endpoint
from src.services.llm_config import InvalidLLMConfig, get_api_url
from src.services.period_lock_service import PeriodClosedError
from src.services.tax_jurisdiction_seed import seed_tax_jurisdictions_safely
from src.scheduler.service import (
    run_forever as run_scheduled_reports,
    scheduler_enabled,
    scheduler_interval,
)

logger = logging.getLogger(__name__)

#: The name this application reads for the Formance ledger.  It is misspelled
#: (``FORNANCE``) for historical reasons and every module uses it; the
#: correctly spelled name is checked below so the typo cannot silently turn
#: ledger-outbox replay off.
LEDGER_URL_ENV = "FORNANCE_LEDGER_URL"
LEDGER_URL_CORRECT_SPELLING = "FORMANCE_LEDGER_URL"


def ledger_replay_target() -> Optional[str]:
    """The configured ledger URL, or None when ledger features are off.

    Before this, startup asked ``os.getenv("FORNANCE_LEDGER_URL")`` for
    truthiness: a deployment that set the CORRECT spelling
    (``FORMANCE_LEDGER_URL``) silently replayed nothing, and a value such as
    ``yes`` or a bare ``formance:3068`` looked "configured" while the client
    could not use it.  A misspelled name and an unusable value are startup
    errors now, not a silent no-op.
    """
    raw = (os.getenv(LEDGER_URL_ENV) or "").strip()
    if not raw:
        mistaken = (os.getenv(LEDGER_URL_CORRECT_SPELLING) or "").strip()
        if mistaken:
            raise RuntimeError(
                f"{LEDGER_URL_CORRECT_SPELLING} is set but the application "
                f"reads {LEDGER_URL_ENV}: ledger-outbox replay would be "
                f"silently disabled. Rename the variable to {LEDGER_URL_ENV}."
            )
        return None
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError(
            f"{LEDGER_URL_ENV}={raw!r} is not an absolute http(s) URL; "
            "ledger-outbox replay is refused rather than silently skipped."
        )
    return raw


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Startup / shutdown lifecycle.

    When a ledger is configured, startup also drains the Formance mirror
    outbox (Finding 17): anything a crash or an outage left pending gets
    one more delivery attempt. It never blocks boot — the replay catches
    its own errors and the rows stay pending for the next run.
    """
    # F68: an air-gapped deployment must not boot pointed at a public LLM.
    validate_llm_endpoint(get_api_url(), vault_enabled=llm_vault.vault_enabled())
    if ledger_replay_target():
        await LedgerOutboxService.replay_pending_safely()
    # The default tax rates are a service, not a migration. Seed them on boot
    # so a fresh install can create a US/EU company without a manual step;
    # idempotent, never overwrites an edited row, never blocks startup.
    await seed_tax_jurisdictions_safely()
    # Review finding 30: a schedule stored a next_run nobody compared to a
    # clock. The runner ticks in-process; SCHEDULER_ENABLED=0 turns it off
    # for tests and for a deployment that runs the loop on a timer instead.
    scheduler_task: "asyncio.Task[None] | None" = None
    if scheduler_enabled():
        scheduler_task = asyncio.create_task(
            run_scheduled_reports(scheduler_interval())
        )
        # uvicorn's root logger is above INFO, so the app logger's line would
        # vanish from journalctl. Say it on the logger the operator reads.
        logging.getLogger("uvicorn.error").info(
            "Scheduled-report runner enabled (every %ss)", scheduler_interval()
        )
    yield
    if scheduler_task is not None:
        scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await scheduler_task
    await close_db_connection()


app = FastAPI(
    title="Agentic Accounting MVP",
    description="Headless LLM-Native Small Business Accounting System",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(InvalidLLMConfig)
async def invalid_llm_config_handler(request, exc: InvalidLLMConfig) -> JSONResponse:
    """A refused runtime LLM value is a client error, not a server crash.

    ``llm_config.update_config`` raises before applying anything; without
    this handler FastAPI would answer 500 and hide the reason. The message
    names the rule, never the deployment's current provider or key.
    """
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(PeriodClosedError)
async def period_closed_handler(request, exc: PeriodClosedError) -> JSONResponse:
    """A posting refused by the year-end period lock is a 409 conflict.

    Every route door that posts or reverses through ``TransactionService``
    raises :class:`PeriodClosedError`; this handler preserves the typed
    ``period_closed`` detail contract (including the ISO date locked through).
    """
    return JSONResponse(
        status_code=409,
        content={
            "detail": {
                "type": "period_closed",
                "message": exc.message,
                "locked_through": exc.locked_through.isoformat(),
            }
        },
    )


# ---- CORS ------------------------------------------------------------------
#: Comma-separated browser origins the API answers. Unset means none: a
#: self-hosted deployment reaches the API through the chat-ui's server-side
#: proxy (not a browser origin), so the default browser caller is nobody and a
#: deployment that needs one names it. ``*`` is accepted only as an explicit
#: public, token-only choice.
CORS_ALLOW_ORIGINS_ENV = "CORS_ALLOW_ORIGINS"


def cors_settings() -> tuple[list[str], bool]:
    """Resolve ``(allow_origins, allow_credentials)`` from the environment.

    The previous policy was ``allow_origins=["*"]`` **with** credentials,
    which makes Starlette reflect every request ``Origin`` and stamp
    ``Access-Control-Allow-Credentials: true`` on it (L1). A wildcard and
    credentials are incompatible, so a configured ``*`` keeps the wildcard
    but drops credentials; an explicit list is safe to pair with them.
    """
    raw = os.getenv(CORS_ALLOW_ORIGINS_ENV, "").strip()
    if not raw:
        return [], False

    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    if "*" in origins:
        logger.warning(
            "%s='*' answers every browser origin; credentials are disabled "
            "because Starlette would otherwise reflect any Origin with "
            "Access-Control-Allow-Credentials: true",
            CORS_ALLOW_ORIGINS_ENV,
        )
        return ["*"], False
    return origins, True


_cors_origins, _cors_credentials = cors_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# H12 — module write permissions were enforced on only two routes. Registered
# below the sandbox guard so a blocked sandbox action still answers before any
# permission work happens.
app.add_middleware(ModulePermissionMiddleware)

# F2 — the live-sandbox guard. Registered on every install and inert unless
# SANDBOX_MODE=1, so a normal self-hosted deployment behaves exactly as
# before. The guard only answers before routing, never touches a request it
# does not refuse.
app.add_middleware(SandboxGuardMiddleware)

# M20/M32 — an upload's body is bounded before Starlette's multipart parser
# spools it. Added last, so it is the outermost layer: an oversized document
# is refused before authentication, permission or routing work happens.
app.add_middleware(BodyLimitMiddleware)

# ---- Routers ---------------------------------------------------------------
# Every business router requires an authenticated user. The auth router
# handles its own login/register rules (first-user bootstrap needs no token).
_AUTH = [Depends(get_current_user)]
app.include_router(approvals_router, dependencies=_AUTH)
app.include_router(approval_settings_router, dependencies=_AUTH)
app.include_router(auth_router)
app.include_router(bank_router, dependencies=_AUTH)
app.include_router(bank_rules_router, dependencies=_AUTH)
app.include_router(bills_router, dependencies=_AUTH)
# No blanket _AUTH: the POST declares get_current_user itself, and the two
# read routes also accept the fix worker's service token. A router-level
# get_current_user here would reject the worker before its own dependency ran.
app.include_router(bug_reports_router)
app.include_router(chat_router, dependencies=_AUTH)
# No HTTP dependency here: the socket authenticates its own handshake.
app.include_router(chat_ws_router)
app.include_router(coa_router, dependencies=_AUTH)
app.include_router(contacts_router, dependencies=_AUTH)
app.include_router(documents_router, dependencies=_AUTH)
# setup-options is the ONE public route in the entities module (D.1: the Add
# Company form loads it before any other call). It is included FIRST and with
# no dependency: registered second, the UUID-typed GET /{entity_id} would try
# to parse "setup-options" and answer 422.
app.include_router(entities_public_router)
app.include_router(entities_router, dependencies=_AUTH)
app.include_router(formance_reports_router, dependencies=_AUTH)
app.include_router(fx_router, dependencies=_AUTH)
app.include_router(invoices_router, dependencies=_AUTH)
app.include_router(inventory_router, dependencies=_AUTH)
app.include_router(ledger_outbox_router, dependencies=_AUTH)
# F-MA-03 — a cutover moves a company's opening book; nothing here is public.
# Kept out of the generated OpenAPI surface: the pinned operation/path counts
# in scripts/gen_mcp_docs.py describe the MCP workstream's documented API
# (F-MA-04), and the generated documents are outside this feature workspace.
# The routes are ordinary authenticated HTTP routes either way.
app.include_router(
    migration_router, dependencies=_AUTH, include_in_schema=False
)
app.include_router(mtd_router, dependencies=_AUTH)
app.include_router(open_banking_router, dependencies=_AUTH)
app.include_router(orchestrator_router, dependencies=_AUTH)
app.include_router(reconciliation_router, dependencies=_AUTH)
app.include_router(recurring_router, dependencies=_AUTH)
app.include_router(reports_router, dependencies=_AUTH)
# No _AUTH: a sandbox visitor has no session yet — redeeming the link is how
# they get one. The route authenticates its own caller with the chat-ui
# service secret (X-Sandbox-Secret) and answers 404 when SANDBOX_MODE != "1".
app.include_router(sandbox_router)
# F63-4b — the tax returns. Nothing here is public: these are a company's
# sales and its collected tax.
app.include_router(tax_return_router, dependencies=_AUTH)
app.include_router(transactions_router, dependencies=_AUTH)
app.include_router(tools_router, dependencies=_AUTH)
app.include_router(vat_router, dependencies=_AUTH)
app.include_router(year_end_router, dependencies=_AUTH)
app.include_router(year_end_filings_router, dependencies=_AUTH)


# ---- Health Check ----------------------------------------------------------
@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, str]:
    """Return health status of the API."""
    return {"status": "ok"}
