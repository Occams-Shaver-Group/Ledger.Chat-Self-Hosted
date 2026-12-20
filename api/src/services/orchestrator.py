# /Users/johnpellew/agentic-accounting-v3/api/src/services/orchestrator.py

"""Contract F6 — Orchestrator (LLM classify → constructor → preview → approve → post).

The production pipeline: the LLM ONLY classifies the transaction type and
extracts facts; the F4 deterministic constructor builds the entry; the user
previews and approves; only then does the entry post and mirror to Formance
— followed by an F2 parity check.  The LLM has no path to construct money
math.

Nothing posts without :func:`approve_entry` — no code path may post inside
:func:`orchestrate_message`.  All money stays integer pence until F1
converts to Decimal strings at the mirror boundary.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select
from pydantic import ValidationError

from src.constructors import (
    CONSTRUCTORS,
    ConstructorError,
    construct,
    resolve_from_coa,
)
from src.constructors.facts import (
    FACTS_MODELS,
    QUERY_TYPES,
    QueryFacts,
    parse_facts,
)
from src.models.entity import Entity
from src.models.transaction import Transaction
from src.services.coa_service import CoaService
from src.services.contact_service import SIMILAR_CONTACT_THRESHOLD, ContactService
from src.services.entity_service import (
    AmbiguousEntityError,
    get_ledger_for_entity,
    resolve_entity_scope,
)
from src.services.formance_reports import generate_tb
from src.services.ledger_parity import ParityReport, verify_parity
from src.services import llm_config as llm_cfg
from src.services import llm_vault
from src.services.transaction_service import (
    TransactionNotFoundError,
    TransactionService,
    TransactionServiceError,
)
from src.validators.transaction import PostingCreate, TransactionCreate

logger = logging.getLogger(__name__)

__all__ = [
    "LLMError",
    "DuplicateDocumentError",
    "EntityScopeError",
    "OrchestrateResult",
    "PostResult",
    "PreviewLeg",
    "RejectResult",
    "SystemActorRequiredError",
    "approve_entry",
    "build_document_system_prompt",
    "build_system_prompt",
    "call_llm",
    "orchestrate_document",
    "orchestrate_message",
    "reject_entry",
    "sanitise_document_filename",
]


# ---------------------------------------------------------------------------
# LLM configuration (env vars — same convention as llm_router)
# ---------------------------------------------------------------------------
LLM_API_URL: str = os.getenv("LLM_API_URL", "http://localhost:11434/v1/chat/completions")
LLM_API_KEY: str = os.getenv("LLM_API_KEY", "")
LLM_MODEL: str = os.getenv("LLM_MODEL", "deepseek-v4-flash")
LLM_TIMEOUT: float = float(os.getenv("LLM_TIMEOUT", "15.0"))
LLM_MAX_TOKENS: int = int(os.getenv("LLM_MAX_TOKENS", "2048"))

# Human-readable skill names (from each SKILL.md front-matter) for the prompt.
SKILL_DESCRIPTIONS: dict[str, str] = {
    "bank-transfer": "Transfer between own bank accounts",
    "card-purchase": "Purchase paid immediately by card or bank transfer (expense or asset)",
    "customer-receipt": "Receive an AR balance into bank",
    "depreciation": "Monthly straight-line depreciation",
    "journal-accrual": "Accrued expense / provision journal",
    "opening-balances": "Initial capital, assets, liabilities",
    "payroll": "Net pay + PAYE/NIC liabilities",
    "prepayment": "Prepaid expense & deferred income",
    "sales-invoice": (
        "Sale on credit as ONE invoice line — creates an invoice draft (F57); "
        "a request with several line items must be answered with a clarification"
    ),
    "supplier-invoice": "Purchase on credit (with & without VAT variants)",
    "supplier-payment": "Pay an AP balance from bank",
    "query": (
        "Answer a QUESTION about the books (read-only, deterministic): trial "
        "balance, a single account balance, the account list, contacts, or "
        "pending drafts — never the LLM's own numbers"
    ),
}

# ---------------------------------------------------------------------------
# Contract F29 — query mode + contact auto-creation
# ---------------------------------------------------------------------------

#: The skill that answers questions instead of building a draft.  It is NOT
#: in ``CONSTRUCTORS``: it never reaches the constructor path.
QUERY_SKILL_ID = "query"

#: The facts field carrying the counterparty name, per contact-bearing
#: skill (the exact F4 field names: ``supplier_name`` / ``customer_name``).
CONTACT_NAME_FACT_FIELDS: dict[str, tuple[str, ...]] = {
    "card-purchase": ("supplier_name",),
    "supplier-invoice": ("supplier_name",),
    "supplier-payment": ("supplier_name",),
    "sales-invoice": ("customer_name",),
    "customer-receipt": ("customer_name",),
}

#: Contact type for auto-created counterparties, per skill family.
CONTACT_TYPE_BY_SKILL: dict[str, str] = {
    "card-purchase": "supplier",
    "supplier-invoice": "supplier",
    "supplier-payment": "supplier",
    "sales-invoice": "customer",
    "customer-receipt": "customer",
}

#: Optional contact detail fields, consulted in order (none of the current
#: F4 models carry them, but a future facts model may).
CONTACT_EMAIL_FACT_FIELDS: tuple[str, ...] = (
    "customer_email",
    "supplier_email",
    "email",
)
CONTACT_VAT_FACT_FIELDS: tuple[str, ...] = (
    "customer_vat_number",
    "supplier_vat_number",
    "vat_number",
)

# Injectability seam: tests patch ``src.services.orchestrator.verify_parity``.

LLMTransport = Callable[[str, str], Awaitable[str]]


class LLMError(Exception):
    """LLM transport failed or returned an unparseable response."""


class EntityScopeError(TransactionServiceError):
    """A draft is stamped with a different entity than the request scope.

    Contract F20: the reject route carries a resolved ``entity_id``; a
    draft owned by a DIFFERENT entity (or the NULL legacy scope) is
    invisible within that scope, so the refusal is a 404
    (EntityNotFoundError-style) with ``error_type="entity_mismatch"`` —
    never a cross-entity discard.
    """

    def __init__(
        self,
        transaction_id: uuid.UUID,
        draft_entity_id: uuid.UUID | None,
        scope_entity_id: uuid.UUID,
    ) -> None:
        super().__init__(
            f"Transaction '{transaction_id}' belongs to entity "
            f"'{draft_entity_id}', not the request scope '{scope_entity_id}'",
            status_code=404,
        )
        self.error_type = "entity_mismatch"


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PreviewLeg:
    """One previewed leg of the draft entry — account code + name resolved."""

    code: str
    name: str
    account_class: str
    debit_pence: int
    credit_pence: int
    description: str


@dataclass
class OrchestrateResult:
    """Outcome of one orchestration pass.

    ``status`` is ``"preview"`` (a draft transaction was created and awaits
    approval), ``"answer"`` (Contract F29 — a read-only query answered from
    the real ledger: ``query_type`` + integer-pence ``data``, never LLM
    narration), or ``"error"`` (a structured error dict is set — never a
    raw traceback).
    """

    status: str
    transaction_id: uuid.UUID | None = None
    # F57 — a chat-captured sale is an INVOICE DRAFT, not a bare journal:
    # this is the invoice whose preview the legs come from, and the id the
    # UI hands to the invoice card so Approve/Reject use the invoice
    # endpoints. None for every other skill.
    invoice_id: uuid.UUID | None = None
    skill_id: str | None = None
    legs: list[PreviewLeg] | None = None
    total_pence: int | None = None
    formance_preview: list[dict[str, str]] | None = None
    # Contract F29 — {id, name, created} for the auto-created/found contact.
    contact: dict[str, Any] | None = None
    # Contract F46 — the entry needs a counterparty and none was given; the
    # preview carries the one this account is usually paid to, if any.
    counterparty_required: bool = False
    suggested_counterparty: dict[str, Any] | None = None
    # Contract F50 — the existing cards the captured name looks like, best
    # first ({id, name, type, score}); set only when one of them blocked
    # creation, so the UI can show what it nearly became a twin of.
    similar_contacts: list[dict[str, Any]] | None = None
    # Contract F29 — the deterministic query answer (status == "answer").
    query_type: str | None = None
    data: dict[str, Any] | None = None
    # Contract F38 — the uploaded document's extracted text (first ~500
    # chars) for the UI's "Extracted text" panel; None for chat messages.
    source_text: str | None = None
    # Contract F48 — the existing entry that already carries this supplier's
    # invoice number (status == "error", type == "duplicate_document").
    duplicate_transaction_id: uuid.UUID | None = None
    error: dict[str, str] | None = None

    @classmethod
    def preview(
        cls,
        *,
        skill_id: str,
        legs: list[PreviewLeg],
        total_pence: int,
        formance_preview: list[dict[str, str]],
        transaction_id: uuid.UUID | None = None,
        invoice_id: uuid.UUID | None = None,
        contact: dict[str, Any] | None = None,
        counterparty_required: bool = False,
        suggested_counterparty: dict[str, Any] | None = None,
        similar_contacts: list[dict[str, Any]] | None = None,
    ) -> OrchestrateResult:
        return cls(
            status="preview",
            transaction_id=transaction_id,
            invoice_id=invoice_id,
            skill_id=skill_id,
            legs=legs,
            total_pence=total_pence,
            formance_preview=formance_preview,
            contact=contact,
            counterparty_required=counterparty_required,
            suggested_counterparty=suggested_counterparty,
            similar_contacts=similar_contacts,
        )

    @classmethod
    def answer(cls, query_type: str, data: dict[str, Any]) -> OrchestrateResult:
        """A deterministic, read-only answer (Contract F29) — all amounts in
        the payload are integer pence; the UI formats them."""
        return cls(status="answer", query_type=query_type, data=data)

    @classmethod
    def failure(
        cls,
        error_type: str,
        message: str,
        *,
        transaction_id: uuid.UUID | None = None,
    ) -> OrchestrateResult:
        return cls(
            status="error",
            error={"type": error_type, "message": message},
            duplicate_transaction_id=transaction_id,
        )


@dataclass
class PostResult:
    """Outcome of approving a draft: posted transaction + parity report.

    ``parity_ok`` may be False while the transaction is already posted —
    parity flags drift, it does not roll back.
    """

    transaction: Any
    parity_ok: bool
    parity_report: ParityReport


@dataclass
class RejectResult:
    """Outcome of rejecting a draft — it has been discarded."""

    transaction_id: uuid.UUID
    status: str = "discarded"


# ---------------------------------------------------------------------------
# LLM prompt builder
# ---------------------------------------------------------------------------


def build_system_prompt(
    history: list[dict[str, Any]] | None = None,
    coa: list[dict[str, Any]] | None = None,
) -> str:
    """System prompt listing all 10 skills with their Facts JSON schemas.

    Schemas come from the F4 pydantic models via ``.model_json_schema()``;
    rules enforce integer pence, ISO dates, the vat_rate enum, and the
    closest-skill-or-clarification fallback.  When ``coa`` rows are
    provided (code/name/category/type), they are listed as the ONLY valid
    account codes so the LLM never hallucinates one.
    """
    skill_snippets: list[dict[str, Any]] = []
    for skill_id, model in FACTS_MODELS.items():
        skill_snippets.append(
            {
                "skill_id": skill_id,
                "description": SKILL_DESCRIPTIONS.get(skill_id, skill_id),
                "facts_schema": model.model_json_schema(),
            }
        )
    # Contract F29: the read-only query skill rides alongside the 10
    # transaction skills — same envelope, deterministic answer.
    skill_snippets.append(
        {
            "skill_id": QUERY_SKILL_ID,
            "description": SKILL_DESCRIPTIONS[QUERY_SKILL_ID],
            "facts_schema": QueryFacts.model_json_schema(),
        }
    )
    skills_json = json.dumps(skill_snippets, indent=2)

    context_lines: list[str] = []
    for entry in (history or [])[-10:]:
        role = entry.get("role", "unknown")
        content = entry.get("content", "")
        if isinstance(content, str) and len(content) > 300:
            content = content[:300] + "..."
        context_lines.append(f"[{role}] {content}")
    context = "\n".join(context_lines) if context_lines else "(no prior conversation)"

    coa_section = ""
    if coa:
        lines = [
            f"- {r.get('code')} | {r.get('name')} | {r.get('category')} ({r.get('type')})"
            for r in coa
        ]
        coa_section = (
            "## Chart of accounts (the ONLY valid account codes)\n\n"
            + "\n".join(lines)
            + "\n\n"
        )

    # Contract F23: ground the prompt in the REAL current date so the LLM
    # never hallucinates a stale date (drafts were being dated 2024-01-01).
    today = datetime.now(timezone.utc).date()

    return (
        "You are the transaction orchestrator for Agentic Accounting, a "
        "double-entry accounting system for UK small businesses.\n\n"
        "Your ONLY job is to classify the user's message into ONE of the "
        "skills below — a transaction skill (record an entry) or the query "
        "skill (answer a question about the books) — and extract the facts "
        "that skill's schema requires. You NEVER construct journal entries, "
        "compute debit/credit legs, choose which account is debited or "
        "credited, post anything, or compute/narrate any balance or total "
        "— a deterministic layer does that after you return facts.\n\n"
        "## Skills and their Facts JSON schemas\n\n"
        f"{skills_json}\n\n"
        f"{coa_section}"
        "## Rules\n"
        "1. Respond with a single JSON object and nothing else:\n"
        '   {"skill_id": "<one of the skill ids above>", "facts": {<matching schema>}}\n'
        "2. ALL money amounts are INTEGER MINOR UNITS — pence or cents, never\n"
        "  pounds or dollars. 50.00 -> 5000. Never use floats or decimals for\n"
        "  money.\n"
        f"3. Dates are ISO 8601 (YYYY-MM-DD). Today is {today}.\n"
        '4. vat_rate must be one of the enum values in the schema: '
        '"20%", "5%", "0%", "exempt".\n'
        "5. Account codes go ONLY into the facts fields that carry account "
        "codes (e.g. bank_account_code, expense_account_code). They MUST "
        "come from the Chart of accounts section above — NEVER invent a "
        "code. If no listed account matches the message (e.g. buying a "
        "laptop when only an Office Equipment expense account exists), pick "
        "the CLOSEST listed account for that field.\n"
        "6. Choose the CLOSEST matching skill. Never invent a skill id.\n"
        '7. If the message is ambiguous or you cannot extract the required '
        'facts, respond with {"skill_id": null, "clarification": "<what you '
        'need to know>"}.\n'
        "8. If the user asks a QUESTION about their books (a balance, the "
        "trial balance, their accounts, contacts, or pending drafts) instead "
        "of asking you to record a transaction, choose the query skill: "
        '{"skill_id": "query", "facts": {"query_type": "<one of '
        'trial_balance, account_balance, accounts, contacts, pending>",'
        ' "account_code": "<4-digit code, only for account_balance>"}}. Use '
        "account_balance ONLY when the question names one specific account "
        "(or a code, e.g. from a clicked table row); otherwise use "
        "trial_balance. NEVER compute, estimate or state a number or a "
        "balance yourself — the deterministic layer answers with the real "
        "ledger data.\n"
        "9. invoice_ref is the supplier's OWN invoice number — the one "
        "printed on their bill. If no such number appears in the message, "
        "the conversation or the document, return an empty string (\"\") "
        "for it: NEVER invent, guess, count or derive one. A made-up "
        "number looks like a duplicate of a real bill. For sales-invoice "
        "it is the CUSTOMER's purchase-order reference, is optional, and "
        "is never our own invoice number (the system issues that).\n"
        "10. A sales-invoice is exactly ONE line: one description, one "
        "net_pence, one vat_rate, one revenue_account_code. If the message "
        "describes MORE THAN ONE line item (several products or services, "
        "several amounts or rates), do NOT compress them into one line — "
        "respond with {\"skill_id\": null, \"clarification\": \"<that a "
        "single-line sale is all the chat records, and that the extra lines "
        "must be added in the Invoices tab or the invoice started "
        "there>\"}. ONE line is captured normally.\n\n"
        "## Conversation history\n\n"
        f"{context}"
    )


# ---------------------------------------------------------------------------
# Contract F38 — document mode (uploaded PDF/JPG text → ONE transaction)
# ---------------------------------------------------------------------------

#: The extracted document text is truncated to this many characters before
#: it enters the prompt (a long scan must not blow the context window).
DOCUMENT_TEXT_CHAR_LIMIT = 6000

#: ``source_text`` carried on the preview result for the UI panel.
DOCUMENT_SOURCE_TEXT_CHARS = 500

#: A document filename is user-supplied text that lands in the system
#: prompt. Enough for a real name, far too short to carry an instruction.
DOCUMENT_FILENAME_CHAR_LIMIT = 120


def sanitise_document_filename(filename: str | None) -> str:
    """Reduce an uploaded filename to a safe label (F38).

    The name is written into the system prompt, so it must not be a channel:
    keep only the basename (no ``/`` or ``\\`` path segments), drop control
    characters (CR/LF included — they would start a new prompt line) and cap
    the length. Something unnameable becomes ``"document"`` rather than an
    empty label.
    """
    raw = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in raw if ch.isprintable()).strip()
    return cleaned[:DOCUMENT_FILENAME_CHAR_LIMIT] or "document"

#: The user turn for a document extraction.  The document text itself
#: rides in the SYSTEM prompt (the same transport seam as /message).
DOCUMENT_USER_MESSAGE = (
    "Extract the transaction from the attached document. If anything is "
    "ambiguous, ask a clarification. Respond ONLY with JSON."
)


def build_document_system_prompt(
    history: list[dict[str, Any]] | None = None,
    *,
    filename: str,
    text: str,
    coa: list[dict[str, Any]] | None = None,
) -> str:
    """The chat system prompt PLUS the uploaded document's extracted text.

    Same skills/schemas/rules as :func:`build_system_prompt`; the document
    section names the file and carries the text (truncated to
    :data:`DOCUMENT_TEXT_CHAR_LIMIT`) so the LLM classifies ONE
    transaction from it — the text, never an image, goes to the model.
    """
    base = build_system_prompt(history, coa=coa)
    document_text = (text or "").strip()[:DOCUMENT_TEXT_CHAR_LIMIT]
    # The filename is user-supplied text; the sanitiser is the last line of
    # defence even when the route already cleaned it (a direct service call
    # must not be able to inject prompt lines).
    safe_filename = sanitise_document_filename(filename)
    return (
        base
        + "\n\n## Document text (extract ONE transaction from it)\n\n"
        + f"Filename: {safe_filename}\n\n"
        + "Extracted text:\n"
        + f"{document_text}\n"
        + "\nIf the supplier's invoice number is not legible, return an "
        "empty string for invoice_ref (\"\") — NEVER invent or guess one.\n"
    )


# ---------------------------------------------------------------------------
# LLM transport
# ---------------------------------------------------------------------------


async def call_llm(
    system_prompt: str,
    user_message: str,
    *,
    max_tokens: int | None = None,
    timeout: float | None = None,
    temperature: float = 0.0,
) -> str:
    """Call the OpenAI-compatible LLM endpoint and return the raw content.

    Raises :class:`LLMError` when the endpoint is unreachable or the
    response shape is unexpected — never a raw httpx exception.

    F69: the advice harness passes its own keyword-only budget. The
    defaults keep the transaction path exactly as it was — ``LLM_MAX_TOKENS``
    (2048), ``LLM_TIMEOUT`` and temperature 0.
    """
    payload = {
        "model": llm_cfg.get_model(),
        "temperature": temperature,
        "max_tokens": LLM_MAX_TOKENS if max_tokens is None else max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
    }

    try:
        response = await llm_vault.post_chat(
            llm_cfg.get_api_url(),
            payload,
            timeout=LLM_TIMEOUT if timeout is None else timeout,
            api_key=llm_cfg.get_api_key(),
        )
        response.raise_for_status()
        data = response.json()
        choice = data["choices"][0]
        content = choice["message"]["content"]
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length" or not str(content).strip():
            logger.warning(
                "LLM returned finish_reason=%s content_chars=%d usage=%s",
                finish_reason,
                len(str(content)),
                data.get("usage"),
            )
        return str(content).strip()
    except (llm_vault.LLMTransportError, httpx.HTTPError) as exc:
        logger.error("Orchestrator LLM API call failed: %s", exc)
        raise LLMError(f"LLM API error: {exc}") from exc
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.error("Unexpected LLM response format: %s", exc)
        raise LLMError(f"LLM returned an unexpected response format: {exc}") from exc


def _parse_llm_json(raw: str) -> dict[str, Any]:
    """Parse the LLM's JSON output, stripping fences and common artifacts."""
    text = raw.strip()

    # Strip markdown code fences
    if text.startswith("```"):
        text = text[text.index("\n") + 1:] if "\n" in text else text[3:]
    if text.endswith("```"):
        text = text[: text.rindex("```")].strip()

    # Remove trailing commas (common LLM artifact)
    text = text.replace(",}", "}").replace(",]", "]")

    # Strip leading garbage before the first {
    brace_pos = text.find("{")
    if brace_pos > 0:
        text = text[brace_pos:]

    try:
        result = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM response is not valid JSON: {exc}") from exc
    if not isinstance(result, dict):
        raise LLMError(f"LLM response is not a JSON object: {raw[:200]!r}")
    return result


