"""F66 — answer an accounting question from the user's own books.

The advice branch of the chat gate. It reads the entity's jurisdiction,
tax system, reporting framework and chart of accounts, then asks the LLM
for an answer grounded in those facts. It never posts or changes anything.

The point is the COA: an answer that ignores the accounts the user actually
keeps is the one thing they could get from a general chatbot. This path
exists so they do not have to leave the app to get it.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.entity import Entity
from src.models.tax import EntityTaxRegistration, TaxJurisdiction
from src.services.coa_service import CoaService
from src.services.orchestrator import call_llm

#: A chart larger than this is not more useful in a prompt; it is a budget
#: problem. The accounts are ordered by code, so the cut is stable.
MAX_ACCOUNTS = 200
MAX_CONTEXT_CHARS = 12_000
MAX_QUESTION_CHARS = 8_000

REFUSAL = "Sorry that's outside my current remit."


def render_context(
    entity: Optional[Entity],
    registrations: list[tuple[Any, ...]],
    accounts: list[Any],
) -> str:
    """Render the entity facts and chart of accounts for the system prompt."""
    lines: list[str] = ["ENTITY", "------"]
    if entity is None:
        lines += [
            "No single entity is selected; the chart below is the global chart.",
            "",
        ]
    else:
        lines += [
            f"Name: {entity.name}",
            f"Legal type: {entity.legal_type}",
            f"Jurisdiction: {entity.jurisdiction}",
            f"Postal country: {entity.country}",
            f"Tax system: {entity.tax_system}",
            f"Reporting framework: {entity.framework}",
            f"Accounting basis: {entity.accounting_basis}",
            f"Currency: {entity.currency}",
            f"Fiscal year start: {entity.fiscal_year_start}",
            f"VAT registered: {'yes' if entity.vat_registered else 'no'}",
            "",
        ]
        if registrations:
            lines.append("State tax registrations:")
            for country, state, label, rate_bp in registrations:
                where = f"{country} {state or ''}".strip()
                rate = f" ({rate_bp / 100:.2f}%)" if rate_bp is not None else ""
                lines.append(f"- {where}: {label}{rate}")
            lines.append("")

    lines += ["CHART OF ACCOUNTS", "-----------------"]
    if not accounts:
        lines.append("(no accounts)")
    else:
        for account in accounts[:MAX_ACCOUNTS]:
            lines.append(f"{account.code}\t{account.name}\t[{account.category}]")
    return "\n".join(lines)[:MAX_CONTEXT_CHARS]


def build_system_prompt(context: str) -> str:
    return (
        "You are the accounting assistant inside Ledger.Chat, a self-hosted "
        "double-entry accounting application. Answer the user's question using "
        "the entity facts and chart of accounts below.\n\n"
        "RULES:\n"
        "- Use only the accounts listed. If the answer needs a new account, "
        "propose a code, name and category consistent with the existing chart, "
        "and say it must be added before anything is posted.\n"
        "- Apply the stated jurisdiction, tax system and reporting framework. "
        "If a fact is missing, say what is missing instead of inventing it.\n"
        "- Never invent balances, transactions or tax rates. If a number is "
        "needed, name the report or figure the user should run.\n"
        "- Do not claim to have posted or changed anything.\n"
        "- Answer in concise markdown with concrete steps.\n"
        "- If the question is not about accounting or this application, reply "
        f"exactly: {REFUSAL}\n\n"
        f"{context}"
    )


def _with_history(question: str, history: Optional[list[dict[str, Any]]]) -> str:
    """Carry the last few turns so an advice follow-up stays in context."""
    if not history:
        return question[:MAX_QUESTION_CHARS]
    lines: list[str] = []
    for turn in history[-6:]:
        role = turn.get("role")
        content = turn.get("content")
        if role in ("user", "assistant") and content:
            lines.append(f"{role}: {str(content)[:500]}")
    lines.append(f"user: {question}")
    return "\n".join(lines)[:MAX_QUESTION_CHARS]


async def answer_question(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
    question: str,
    history: Optional[list[dict[str, Any]]] = None,
) -> str:
    """Answer one accounting question; raises LLMError when the model fails."""
    entity = await db.get(Entity, entity_id) if entity_id is not None else None

    registrations: list[tuple[Any, ...]] = []
    if entity is not None and entity.tax_system == "states":
        stmt = (
            select(
                TaxJurisdiction.country,
                TaxJurisdiction.state,
                TaxJurisdiction.label,
                TaxJurisdiction.rate_bp,
            )
            .join(
                EntityTaxRegistration,
                EntityTaxRegistration.tax_jurisdiction_id == TaxJurisdiction.id,
            )
            .where(EntityTaxRegistration.entity_id == entity.id)
            .order_by(TaxJurisdiction.state)
        )
        registrations = list((await db.execute(stmt)).all())

    accounts = await CoaService.list_accounts(db, entity_id=entity_id)
    context = render_context(entity, registrations, accounts)
    return await call_llm(
        build_system_prompt(context), _with_history(question, history)
    )
