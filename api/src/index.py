"""FastAPI application entry point — Agentic Accounting MVP."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.config.database import close_db_connection
from src.routes.approvals import router as approvals_router
from src.middleware.auth import get_current_user
from src.routes.auth import router as auth_router
from src.routes.bank import router as bank_router
from src.routes.bank_rules import router as bank_rules_router
from src.routes.chat import router as chat_router
from src.routes.coa import router as coa_router
from src.routes.contacts import router as contacts_router
from src.routes.documents import router as documents_router
from src.routes.entities import router as entities_router
from src.routes.formance_reports import router as formance_reports_router
from src.routes.invoices import router as invoices_router
from src.routes.ledger_outbox import router as ledger_outbox_router
from src.routes.open_banking import router as open_banking_router
from src.routes.mtd import router as mtd_router
from src.routes.orchestrator import router as orchestrator_router
from src.routes.reconciliation import router as reconciliation_router
from src.routes.recurring import router as recurring_router
from src.routes.reports import router as reports_router
from src.routes.transactions import router as transactions_router
from src.routes.vat import router as vat_router
from src.services.ledger_outbox import LedgerOutboxService


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Startup / shutdown lifecycle.

    When a ledger is configured, startup also drains the Formance mirror
    outbox (Finding 17): anything a crash or an outage left pending gets
    one more delivery attempt. It never blocks boot — the replay catches
    its own errors and the rows stay pending for the next run.
    """
    if os.getenv("FORNANCE_LEDGER_URL"):
        await LedgerOutboxService.replay_pending_safely()
    yield
    await close_db_connection()


app = FastAPI(
    title="Agentic Accounting MVP",
    description="Headless LLM-Native Small Business Accounting System",
    version="0.1.0",
    lifespan=lifespan,
)

# ---- CORS ------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---- Routers ---------------------------------------------------------------
# Every business router requires an authenticated user. The auth router
# handles its own login/register rules (first-user bootstrap needs no token).
_AUTH = [Depends(get_current_user)]
app.include_router(approvals_router, dependencies=_AUTH)
app.include_router(auth_router)
app.include_router(bank_router, dependencies=_AUTH)
app.include_router(bank_rules_router, dependencies=_AUTH)
app.include_router(chat_router, dependencies=_AUTH)
app.include_router(coa_router, dependencies=_AUTH)
app.include_router(contacts_router, dependencies=_AUTH)
app.include_router(documents_router, dependencies=_AUTH)
app.include_router(entities_router, dependencies=_AUTH)
app.include_router(formance_reports_router, dependencies=_AUTH)
app.include_router(invoices_router, dependencies=_AUTH)
app.include_router(ledger_outbox_router, dependencies=_AUTH)
app.include_router(mtd_router, dependencies=_AUTH)
app.include_router(open_banking_router, dependencies=_AUTH)
app.include_router(orchestrator_router, dependencies=_AUTH)
app.include_router(reconciliation_router, dependencies=_AUTH)
app.include_router(recurring_router, dependencies=_AUTH)
app.include_router(reports_router, dependencies=_AUTH)
app.include_router(transactions_router, dependencies=_AUTH)
app.include_router(vat_router, dependencies=_AUTH)


# ---- Health Check ----------------------------------------------------------
@app.get("/health", tags=["Health"])
async def health_check() -> dict[str, str]:
    """Return health status of the API."""
    return {"status": "ok"}