# ---------------------------------------------------------------------------
# Fact helpers
# ---------------------------------------------------------------------------

_DATE_FACT_FIELDS = (
    "transfer_date",
    "receipt_date",
    "invoice_date",
    "payment_date",
    "pay_date",
    "period_end_date",
    "opening_date",
    "start_date",
    "end_date",
    "purchase_date",
)


def _derive_effective_date(facts: Any) -> date | None:
    """Best-effort business date for the draft, from date-carrying facts."""
    for attr in _DATE_FACT_FIELDS:
        value = getattr(facts, attr, None)
        if isinstance(value, date):
            return value
    return None


def _derive_contact_identity(
    skill_id: str, facts: Any
) -> tuple[str | None, str | None, str | None]:
    """(name, email, vat_number) for the contact-bearing skills.

    Contract F29: the counterparty name comes from the skill's own fact
    field — ``supplier_name`` for supplier-invoice/supplier-payment,
    ``customer_name`` for sales-invoice/customer-receipt (the exact F4
    field names).  Email/VAT pass through when a facts model carries them.
    """
    fields = CONTACT_NAME_FACT_FIELDS.get(skill_id)
    if not fields:
        return None, None, None
    name: str | None = None
    for field in fields:
        value = getattr(facts, field, None)
        if isinstance(value, str) and value.strip():
            name = value.strip()
            break
    if not name:
        return None, None, None

    def _first(candidates: tuple[str, ...]) -> str | None:
        for field in candidates:
            value = getattr(facts, field, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    return name, _first(CONTACT_EMAIL_FACT_FIELDS), _first(CONTACT_VAT_FACT_FIELDS)


#: The facts field carrying the supplier's own invoice number (F48).
DOCUMENT_REFERENCE_FACT_FIELD = "invoice_ref"


def _document_reference(facts: Any) -> str | None:
    """The extracted supplier invoice number, or None when none was read.

    Extracted values only — never guessed.  A blank/whitespace value means
    the number could not be read, so it is stored as NULL (F48).
    """
    value = getattr(facts, DOCUMENT_REFERENCE_FACT_FIELD, None)
    if not isinstance(value, str):
        return None
    reference = " ".join(value.split())
    return reference[:64] or None


#: The human noun for an uploaded document, per skill (Contract F49).
#: Anything not listed is a "bill" — still a fact-shaped word, never text.
DOCUMENT_NOUN_BY_SKILL: dict[str, str] = {
    "supplier-invoice": "invoice",
    "sales-invoice": "invoice",
    "customer-receipt": "receipt",
    "card-purchase": "receipt",
}

#: Fallback noun for a document whose skill has no dedicated word (F49).
DOCUMENT_DEFAULT_NOUN = "bill"

#: Longest a ledger description may be (Contract F49; chat keeps 300).
DOCUMENT_DESCRIPTION_CHAR_LIMIT = 120

#: Longest the first-line fallback may be (Contract F49).
DOCUMENT_FIRST_LINE_CHAR_LIMIT = 80


def _collapse_whitespace(value: str) -> str:
    """One line of single-spaced text — no newlines, ever (F49)."""
    return " ".join(value.split())


def _truncate_on_word(value: str, limit: int) -> str:
    """``value`` cut to ``limit`` chars, on a word boundary when it can (F49).

    A ledger row cut mid-word reads as damage (``..., 01 Oc``); cutting at
    the last space keeps it legible, but never at the cost of most of the
    budget — a single very long "word" is cut where it has to be.
    """
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    cut = value[:limit]
    head = cut.rsplit(" ", 1)[0]
    return head if len(head) >= limit // 2 else cut


def _document_description(
    skill_id: str,
    *,
    contact_name: str | None = None,
    reference: str | None = None,
    effective_date: date | None = None,
    text: str = "",
) -> str:
    """A ledger description a human can read (Contract F49).

    Built from the extracted FACTS — ``<contact> <noun> [<reference>],
    <date>``, e.g. ``Jersey Telecom invoice JT-2026-8841, 12 Nov 2026`` —
    never from the OCR blob.  With no contact known, the first non-empty
    line of the extracted text is used instead (80 chars at most).  The
    result is whitespace-collapsed, capped at
    :data:`DOCUMENT_DESCRIPTION_CHAR_LIMIT`, and never empty: the skill id
    is the last resort.
    """
    noun = DOCUMENT_NOUN_BY_SKILL.get(skill_id, DOCUMENT_DEFAULT_NOUN)
    name = _collapse_whitespace(contact_name or "")
    if name:
        # The tail is fixed; the NAME is what gives way when the row is
        # capped. A long (often OCR-mangled) name must not push the
        # invoice number and the date out of the description — those are
        # the two things that make the row identifiable (F49).
        tail_parts = [noun]
        reference = _collapse_whitespace(reference or "")
        if reference:
            tail_parts.append(reference)
        tail = " ".join(tail_parts)
        if effective_date is not None:
            # Same shape the api prints elsewhere (%d %b %Y).
            tail += f", {effective_date.strftime('%d %b %Y')}"
        room = DOCUMENT_DESCRIPTION_CHAR_LIMIT - len(tail) - 1
        name = _truncate_on_word(name, room).rstrip()
        description = f"{name} {tail}" if name else tail
    else:
        first_line = next(
            (
                _collapse_whitespace(line)
                for line in (text or "").splitlines()
                if line.strip()
            ),
            "",
        )
        description = first_line[:DOCUMENT_FIRST_LINE_CHAR_LIMIT]
    description = _collapse_whitespace(description)[
        :DOCUMENT_DESCRIPTION_CHAR_LIMIT
    ].strip()
    return description or skill_id


async def _entity_currency(db: Any, scope_id: uuid.UUID | None) -> str:
    """The entity's currency for a message to the user (GBP when none)."""
    if scope_id is None:
        return "GBP"
    try:
        entity = await db.get(Entity, scope_id)
    except Exception:  # noqa: BLE001 — wording must never fail the turn
        return "GBP"
    stored = getattr(entity, "currency", None)
    if isinstance(stored, str) and stored.strip():
        return stored
    return "GBP"


def _format_money(pence: int | None, currency: str | None = None) -> str:
    """Integer minor units as the entity's money for a human message."""
    if pence is None:
        return "amount unknown"
    from src.services.currency import format_money

    return format_money(pence, currency)


async def _find_duplicate_document(
    db: Any,
    contact_id: uuid.UUID,
    document_reference: str,
    exclude_id: uuid.UUID | None = None,
) -> Transaction | None:
    """The oldest draft/posted entry with this supplier's invoice number.

    ``exclude_id`` skips the entry being posted: a draft is a draft/posted
    row with this very pair, so without it every entry would duplicate
    itself.
    """
    query = select(Transaction).where(
        Transaction.contact_id == contact_id,
        Transaction.document_reference == document_reference,
        Transaction.status.in_(("draft", "posted")),
    )
    if exclude_id is not None:
        query = query.where(Transaction.id != exclude_id)
    result = await db.execute(
        query.order_by(Transaction.created_at).limit(1)
    )
    existing = result.scalar_one_or_none()
    return existing if isinstance(existing, Transaction) else None


async def _resolve_contact(
    db: Any,
    skill_id: str,
    facts: Any,
    *,
    name: str | None = None,
    entity_id: uuid.UUID | None = None,
) -> tuple[Any, bool] | None:
    """Find-or-create the counterparty contact — never blocks the draft.

    Returns ``(contact, created)`` or ``None`` (skill without a party name,
    or a contact-service failure).  A failure is logged as a warning and
    degrades to a draft WITHOUT a contact: the drop is best-effort, the
    transaction is not negotiable.

    ``name`` overrides the name derived from the facts (Contract F50): the
    capture said "Ryman Ltd" and the card is "Ryman", so the name that is
    looked up is the one that exists — an exact lookup, not a merge.

    ``entity_id`` is the company the capture books to (issue #6): the card
    is found or created in THAT company's own book, never attached to
    another company's card.
    """
    derived_name, email, vat_number = _derive_contact_identity(skill_id, facts)
    name = name or derived_name
    if not name:
        return None
    contact_type = CONTACT_TYPE_BY_SKILL.get(skill_id, "supplier")
    try:
        return await ContactService.find_or_create(
            db,
            name,
            email=email,
            vat_number=vat_number,
            type=contact_type,
            entity_id=entity_id,
        )
    except Exception as exc:  # noqa: BLE001 — degrade, never block the draft
        logger.warning(
            "Contact auto-creation failed for %r (%s: %s) — continuing "
            "without a contact",
            name,
            exc.__class__.__name__,
            exc,
        )
        try:
            # A failed statement aborts the surrounding transaction on
            # Postgres; clear it so the draft still commits.
            await db.rollback()
        except Exception:  # best-effort recovery only
            logger.warning("Contact auto-creation rollback failed", exc_info=True)
        return None


def _same_capture_name(captured: str, stored: str) -> bool:
    """Is this the exact capture find-or-create already resolves today?

    The F29 name lookup is ``lower(Contact.name) == lower(captured)`` — case
    only.  A name that matches that way is "the same card" and must keep
    today's behaviour (attach silently, ``created: false``); anything looser
    (a legal suffix, odd spacing, punctuation) is the new F50 path.
    """
    return (captured or "").strip().lower() == (stored or "").strip().lower()


async def _find_similar_contacts(
    db: Any,
    name: str,
    contact_type: str | None = None,
    entity_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Existing cards the captured name looks like, best first (F50).

    A read-only convenience on top of the F29 find-or-create, so it is
    best-effort: a lookup that fails (or a session that cannot answer)
    degrades to "nothing similar" — i.e. exactly today's behaviour — rather
    than blocking a capture the user needs.

    ``entity_id`` keeps the near-duplicate question inside the company's own
    book (issue #6): the UK company's Ryman is not "your existing card" on a
    US bill.
    """
    try:
        return await ContactService.find_similar(
            db, name, limit=3, contact_type=contact_type, entity_id=entity_id
        )
    except Exception as exc:  # noqa: BLE001 — the draft matters more
        logger.warning(
            "Similar-contact lookup failed for %r (%s: %s) — resolving the "
            "counterparty as before",
            name,
            exc.__class__.__name__,
            exc,
        )
        return []


# ---------------------------------------------------------------------------
# Query mode (Contract F29) — deterministic, read-only answers
# ---------------------------------------------------------------------------


async def _answer_trial_balance(
    db: Any,
    scope_id: uuid.UUID | None,
    facts: QueryFacts,
    query_type: str,
) -> OrchestrateResult:
    """Trial balance (and the single-account variant) from the report engine.

    Amounts stay INTEGER PENCE in the payload — the UI formats them.
    """
    ledger = await get_ledger_for_entity(db, scope_id)
    report = await generate_tb(
        db,
        ledger,
        as_at=datetime.now(UTC).date(),
        entity_id=scope_id,
    )
    rows = list(report.get("accounts") or [])
    as_at = report.get("as_at")
    as_at_value = as_at.isoformat() if isinstance(as_at, date) else None

    if query_type == "account_balance":
        code = (facts.account_code or "").strip()
        row = next((r for r in rows if r.get("code") == code), None)
        if row is None and code:
            # Not on the TB yet — the account exists but has no postings:
            # answer a zero balance instead of a misleading error.
            account = await CoaService.get_account_by_code(
                db, code, entity_id=scope_id
            )
            if account is not None:
                row = {
                    "code": account.code,
                    "name": account.name,
                    "class": f"{account.category} ({account.type})",
                    "balance": 0,
                    "debit": 0,
                    "credit": 0,
                }
        if row is None:
            return OrchestrateResult.failure(
                "account_not_found",
                f"account code {code!r} is not on the trial balance"
                if code
                else "account_balance needs an account_code",
            )
        return OrchestrateResult.answer(
            "account_balance",
            {
                "account": row,
                "trial_balance": [row],
                "total_debits": row.get("debit", 0),
                "total_credits": row.get("credit", 0),
                "as_at": as_at_value,
            },
        )

    return OrchestrateResult.answer(
        "trial_balance",
        {
            "trial_balance": rows,
            "total_debits": report.get("total_debits", 0),
            "total_credits": report.get("total_credits", 0),
            "as_at": as_at_value,
        },
    )


async def _answer_query(
    db: Any,
    facts_raw: Any,
    scope_id: uuid.UUID | None,
) -> OrchestrateResult:
    """Answer a read-only question with DETERMINISTIC data (Contract F29).

    The LLM only classified the question into a ``query_type``; every
    figure below comes from the report engine / COA / contacts /
    transaction services, in INTEGER PENCE.  Nothing is drafted or posted.
    """
    if not isinstance(facts_raw, Mapping):
        return OrchestrateResult.failure(
            "invalid_response", "LLM response is missing a 'facts' object"
        )
    try:
        facts = QueryFacts.model_validate(dict(facts_raw))
    except ValidationError as exc:
        return OrchestrateResult.failure(
            "invalid_facts", f"invalid query facts: {exc}"
        )

    query_type = facts.query_type.strip() if isinstance(facts.query_type, str) else ""
    if query_type not in QUERY_TYPES:
        return OrchestrateResult.failure(
            "invalid_query",
            f"unknown query_type {facts.query_type!r} — expected one of "
            + ", ".join(sorted(QUERY_TYPES)),
        )

    try:
        if query_type in ("trial_balance", "account_balance"):
            return await _answer_trial_balance(db, scope_id, facts, query_type)

        if query_type == "accounts":
            accounts = await CoaService.list_accounts(db, entity_id=scope_id)
            return OrchestrateResult.answer(
                "accounts",
                {
                    "accounts": [
                        {
                            "code": a.code,
                            "name": a.name,
                            "category": a.category,
                            "type": a.type,
                        }
                        for a in accounts
                    ],
                    "count": len(accounts),
                },
            )

        if query_type == "contacts":
            contacts, total = await ContactService.list_contacts(
                db, entity_id=scope_id
            )
            return OrchestrateResult.answer(
                "contacts",
                {
                    "contacts": [
                        {
                            "id": str(c.id),
                            "name": c.name,
                            "type": c.type,
                            "email": c.email,
                        }
                        for c in contacts
                    ],
                    "count": total,
                },
            )

        # pending — drafts awaiting approval, entity-scoped, pence intact
        transactions, total = await TransactionService.list_transactions(
            db, status="draft", entity_id=scope_id
        )
        return OrchestrateResult.answer(
            "pending",
            {
                "pending": [
                    {
                        "transaction_id": str(t.id),
                        "reference": t.reference,
                        "description": t.description,
                        "effective_date": (
                            t.effective_date.isoformat()
                            if isinstance(t.effective_date, date)
                            else None
                        ),
                        "total_amount": t.total_amount,
                        "postings": len(t.postings or []),
                    }
                    for t in transactions
                ],
                "count": total,
            },
        )
    except Exception as exc:  # noqa: BLE001 — a query never raises to the caller
        logger.exception(
            "Orchestrator %s query failed (%s)",
            query_type,
            exc.__class__.__name__,
        )
        # The class name and message can carry SQL, table names, paths or
        # connection details. Log them; never put them in the answer.
        return OrchestrateResult.failure(
            "query_error", "The query could not be completed."
        )


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


async def orchestrate_message(
    db: Any,
    message: str,
    history: list[dict[str, Any]] | None = None,
    llm: LLMTransport | None = None,
    entity_id: uuid.UUID | None = None,
) -> OrchestrateResult:
    """Run the classify → construct → draft pipeline for one user message.

    Returns a preview result (draft created, nothing posted), a
    deterministic query answer (Contract F29: ``status == "answer"`` with
    integer-pence ``data`` — the LLM never narrates a number), or a
    structured error.  ``llm`` is the injectable transport: an async
    callable ``(system_prompt, user_message) -> raw text``; defaults to
    :func:`call_llm`.

    Contact-bearing skills (supplier-invoice, supplier-payment,
    sales-invoice, customer-receipt) resolve-or-create their counterparty
    contact and stamp it on the draft (Contract F29) — a contact failure
    degrades to a draft without a contact, never a blocked transaction.

    ``entity_id`` (Contract F19) is the entity scope: an explicit id wins;
    otherwise the single active entity; otherwise the legacy global scope
    (NULL).  The COA resolution and the stamped draft are entity-scoped;
    more than one active entity without an explicit id fails loud as a
    structured ``ambiguous_entity`` error (never a silent global draft).
    """
    transport: LLMTransport = llm or call_llm

    # ---- 0) entity scope + COA first, so the prompt is grounded in the
    #         REAL chart of accounts (the LLM never hallucinates a code).
    try:
        scope_id: uuid.UUID | None = await resolve_entity_scope(db, entity_id)
    except AmbiguousEntityError as exc:
        return OrchestrateResult.failure("ambiguous_entity", exc.message)
    accounts = await CoaService.list_accounts(db, entity_id=scope_id)
    coa_rows = [
        {"code": a.code, "name": a.name, "category": a.category, "type": a.type}
        for a in accounts
    ]
    system_prompt = build_system_prompt(history, coa=coa_rows)

    # ---- 1) the shared classify → construct → preview path (Contract F38)
    return await _classify_and_preview(
        db,
        message,
        system_prompt=system_prompt,
        scope_id=scope_id,
        accounts=accounts,
        transport=transport,
    )


async def orchestrate_document(
    db: Any,
    text: str,
    *,
    filename: str,
    entity_id: uuid.UUID | None = None,
    history: list[dict[str, Any]] | None = None,
    llm: LLMTransport | None = None,
) -> OrchestrateResult:
    """Orchestrate ONE uploaded document (Contract F38).

    ``text`` is the text extracted by
    :func:`src.services.document_extract.extract_document_text` — the
    document itself never reaches the LLM.  Scope resolution, the COA
    grounding and the classify → construct → contact → preview path are
    EXACTLY those of :func:`orchestrate_message` (shared
    :func:`_classify_and_preview`): same prose-retry, same clarification
    passthrough, same contact auto-creation, same structured errors.  The
    draft description is composed from the extracted FACTS — supplier or
    customer name, document noun, reference when known and the date
    (Contract F49) — never the OCR text itself.

    On a preview, :attr:`OrchestrateResult.source_text` carries the first
    ~500 chars of the extracted text for the UI's "Extracted text" panel.
    """
    transport: LLMTransport = llm or call_llm

    try:
        scope_id: uuid.UUID | None = await resolve_entity_scope(db, entity_id)
    except AmbiguousEntityError as exc:
        return OrchestrateResult.failure("ambiguous_entity", exc.message)
    accounts = await CoaService.list_accounts(db, entity_id=scope_id)
    coa_rows = [
        {"code": a.code, "name": a.name, "category": a.category, "type": a.type}
        for a in accounts
    ]
    system_prompt = build_document_system_prompt(
        history, filename=filename, text=text, coa=coa_rows
    )

    result = await _classify_and_preview(
        db,
        DOCUMENT_USER_MESSAGE,
        system_prompt=system_prompt,
        scope_id=scope_id,
        accounts=accounts,
        transport=transport,
        document_text=text,
    )
    if result.status == "preview":
        result.source_text = text.strip()[:DOCUMENT_SOURCE_TEXT_CHARS]
    return result


async def _preview_chat_sale(
    db: Any,
    facts: Any,
    *,
    scope_id: uuid.UUID | None,
    contact_id: uuid.UUID | None,
    contact_obj: Any,
    contact_payload: dict[str, Any] | None,
    blocked_by_similarity: bool,
    best_similar: dict[str, Any] | None,
    captured_name: str | None,
    suggested_counterparty: dict[str, Any] | None,
) -> OrchestrateResult:
    """F57 — turn a chat-captured sale into an Invoice draft and preview it.

    The facts are ONE line (the prompt refuses to compress several). The
    invoice is created through :class:`InvoiceService`, so it carries the
    contact, the entity scope, the line's revenue account and the customer's
    PO reference (kept in ``invoices.notes`` — the only free-text field the
    document prints). The preview is ``InvoiceService.preview_invoice``,
    i.e. the SAME builder approval posts: the chat cannot show legs that the
    invoice would not post.

    Nothing is posted here, and no ``Transaction`` row is created — the
    invoice's journal is created on approval, through the invoice approval
    endpoint (the same one the panel uses).
    """
    from src.services.invoice_service import (
        InvoiceService,
        InvoiceServiceError,
        payment_terms_due_date,
    )
    from src.validators.invoice import InvoiceCreate, InvoiceLineCreate

    # The prompt's schema is ONE line, and a payload that still carries
    # ``lines`` parses as the legacy multi-line model (facts.parse_facts).
    # Normalise it here: exactly one line is the same sale; more than one is
    # the clarification the prompt is told to ask for — never a compression.
    lines = getattr(facts, "lines", None)
    if lines is not None:
        if len(lines) != 1:
            return OrchestrateResult.failure(
                "clarification",
                f"This sale has {len(lines)} line items, and the chat records "
                "exactly one per invoice. Add the extra lines in the Invoices "
                "tab, or start the invoice there (New Invoice) — I will not "
                "compress them into a single line.",
            )
        line = lines[0]
    else:
        line = facts

    if contact_id is None:
        # A sale names its customer, and an invoice cannot exist without
        # one. Ask — creating a ledger-only sale is exactly what F57 ends.
        if blocked_by_similarity and best_similar is not None:
            message = (
                f"Which customer is this? {captured_name!r} looks like your "
                f"existing card {best_similar['name']!r}. Choose that card "
                "(or type the customer's exact name) and say the sale again — "
                "I will draft the invoice for the customer you pick."
            )
        else:
            message = (
                "Who is the customer? A sale needs a customer before an "
                "invoice can be drafted — name them, or add the card in "
                "Contacts first."
            )
        return OrchestrateResult.failure("clarification", message)

    issue_date = facts.invoice_date
    if facts.due_date is not None:
        due_date = facts.due_date
    else:
        due_date = payment_terms_due_date(
            issue_date, getattr(contact_obj, "payment_terms", None)
        )
    if due_date < issue_date:
        return OrchestrateResult.failure(
            "invalid_facts",
            f"the due date {due_date.isoformat()} is before the invoice date "
            f"{issue_date.isoformat()}",
        )

    # The customer's own PO reference — never our invoice number, which the
    # system issues at approval. The document's only free-text block is the
    # notes, so that is where it is kept (and printed).
    po_ref = (facts.invoice_ref or "").strip()
    notes = f"Customer PO: {po_ref}" if po_ref else None

    vat_rate = getattr(line.vat_rate, "value", line.vat_rate)
    # A sale of nothing is not a sale. The old constructor refused it with a
    # ConstructorError; without this guard the zero legs fail inside the
    # posting builder (a pydantic error nobody converts) and leave an
    # unpostable draft behind.
    if not isinstance(line.net_pence, int) or line.net_pence <= 0:
        from src.services.currency import symbol_for

        symbol = symbol_for(await _entity_currency(db, scope_id))
        return OrchestrateResult.failure(
            "invalid_amount",
            "A sale needs a positive net amount — say how much it was for "
            f"(e.g. {symbol}1,000) and try again.",
        )
    data = InvoiceCreate(
        contact_id=contact_id,
        entity_id=scope_id,
        issue_date=issue_date,
        due_date=due_date,
        # F64-3: a sale captured in another currency carries the caller's
        # rate; without one the invoice is refused by name.
        currency=getattr(facts, "currency", None),
        exchange_rate=getattr(facts, "exchange_rate", None),
        lines=[
            InvoiceLineCreate(
                description=line.description,
                quantity=1,
                unit_price=line.net_pence,
                vat_rate=vat_rate,
                # F63-4c — a US sale names the STATE the user gave; the
                # resolver turns it into the entity's registration and
                # refuses a state the entity is not registered in, so the
                # assistant can ask rather than guess.
                tax_state=getattr(line, "tax_state", None),
                revenue_account_code=line.revenue_account_code,
            )
        ],
        notes=notes,
    )

    try:
        invoice = await InvoiceService.create_invoice(db, data)
    except InvoiceServiceError as exc:
        return OrchestrateResult.failure(
            exc.error_type or "invoice_error", exc.message
        )

    try:
        preview = await InvoiceService.preview_invoice(db, invoice.id)
    except InvoiceServiceError as exc:
        # A draft whose posting is already impossible (an account code not
        # in this entity's COA) must not linger in the panel: discard it and
        # report the reason.
        try:
            await InvoiceService.reject_invoice(db, invoice.id)
        except Exception:  # noqa: BLE001 — the refusal is the result
            logger.warning(
                "could not discard unusable invoice draft %s", invoice.id,
                exc_info=True,
            )
        return OrchestrateResult.failure(
            exc.error_type or "invoice_error", exc.message
        )

    legs = [
        PreviewLeg(
            code=leg["account_code"],
            name=leg["account_name"],
            account_class=leg.get("account_class", ""),
            debit_pence=leg["debit_pence"],
            credit_pence=leg["credit_pence"],
            description=leg["description"] or "",
        )
        for leg in preview["legs"]
    ]

    return OrchestrateResult.preview(
        transaction_id=None,
        invoice_id=invoice.id,
        skill_id="sales-invoice",
        legs=legs,
        total_pence=preview["total"],
        formance_preview=[],
        contact=contact_payload,
        counterparty_required=False,
        suggested_counterparty=suggested_counterparty,
    )


async def _classify_and_preview(
    db: Any,
    user_message: str,
    *,
    system_prompt: str,
    scope_id: uuid.UUID | None,
    accounts: list[Any],
    transport: LLMTransport,
    description: str | None = None,
    document_text: str | None = None,
) -> OrchestrateResult:
    """The shared classify → construct → contact → preview path (F38).

    Used by :func:`orchestrate_message` (``description`` defaults to the
    message) and :func:`orchestrate_document` (``document_text`` is the
    extracted text, used only to build a facts-based description — F49).
    The LLM only ever classifies/extracts facts here; every amount, account
    code and posting leg is deterministic (F4 constructors, F6 pipeline).
    """
    # ---- 1) LLM classify + extract (never constructs money math) ---------
    try:
        raw = await transport(system_prompt, user_message)
    except LLMError as exc:
        return OrchestrateResult.failure("llm_unreachable", str(exc))
    except Exception as exc:  # noqa: BLE001 — injected transports raise raw errors
        return OrchestrateResult.failure(
            "llm_error", f"LLM transport failed: {exc.__class__.__name__}: {exc}"
        )
    try:
        payload = _parse_llm_json(raw)
    except LLMError as first_exc:
        # deepseek-flash occasionally answers in prose instead of JSON —
        # one bounded retry with an explicit JSON-only nudge (Contract F35).
        retry_prompt = (
            system_prompt
            + "\n\nIMPORTANT: respond with NOTHING but the JSON object "
            "(no prose, no markdown)."
        )
        try:
            raw = await transport(retry_prompt, user_message)
            payload = _parse_llm_json(raw)
        except LLMError as exc:
            return OrchestrateResult.failure(
                "invalid_response", f"{first_exc} (retry: {exc})"
            )
        except Exception as exc:  # noqa: BLE001 — injected transports
            return OrchestrateResult.failure(
                "llm_error",
                f"LLM retry failed: {exc.__class__.__name__}: {exc}",
            )

    skill_id = payload.get("skill_id")
    if not skill_id:
        clarification = payload.get("clarification")
        if clarification:
            return OrchestrateResult.failure("clarification", str(clarification))
        return OrchestrateResult.failure(
            "invalid_response",
            "LLM returned neither a skill_id nor a clarification",
        )

    # ---- 1b) QUERY mode (Contract F29) — handled BEFORE the constructor
    #          path: a question is answered from the real data, never
    #          drafted, and never computed by the LLM.
    if skill_id == QUERY_SKILL_ID:
        return await _answer_query(db, payload.get("facts"), scope_id)

    # ---- 2) parse_facts (pydantic, F4) — invalid -> structured error -----
    if skill_id not in CONSTRUCTORS:
        return OrchestrateResult.failure("unknown_skill", f"unknown skill id {skill_id!r}")
    facts_raw = payload.get("facts")
    if not isinstance(facts_raw, Mapping):
        return OrchestrateResult.failure(
            "invalid_response", "LLM response is missing a 'facts' object"
        )
    try:
        facts = parse_facts(skill_id, facts_raw)
    except ConstructorError as exc:
        return OrchestrateResult.failure("invalid_facts", str(exc))

    # ---- 3) constructor = CONSTRUCTORS[skill_id] (F4) ---------------------
    # F57: a sales-invoice does NOT take the ledger-only branch. It becomes
    # an Invoice draft (below), whose approval numbers and posts it — one
    # sale, one document, one number. Every other skill constructs a journal
    # exactly as before.
    entry = None
    legs: list[PreviewLeg] = []
    postings: list[PostingCreate] = []
    leg_account_ids: list[uuid.UUID] = []
    nature_account_ids: list[uuid.UUID] = []
    if skill_id != "sales-invoice":
        try:
            codes = resolve_from_coa(
                [
                    {
                        "code": a.code,
                        "name": a.name,
                        "category": a.category,
                        "type": a.type,
                    }
                    for a in accounts
                ]
            )
            # F63-5 — the preview's Formance asset is the BOOK's currency,
            # not a fixed GBP. No scoped entity (the legacy "main" ledger)
            # is GBP. Only a string counts: a stubbed/absent entity must not
            # turn a Money field into a Mock.
            currency = "GBP"
            if scope_id is not None:
                entity = await db.get(Entity, scope_id)
                stored = getattr(entity, "currency", None)
                if isinstance(stored, str) and stored.strip():
                    # The posting path uppercases the base currency; the
                    # preview must name the same Formance asset.
                    currency = stored.strip().upper()
            entry = construct(skill_id, facts, codes, currency=currency)
        except ConstructorError as exc:
            return OrchestrateResult.failure("constructor_error", str(exc))

        # ---- 4) resolve account codes via the COA -> PostingCreate rows ---
        for leg in entry.legs:
            account = await CoaService.get_account_by_code(
                db, leg.account, entity_id=scope_id
            )
            if account is None:
                return OrchestrateResult.failure(
                    "constructor_error",
                    f"account code {leg.account!r} is not in the chart of accounts",
                )
            postings.append(
                PostingCreate(
                    account_id=account.id,
                    debit_amount=leg.debit_amount,
                    credit_amount=leg.credit_amount,
                    description=leg.description,
                )
            )
            leg_account_ids.append(account.id)
            if account.category in ("Expense", "Revenue"):
                nature_account_ids.append(account.id)
            legs.append(
                PreviewLeg(
                    code=leg.account,
                    name=account.name,
                    account_class=leg.account_class,
                    debit_pence=leg.debit_amount,
                    credit_pence=leg.credit_amount,
                    description=leg.description,
                )
            )

    total_pence = (
        sum(leg.debit_amount for leg in entry.legs) if entry is not None else 0
    )
    # Chat keeps its description (the message, 300 chars).  A document's
    # description is composed from its facts AFTER the contact is resolved
    # (Contract F49).
    if document_text is None:
        description_text = (
            description if description is not None else user_message
        ).strip()[:300] or skill_id
    else:
        description_text = ""

    # ---- 5) contact auto-creation (Contract F29) with a near-duplicate
    #         guard (Contract F50).  The OCR'd variant of a supplier we
    #         already have — "RYMAN STATIONERY" for "Ryman" — must not become
    #         a second card: creation is refused and the preview asks, with
    #         the card we have proposed.  A name that IS the existing one
    #         (after case/spacing/punctuation/legal form) still attaches
    #         silently, exactly as today; a genuinely different name —
    #         "Ryder" is not "Ryman" — is created as today.
    #
    #         Two cards can be equally close ("Ryman" and "Ryman Ltd" both
    #         equal a capture of "Ryman Ltd").  Attaching to whichever sorts
    #         first picks the wrong twin in silence — worse than asking —
    #         so an equally-close tie is asked about too, unless the capture
    #         names one of them exactly.
    captured_name = _derive_contact_identity(skill_id, facts)[0]
    contact_type = CONTACT_TYPE_BY_SKILL.get(skill_id, "supplier")
    similar_contacts: list[dict[str, Any]] = (
        await _find_similar_contacts(
            db, captured_name, contact_type, entity_id=scope_id
        )
        if captured_name
        else []
    )
    best_similar: dict[str, Any] | None = similar_contacts[0] if similar_contacts else None
    equally_close = [c for c in similar_contacts if c["score"] >= 1.0]
    exact_similar: dict[str, Any] | None = next(
        (c for c in equally_close if _same_capture_name(captured_name or "", c["name"])),
        None,
    )
    blocked_by_similarity = bool(
        best_similar is not None
        and SIMILAR_CONTACT_THRESHOLD <= best_similar["score"] < 1.0
    ) or (exact_similar is None and len(equally_close) > 1)
    resolved_contact: tuple[Any, bool] | None = None
    if not blocked_by_similarity:
        attach_name: str | None = None
        # Same name up to case/spacing/punctuation/legal form: look up the
        # name that exists ("Ryman"), not the OCR'd variant ("Ryman Ltd"),
        # so find-or-create finds instead of creating.  A plain case
        # difference is today's exact capture and is left untouched.
        if exact_similar is None and len(equally_close) == 1:
            attach_name = equally_close[0]["name"]
        resolved_contact = await _resolve_contact(
            db, skill_id, facts, name=attach_name, entity_id=scope_id
        )
    contact_payload: dict[str, Any] | None = None
    contact_id: uuid.UUID | None = None
    if resolved_contact is not None:
        contact_obj, contact_created = resolved_contact
        candidate_id = getattr(contact_obj, "id", None)
        if isinstance(candidate_id, uuid.UUID):
            contact_id = candidate_id
        contact_payload = {
            "id": str(candidate_id),
            "name": getattr(contact_obj, "name", None),
            "created": bool(contact_created),
        }

    # ---- 5b) the same bill twice? (F48) A supplier-invoice entry carries
    #          the supplier's own number; the same number for the same
    #          supplier in draft or posted IS the same bill, so the second
    #          capture is refused BEFORE any draft exists.
    #
    #          Only a RESOLVED supplier is checked.  While F50 is asking
    #          "Ryman or Ryman Stationery?", the card is the human's to
    #          choose: refusing the entry against a card nobody picked would
    #          block a legitimate first bill at a supplier the capture only
    #          resembled.  Once the counterparty is attached, the posting
    #          gate runs the same check against the card that was chosen.
    document_reference = (
        _document_reference(facts) if skill_id == "supplier-invoice" else None
    )
    duplicate_contact_id = contact_id
    if (
        skill_id == "supplier-invoice"
        and duplicate_contact_id is not None
        and document_reference is not None
    ):
        existing = await _find_duplicate_document(
            db, duplicate_contact_id, document_reference
        )
        if existing is not None:
            existing_currency = await _entity_currency(db, scope_id)
            return OrchestrateResult.failure(
                "duplicate_document",
                (
                    f"Invoice {document_reference} for this supplier is "
                    f"already recorded as transaction {existing.id} "
                    f"({_format_money(existing.total_amount, existing.currency or existing_currency)}, "
                    f"{existing.status}); no new draft was created."
                ),
                transaction_id=existing.id,
            )

    # ---- 5c) counterparty still missing? A purchase or a sale names its
    #          other side (F46). The draft is kept, so nothing the user said is
    #          lost, but the preview asks — with the usual answer proposed.
    #          F50: when a near-duplicate blocked creation, the proposed
    #          answer is the existing card ("Ryman"), not the last supplier
    #          on the account — the question is "is this Ryman?", not "who
    #          was this?".
    counterparty_required = bool(
        contact_id is None and skill_id in CONTACT_NAME_FACT_FIELDS
    )
    suggested_counterparty: dict[str, Any] | None = None
    if counterparty_required and blocked_by_similarity and best_similar is not None:
        # ``suggested_by`` tells the ask-apart from F46's "who was this?": a
        # name match is "you already have this card", not "the last 3
        # payments went there" — there are no payments behind it.
        suggested_counterparty = {
            "name": best_similar["name"],
            "uses": None,
            "suggested_by": "similar_name",
        }
    elif counterparty_required:
        suggested_counterparty = await _suggest_counterparty(
            db, nature_account_ids or leg_account_ids, scope_id
        )

    # ---- 5d) the document's description, from facts only (Contract F49)
    if document_text is not None:
        contact_name = (contact_payload or {}).get("name")
        if not contact_name:
            contact_name = _derive_contact_identity(skill_id, facts)[0]
        description_text = _document_description(
            skill_id,
            contact_name=contact_name,
            reference=_document_reference(facts),
            effective_date=_derive_effective_date(facts),
            text=document_text,
        )

    # ---- 5e) F57 — a sale captured in words becomes an INVOICE DRAFT ----
    #          One sale, one document, one number: the draft is created here
    #          (nothing is posted), its preview is the invoice's own DR/CR
    #          built by InvoiceService, and approval runs the invoice flow.
    #          No transaction is created on this path.
    if skill_id == "sales-invoice":
        return await _preview_chat_sale(
            db,
            facts,
            scope_id=scope_id,
            contact_id=contact_id,
            contact_obj=resolved_contact[0] if resolved_contact else None,
            contact_payload=contact_payload,
            blocked_by_similarity=blocked_by_similarity,
            best_similar=best_similar,
            captured_name=captured_name,
            suggested_counterparty=suggested_counterparty,
        )

    # ---- 6) draft via TransactionService.create_transaction --------------
    try:
        transaction = await TransactionService.create_transaction(
            db,
            TransactionCreate(
                description=description_text,
                contact_id=contact_id,
                # F64-3: a captured document may be foreign; the service
                # refuses one without the caller's rate (fx_rate_required).
                currency=getattr(facts, "currency", None),
                exchange_rate=getattr(facts, "exchange_rate", None),
                effective_date=_derive_effective_date(facts),
                idempotency_key=uuid.uuid4(),
                postings=postings,
                counterparty_required=counterparty_required,
                document_reference=document_reference,
            ),
            entity_id=scope_id,
        )
    except TransactionServiceError as exc:
        return OrchestrateResult.failure(
            getattr(exc, "error_type", None) or "transaction_error", exc.message
        )
    except ValueError as exc:  # pydantic validation of TransactionCreate
        return OrchestrateResult.failure("transaction_error", str(exc))

    # F64-3: a foreign capture previews the BASE legs — exactly what the
    # journal stores — so what the user is shown cannot drift from what
    # posts. Same-currency captures keep the constructor's legs untouched.
    formance_preview = entry.formance_postings if entry is not None else []
    if getattr(transaction, "exchange_rate_e8", None):
        from src.services import fx
        from src.services.transaction_service import build_formance_postings

        rate = transaction.exchange_rate_e8
        debit_indexes = [
            i for i, p in enumerate(postings) if p.debit_amount
        ]
        credit_indexes = [
            i for i, p in enumerate(postings) if p.credit_amount
        ]
        base_debits, base_credits = fx.translate_entry(
            [postings[i].debit_amount for i in debit_indexes],
            [postings[i].credit_amount for i in credit_indexes],
            rate,
        )
        base_by_index: dict[int, int] = dict(
            zip(debit_indexes, base_debits)
        ) | dict(zip(credit_indexes, base_credits))
        base_postings: list[PostingCreate] = [
            PostingCreate(
                account_id=p.account_id,
                debit_amount=base_by_index[i] if p.debit_amount else 0,
                credit_amount=base_by_index[i] if p.credit_amount else 0,
                description=p.description,
            )
            for i, p in enumerate(postings)
        ]
        legs = [
            PreviewLeg(
                code=leg.code,
                name=leg.name,
                account_class=leg.account_class,
                debit_pence=base_postings[i].debit_amount,
                credit_pence=base_postings[i].credit_amount,
                description=leg.description,
            )
            for i, leg in enumerate(legs)
        ]
        total_pence = sum(base_debits)
        formance_preview = build_formance_postings(
            base_postings,
            currency=currency,
            codes={a.id: a.code for a in accounts},
        )

    # ---- 7) PREVIEW (nothing posted) --------------------------------------
    similar_payload: list[dict[str, Any]] | None = None
    if blocked_by_similarity and similar_contacts:
        # JSON-safe: the id goes out as a string, like every other id.
        similar_payload = [
            {**candidate, "id": str(candidate["id"])}
            for candidate in similar_contacts
        ]

    return OrchestrateResult.preview(
        transaction_id=transaction.id,
        skill_id=skill_id,
        legs=legs,
        total_pence=total_pence,
        formance_preview=formance_preview,
        contact=contact_payload,
        counterparty_required=counterparty_required,
        suggested_counterparty=suggested_counterparty,
        similar_contacts=similar_payload,
    )


class ApprovalRequiredError(Exception):
    """Posting needs an approved approval request first.

    Carries what the caller needs to say next, not just an id: how many
    decisions the request needs, and whether the requester is the only person
    who can give one. Without that the assistant can only report a wall.
    """

    def __init__(
        self,
        approval_id: uuid.UUID,
        *,
        levels: int = 1,
        solo_approver: bool = False,
    ) -> None:
        self.approval_id = approval_id
        self.levels = max(1, int(levels))
        self.solo_approver = bool(solo_approver)
        self.status_code = 409
        super().__init__(
            f"posting requires approval request {approval_id} to be approved"
        )


class SystemActorRequiredError(Exception):
    """A posting reached the gate with no actor and no recorded system context.

    ``approve_entry(user_id=None)`` used to return before every check — a
    silent bypass of the counterparty, duplicate and approval gates. A
    no-actor posting is allowed only when the caller states, explicitly, why
    it is a system action (``system_reason``); otherwise it is refused here,
    before anything is read or posted.
    """

    status_code = 409
    error_type = "system_actor_required"

    def __init__(self, transaction_id: uuid.UUID) -> None:
        self.transaction_id = transaction_id
        super().__init__(
            f"posting transaction {transaction_id} needs an authenticated "
            "actor: pass user_id, or an explicit system_reason for a "
            "genuine system posting. An anonymous call is refused rather "
            "than silently skipping the approval gate."
        )


class DuplicateDocumentError(Exception):
    """This bill is already in the book (F48).

    Raised at posting when the draft carries a supplier invoice number that
    an existing draft or posted entry already has for the same card — the
    moment the pair becomes complete, because a capture that had to ask
    "which supplier?" only learns the answer then.
    """

    def __init__(
        self,
        transaction_id: uuid.UUID,
        existing_id: uuid.UUID,
        document_reference: str,
    ) -> None:
        self.transaction_id = transaction_id
        self.existing_id = existing_id
        self.document_reference = document_reference
        self.status_code = 409
        super().__init__(
            f"invoice {document_reference} for this supplier is already "
            f"recorded as transaction {existing_id}; this entry is not a "
            "second bill"
        )


class CounterpartyRequiredError(Exception):
    """A purchase or a sale cannot post without naming its other side.

    Carries the counterparty this account is usually paid to, so the caller can
    ask a question with an answer in it rather than a blank demand.
    """

    def __init__(
        self,
        transaction_id: uuid.UUID,
        suggestion: dict[str, Any] | None = None,
    ) -> None:
        self.transaction_id = transaction_id
        self.suggestion = suggestion
        self.status_code = 422
        if suggestion:
            hint = (
                f"the usual counterparty here is {suggestion['name']!r} "
                f"({suggestion['uses']} past payment(s))"
            )
        else:
            hint = "no previous counterparty on these accounts"
        super().__init__(
            "this entry has an expense or revenue line and no counterparty: "
            f"name who it was with, or 'cash'. Suggestion — {hint}."
        )


async def _posting_account_ids(db: Any, transaction: Any) -> list[uuid.UUID]:
    """The accounts whose history suggests a counterparty.

    Expense and revenue accounts, not the bank leg: "who was the phone bill
    from?" is answered by past phone bills, not by whatever was paid last from
    the bank — that is how a phone bill ended up being offered "Cash".

    Best-effort by design: a suggestion is never worth failing a refusal for.
    """
    from src.models.account import Account
    from src.models.transaction import Posting

    try:
        stmt = (
            select(Posting.account_id, Account.category)
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == transaction.id)
        )
        rows = (await db.execute(stmt)).all()
        nature = [
            row[0] for row in rows if row[1] in ("Expense", "Revenue")
        ]
        return nature or [row[0] for row in rows]
    except Exception:  # noqa: BLE001
        logger.warning("posting account lookup failed", exc_info=True)
        return []


async def _suggest_counterparty(
    db: Any, account_ids: list[uuid.UUID], entity_id: uuid.UUID | None
) -> dict[str, Any] | None:
    """The counterparty this account is usually paid to (or paid by)."""
    from src.services.contact_service import suggest_counterparty

    try:
        return await suggest_counterparty(db, account_ids, entity_id=entity_id)
    except Exception:  # noqa: BLE001 — a suggestion is never worth a failure
        logger.warning("counterparty suggestion failed", exc_info=True)
        return None


async def _enforce_approval(
    db: Any,
    transaction: Any,
    user_id: uuid.UUID | None,
    *,
    system_reason: str | None = None,
    require_actor: bool = True,
) -> None:
    """Refuse to post above the auto-approval threshold without approval.

    The gate was defined but never mounted (review finding 19). Below £500
    nothing changes; at or above it the post needs an approved
    ApprovalRequest linked to the transaction. One is created (pending) on
    the first attempt so the caller has an id to approve.

    It also refuses a post with no counterparty on a row that has an expense
    or revenue leg (Contract F46): a purchase or a sale names its other side,
    and the draft cannot be committed without one. Journals — depreciation,
    accruals, VAT, opening balances — have no expense/revenue leg and pass.

    A caller with no ``user_id`` must state a ``system_reason``: an anonymous
    call used to return here, silently skipping every check below. Without an
    explicit system context the post is refused with
    :class:`SystemActorRequiredError` — no actor means no attribution, and no
    attribution means no posting.

    A stated system context is an attribution bypass for the THRESHOLD only
    (a batch has no actor to raise a request for), and it is honoured only
    after the counterparty and duplicate-document gates have run: a system
    reason can no longer skip every posting control. The threshold bypass is
    a known residual for the legacy internal callers; every HTTP route and the
    chat tool executor pass a real ``user_id`` and therefore take the full
    gate. (Removing the string bypass entirely is a cross-file change: the
    invoice service and its system tests still call it.)
    """
    from src.models.approval import ApprovalRequest
    from src.services.approval_service import AUTO_APPROVE_THRESHOLD, ApprovalService
    from src.validators.approval import ApprovalCreate

    # ---- migration_mode (Contract F1) — entity-scoped cutover bypass.
    #      While a company is in migration_mode all three posting gates
    #      (approval threshold, counterparty, duplicate document) are
    #      skipped for that entity's transactions. Unscoped rows never
    #      bypass, and any lookup failure falls through to the normal gates.
    entity_id = getattr(transaction, "entity_id", None)
    if entity_id is not None:
        from src.models.entity import Entity as _Entity

        try:
            entity = await db.get(_Entity, entity_id)
            migration_mode = (
                getattr(entity, "migration_mode", False) is True
                if entity is not None
                else False
            )
        except Exception:  # noqa: BLE001 — a failed lookup never bypasses
            migration_mode = False
        if migration_mode:
            logger.info(
                "migration_mode bypass: transaction %s for entity %s",
                getattr(transaction, "id", None),
                entity_id,
            )
            return

    if user_id is None and not (system_reason or "").strip():
        # approve_entry (the public posting door) is fail-closed. ensure_approved
        # is also called by internal services whose callers predate the actor
        # migration; those keep the legacy path with a loud warning rather than
        # breaking the invoice/reconciliation/FX call graph. The HTTP routes
        # pass a real user, so this exception is not reachable externally.
        if require_actor:
            raise SystemActorRequiredError(getattr(transaction, "id", None))
        logger.warning(
            "legacy internal posting of transaction %s without an actor; "
            "the approval threshold was skipped, but the counterparty and "
            "duplicate-document gates still run (call ensure_approved with "
            "user_id or system_reason to close this)",
            getattr(transaction, "id", None),
        )
    elif user_id is None:
        logger.warning(
            "system-attributed posting of transaction %s: %s",
            getattr(transaction, "id", None),
            system_reason.strip(),
        )

    # ---- counterparty gate (F46) — before the threshold, because a missing
    #      counterparty is a question about the entry, not about its size.
    #      The requirement is the one the capturer recorded on the row:
    #      account classes cannot tell a phone bill from a payroll journal.
    if getattr(transaction, "counterparty_required", False) and not getattr(
        transaction, "contact_id", None
    ):
        account_ids = await _posting_account_ids(db, transaction)
        suggestion = await _suggest_counterparty(
            db, account_ids, getattr(transaction, "entity_id", None)
        )
        raise CounterpartyRequiredError(transaction.id, suggestion)

    # ---- the same bill twice (F48) — a capture whose supplier was asked
    #      about reaches posting with the human's chosen card on the row,
    #      which is the first moment the pair (supplier, number) is known.
    #      Checked here so that asking "which supplier?" cannot become a
    #      way to enter the bill twice, and so that every posting route
    #      (approve, /transactions/{id}/post, the chat tool executor)
    #      inherits the one gate.
    contact_id = getattr(transaction, "contact_id", None)
    document_reference = getattr(transaction, "document_reference", None)
    if isinstance(contact_id, uuid.UUID) and isinstance(document_reference, str) and document_reference:
        existing = await _find_duplicate_document(
            db, contact_id, document_reference, exclude_id=transaction.id
        )
        if existing is not None:
            raise DuplicateDocumentError(
                transaction.id, existing.id, document_reference
            )

    if user_id is None:
        # A genuine system context keeps the attribution-only bypass for the
        # THRESHOLD: a batch has no actor to raise a request for, and its
        # callers predate the actor migration. The content gates above have
        # already run — a system reason no longer skips the counterparty or
        # duplicate-document checks. Every HTTP route and the chat tool
        # executor pass a real user_id, so the externally reachable threshold
        # path is the actor path.
        return

    # F64-3: thresholds are base money, but a foreign row's total_amount is
    # the document total; translate it at the stored rate. Only a real int
    # is an amount (a stubbed transaction must not become Mock arithmetic).
    from src.services import fx

    stored_rate = getattr(transaction, "exchange_rate_e8", None)
    stored_total = getattr(transaction, "total_amount", None)
    amount = fx.translate(
        stored_total if isinstance(stored_total, int) else 0,
        stored_rate if isinstance(stored_rate, int) else None,
    )
    # A movement is a movement whatever its sign: a -£50,000 refund draft is
    # as large as a +£50,000 purchase, and `amount < threshold` used to wave
    # it straight through (SEC-F1).
    magnitude = abs(amount)
    if magnitude < AUTO_APPROVE_THRESHOLD:
        return

    result = await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.transaction_id == transaction.id)
        .order_by(ApprovalRequest.created_at.desc())
    )
    request = result.scalars().first()
    # The approval must COVER the amount being posted (SEC-F1). Checking only
    # `status == "approved"` let any approved row release any amount, and the
    # row's threshold_amount was whatever the caller sent.
    if (
        request is not None
        and request.status == "approved"
        and int(getattr(request, "threshold_amount", 0) or 0) >= magnitude
    ):
        return
    if user_id is None and request is None:
        # No actor to attribute a new request to, and no approval exists:
        # refusing is the only honest answer.
        raise ApprovalRequiredError(transaction.id)
    if request is None or request.status != "pending":
        # Missing, rejected, cancelled, or approved for too little: ask again
        # for the amount actually being posted. A request that cannot cover
        # the posting must not be re-raised forever (SEC-F1/N5).
        if user_id is None:
            raise ApprovalRequiredError(
                request.id,
                levels=request.total_levels,
                solo_approver=bool(request.solo_approver),
            )
        created = await ApprovalService.create_request(
            db,
            ApprovalCreate(
                transaction_id=transaction.id,
                threshold_amount=magnitude,
                reason="Created at posting (threshold gate)",
            ),
            user_id,
            # The request is minted in the transaction's own book: the linked
            # row is then re-checked against this scope, so a stale/foreign
            # transaction id cannot be approved through another company.
            entity_id=getattr(transaction, "entity_id", None),
        )
        if (
            created.status == "approved"
            and int(getattr(created, "threshold_amount", 0) or 0) >= magnitude
        ):
            return
        raise ApprovalRequiredError(
            created.id,
            levels=created.total_levels,
            solo_approver=created.solo_approver,
        )
    raise ApprovalRequiredError(
        request.id,
        levels=request.total_levels,
        solo_approver=bool(request.solo_approver),
    )


async def ensure_approved(
    db: Any,
    transaction_id: uuid.UUID,
    user_id: uuid.UUID | None,
    *,
    system_reason: str | None = None,
) -> None:
    """Raise :class:`ApprovalRequiredError` unless this draft may be posted.

    The public form of the threshold gate, for write paths that post through
    ``TransactionService.post_transaction`` rather than ``approve_entry``
    (the REST post route and the chat tool executor). Every posting path
    must call this: a gate that only guards one route is a suggestion.

    ``system_reason`` is the explicit acknowledgement a no-actor (internal)
    posting must give; without it a ``user_id=None`` call is refused with
    :class:`SystemActorRequiredError` instead of skipping the gate.
    """
    from src.models.transaction import Transaction as TransactionModel

    transaction = await db.get(TransactionModel, transaction_id)
    if transaction is None:
        raise TransactionNotFoundError(transaction_id)
    await _enforce_approval(
        db,
        transaction,
        user_id,
        system_reason=system_reason,
        require_actor=False,
    )


async def approve_entry(
    db: Any,
    transaction_id: uuid.UUID,
    ledger: str | None = None,
    entity_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    *,
    system_reason: str | None = None,
) -> PostResult:
    """Post a draft: assigns JE ref, mirrors to Formance, verifies parity.

    Ledger resolution NEVER consults ``get_active_ledger``: the Formance
    mirror follows the TRANSACTION's own ``entity_id`` (F18's per-row
    resolution inside ``post_transaction``), and the post-approve
    ``verify_parity`` runs on that same ledger WITH the transaction's
    entity scope — an explicit ``entity_id`` argument overrides the parity
    scope (the routes pass their resolved scope), otherwise the tx row
    decides.

    Every call goes through the gate, actor or not: ``user_id=None`` must
    name a ``system_reason`` (an internal batch/script posting) or the call
    is refused — there is no silent anonymous path.

    Raises TransactionNotFoundError / TransactionNotDraftError /
    UnbalancedTransactionError from the service layer.  If parity reports a
    drift the result is still returned with ``parity_ok=False`` — posting
    already happened and parity flags drift, it does not roll back.
    """
    from src.models.transaction import Transaction as TransactionModel

    pending = await db.get(TransactionModel, transaction_id)
    if pending is None:
        raise TransactionNotFoundError(transaction_id)
    await _enforce_approval(
        db, pending, user_id, system_reason=system_reason
    )

    transaction = await TransactionService.post_transaction(
        db, transaction_id, ledger=ledger, entity_id=entity_id
    )
    resolved_ledger = ledger or await get_ledger_for_entity(
        db, transaction.entity_id
    )
    parity_scope: uuid.UUID | None = (
        entity_id if entity_id is not None else transaction.entity_id
    )
    report: ParityReport = await verify_parity(
        db, resolved_ledger, entity_id=parity_scope
    )
    return PostResult(
        transaction=TransactionService._transaction_to_response(transaction),
        parity_ok=report.ok,
        parity_report=report,
    )


async def reject_entry(
    db: Any,
    transaction_id: uuid.UUID,
    entity_id: uuid.UUID | None = None,
    *,
    user_id: uuid.UUID | None = None,
    user_role: str | None = None,
) -> RejectResult:
    """Discard a draft. Posted/reversed rows are append-only — never deleted.

    ``entity_id`` (Contract F20) scopes the discard: a draft stamped with
    a DIFFERENT entity — including the NULL legacy scope — is refused with
    :class:`EntityScopeError` (404).  ``None`` keeps the legacy unscoped
    discard.

    ``user_id`` / ``user_role`` are the authenticated actor: a discard
    destroys a draft (and, for an invoice's journal, would orphan the
    invoice), so it is recorded in the instrument log with who did it. The
    route always supplies both; the service keeps them optional only for
    internal/legacy callers.

    Raises TransactionNotFoundError / TransactionNotDraftError from the
    service layer.
    """
    if entity_id is not None:
        draft = await TransactionService.get_transaction(db, transaction_id)
        if draft is None:
            raise TransactionNotFoundError(transaction_id)
        if draft.entity_id != entity_id:
            raise EntityScopeError(transaction_id, draft.entity_id, entity_id)
    await TransactionService.discard_draft(db, transaction_id, entity_id=entity_id)

    from src.services.instrument import log_event

    log_event(
        module="orchestrator",
        function="reject_entry",
        event="draft_rejected",
        state_snapshot={
            "transaction_id": str(transaction_id),
            "entity_id": str(entity_id) if entity_id is not None else None,
            "user_id": str(user_id) if user_id is not None else None,
            "user_role": user_role,
        },
        contract="F20-entity-scope",
        contract_held=True,
    )
    return RejectResult(transaction_id=transaction_id)
