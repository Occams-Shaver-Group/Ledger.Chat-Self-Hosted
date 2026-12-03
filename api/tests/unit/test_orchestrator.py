# /Users/johnpellew/agentic-accounting-v3/api/tests/unit/test_orchestrator.py

"""Contract F6 unit tests — orchestrator pipeline with mocked DB + LLM + Formance.

The LLM transport is an injected async callable; the DB is an AsyncMock
satisfying the CoaService/TransactionService query patterns; the Formance
mirror call and the parity verifier are patched at their module seams.
Nothing here touches a real LLM, database, or ledger.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.constructors import ConstructorError
from src.constructors.facts import FACTS_MODELS
from src.models.account import Account
from src.models.contact import Contact
from src.models.transaction import Posting, Transaction
from src.services.contact_service import ContactService
from src.services.entity_service import AmbiguousEntityError
from src.services.ledger_parity import ParityReport
from src.services.orchestrator import (
    DOCUMENT_SOURCE_TEXT_CHARS,
    DOCUMENT_TEXT_CHAR_LIMIT,
    DOCUMENT_USER_MESSAGE,
    SKILL_DESCRIPTIONS,
    EntityScopeError,
    LLMError,
    _document_description,
    approve_entry,
    build_document_system_prompt,
    build_system_prompt,
    orchestrate_document,
    orchestrate_message,
    reject_entry,
)
from src.services.transaction_service import (
    TransactionNotDraftError,
    TransactionNotFoundError,
    TransactionService,
)
from src.validators.contact import ContactResponse

NOW = datetime(2026, 10, 10, 12, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _account(code: str, name: str, category: str, type_: str) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=name,
        category=category,
        type=type_,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def coa() -> dict[str, Account]:
    return {
        "1000": _account("1000", "Bank Current", "Asset", "Bank"),
        "1001": _account("1001", "Deposit Account", "Asset", "Bank"),
        "1100": _account("1100", "Trade Debtors", "Asset", "CurrentAsset"),
        "2000": _account("2000", "Trade Creditors", "Liability", "CurrentLiability"),
        "2030": _account("2030", "PAYE/NI Payable", "Liability", "CurrentLiability"),
        "2210": _account("2210", "Output VAT", "Liability", "CurrentLiability"),
        "2220": _account("2220", "Input VAT", "Liability", "CurrentLiability"),
        "4000": _account("4000", "Sales Revenue", "Revenue", "Revenue"),
        "5000": _account("5000", "Office Expenses", "Expense", "Expense"),
        "5010": _account("5010", "Materials", "Expense", "DirectCost"),
        "6600": _account("6600", "Staff Wages", "Expense", "Expense"),
        "6610": _account("6610", "Employer NI", "Expense", "Expense"),
        "6630": _account("6630", "Pension Contributions", "Expense", "Expense"),
    }


@pytest.fixture
def mock_db(coa: dict[str, Account]) -> AsyncMock:
    """AsyncMock DB that assigns ids on flush and tracks added objects."""
    db = AsyncMock()
    db.added: list = []
    db.flush_calls = 0

    def _add(obj) -> None:
        db.added.append(obj)

    async def _flush() -> None:
        db.flush_calls += 1
        for obj in db.added:
            if isinstance(obj, Transaction) and obj.id is None:
                obj.id = uuid.uuid4()

    db.add = _add
    db.flush = _flush
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _result(*, scalar=None, scalars=None):
    """MagicMock mimicking an AsyncResult for one execute call."""
    m = MagicMock()
    m.scalar_one_or_none.return_value = scalar
    m.scalars.return_value.all.return_value = scalars if scalars is not None else []
    return m


def _contact_orm(name: str) -> Contact:
    """A fully-populated Contact ORM row (model_validate needs every field)."""
    return Contact(
        id=uuid.uuid4(),
        type="supplier",
        name=name,
        company=None,
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="GB",
        vat_number=None,
        payment_terms="Net 30",
        default_gl_account_id=None,
        currency="GBP",
        status="active",
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _contact_response(name: str) -> ContactResponse:
    return ContactResponse.model_validate(_contact_orm(name))


async def _llm_returning(raw: str):
    async def transport(system_prompt: str, user_message: str) -> str:
        return raw

    return transport


def _draft_transaction() -> Transaction:
    tx_id = uuid.uuid4()
    tx = Transaction(
        id=tx_id,
        reference=None,
        description="Supplier invoice — test",
        currency="GBP",
        status="draft",
        effective_date=date(2026, 10, 1),
        total_amount=12000,
        created_at=NOW,
        updated_at=NOW,
    )
    bank_id = uuid.uuid4()
    ap_id = uuid.uuid4()
    tx.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=ap_id,
            debit_amount=12000,
            credit_amount=0,
            created_at=NOW,
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=bank_id,
            debit_amount=0,
            credit_amount=12000,
            created_at=NOW,
        ),
    ]
    return tx


# ---------------------------------------------------------------------------
# Prompt builder
# ---------------------------------------------------------------------------


def test_build_system_prompt_lists_all_skills_with_schemas() -> None:
    prompt = build_system_prompt([{"role": "user", "content": "hi"}])

    for skill_id in (
        "bank-transfer",
        "card-purchase",
        "customer-receipt",
        "depreciation",
        "journal-accrual",
        "opening-balances",
        "payroll",
        "prepayment",
        "sales-invoice",
        "supplier-invoice",
        "supplier-payment",
    ):
        assert f'"skill_id": "{skill_id}"' in prompt
    assert '"facts_schema"' in prompt
    assert "properties" in prompt  # JSON schema content
    assert "INTEGER MINOR UNITS" in prompt
    assert "YYYY-MM-DD" in prompt
    assert "vat_rate MUST" in prompt
    assert "gross_pence" in prompt
    assert '"skill_id": null, "clarification"' in prompt
    assert "[user] hi" in prompt


def test_every_constructor_skill_has_a_catalogue_description() -> None:
    """Point 5: every skill the prompt can offer is described, not just its id.

    ``build_system_prompt`` falls back to the raw skill id when
    ``SKILL_DESCRIPTIONS`` has no entry — a working but unusable catalogue.
    ``payout`` and ``fx-conversion`` were missing from both the prompt's
    schema list and this description map.
    """
    prompt = build_system_prompt()
    for skill_id in FACTS_MODELS:
        assert f'"skill_id": "{skill_id}"' in prompt
        assert SKILL_DESCRIPTIONS.get(skill_id) not in (None, skill_id)


def test_build_system_prompt_grounds_in_todays_date() -> None:
    """Contract F23: rule 3 carries the REAL current date so the LLM never
    dates drafts 2024-01-01 (which pushed posted transactions outside the
    report period)."""
    prompt = build_system_prompt()
    match = re.search(r"Today is (20\d\d-\d\d-\d\d)", prompt)
    assert match is not None, f"no 'Today is <date>' in prompt: {prompt[-400:]}"
    assert match.group(1) == datetime.now(UTC).date().isoformat()


# ---------------------------------------------------------------------------
# orchestrate_message — happy paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrate_supplier_invoice_vat_preview(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    llm = await _llm_returning(
        '{"skill_id": "supplier-invoice", "facts": {'
        '"supplier_name": "Acme Office Supplies", "invoice_ref": "INV-1001", '
        '"invoice_date": "2026-10-01", "lines": ['
        '{"description": "Printer paper", "net_pence": 10000, '
        '"vat_rate": "20%", "expense_account_code": "5000"}]}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["5000"]),  # get_account_by_code
        _result(scalar=coa["2220"]),
        _result(scalar=coa["2000"]),
        _result(scalar=None),  # F48 duplicate-document lookup — none
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["5000"], coa["2220"], coa["2000"]]),  # validate accounts
    ]
    supplier_contact = _contact_response("Acme Office Supplies")

    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(return_value=(supplier_contact, True)),
    ) as mock_find_or_create:
        result = await orchestrate_message(
            mock_db, "Supplier invoice INV-1001 for £120", llm=llm
        )

    mock_find_or_create.assert_awaited_once()
    assert mock_find_or_create.call_args.args[1] == "Acme Office Supplies"
    assert mock_find_or_create.call_args.kwargs["type"] == "supplier"

    assert result.status == "preview"
    assert result.skill_id == "supplier-invoice"
    assert result.transaction_id is not None
    assert result.total_pence == 12000
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("5000", 10000, 0),
        ("2220", 2000, 0),
        ("2000", 0, 12000),
    ]
    assert result.legs[0].name == "Office Expenses"
    assert result.legs[2].name == "Trade Creditors"
    assert result.formance_preview == [
        {"source": "2000", "destination": "5000", "amount": "100.00", "asset": "GBP/2"},
        {"source": "2000", "destination": "2220", "amount": "20.00", "asset": "GBP/2"},
    ]
    # Draft only — nothing posted, no mirroring.
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert len(drafts) == 1
    assert drafts[0].status == "draft"
    assert drafts[0].effective_date == date(2026, 10, 1)
    assert drafts[0].reference is None
    # Contract F29 — the supplier contact was resolved/created + stamped.
    assert result.contact is not None
    assert result.contact["name"] == "Acme Office Supplies"
    assert result.contact["created"] is True
    assert drafts[0].contact_id == uuid.UUID(result.contact["id"])
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_orchestrate_card_purchase_preview_with_supplier_contact(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """F36b: a card purchase previews Dr expense / Dr 2220 Input VAT /
    Cr bank AND auto-creates the supplier contact from ``supplier_name``."""
    llm = await _llm_returning(
        '{"skill_id": "card-purchase", "facts": {'
        '"purchase_date": "2026-10-04", "bank_account_code": "1000", '
        '"account_code": "5000", "net_pence": 10000, "vat_rate": "20%", '
        '"description": "Printer paper", '
        '"supplier_name": "Apple Store UK"}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["5000"]),  # Dr expense/asset (net)
        _result(scalar=coa["2220"]),  # Dr 2220 Input VAT
        _result(scalar=coa["1000"]),  # Cr bank (gross)
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["5000"], coa["2220"], coa["1000"]]),
    ]
    supplier_contact = _contact_response("Apple Store UK")

    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(return_value=(supplier_contact, True)),
    ) as mock_find_or_create:
        result = await orchestrate_message(
            mock_db,
            "I paid £100 plus VAT for printer paper with the company card",
            llm=llm,
        )

    assert result.status == "preview", result.error
    assert result.skill_id == "card-purchase"
    assert result.transaction_id is not None
    assert result.total_pence == 12000
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("5000", 10000, 0),
        ("2220", 2000, 0),
        ("1000", 0, 12000),
    ]
    assert result.legs[0].name == "Office Expenses"
    assert result.legs[1].name == "Input VAT"
    assert result.legs[2].name == "Bank Current"
    assert result.formance_preview == [
        {"source": "1000", "destination": "5000", "amount": "100.00", "asset": "GBP/2"},
        {"source": "1000", "destination": "2220", "amount": "20.00", "asset": "GBP/2"},
    ]
    # Draft only — nothing posted, no mirroring.
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert len(drafts) == 1
    assert drafts[0].status == "draft"
    # Contract F49 — a chat message keeps its own description, byte-identical
    # to the message (not a facts-composed document description).
    assert drafts[0].description == (
        "I paid £100 plus VAT for printer paper with the company card"
    )
    # Contract F29 — the card-purchase supplier contact was created + stamped.
    mock_find_or_create.assert_awaited_once()
    assert mock_find_or_create.call_args.args[1] == "Apple Store UK"
    assert mock_find_or_create.call_args.kwargs == {
        "email": None,
        "vat_number": None,
        "type": "supplier",
        # Issue #6 — the card is resolved inside the company's own book
        # (None here: this fixture has no entity scope).
        "entity_id": None,
    }
    assert result.contact == {
        "id": str(supplier_contact.id),
        "name": "Apple Store UK",
        "created": True,
    }
    assert drafts[0].contact_id == supplier_contact.id
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_orchestrate_bank_transfer_preview(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    llm = await _llm_returning(
        '{"skill_id": "bank-transfer", "facts": {'
        '"source_account_code": "1000", "destination_account_code": "1001", '
        '"amount_pence": 50000, "transfer_date": "2026-10-02", '
        '"reference": "sweep"}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),
        _result(scalar=coa["1001"]),
        _result(scalar=coa["1000"]),
        _result(scalar=None),
        _result(scalars=[coa["1001"], coa["1000"]]),
    ]

    result = await orchestrate_message(mock_db, "Move £500 from 1000 to 1001", llm=llm)

    assert result.status == "preview"
    assert result.skill_id == "bank-transfer"
    assert result.total_pence == 50000
    # Contract F29 — no counterparty facts -> no contact work at all.
    assert result.contact is None
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("1001", 50000, 0),
        ("1000", 0, 50000),
    ]
    assert result.formance_preview == [
        {"source": "1000", "destination": "1001", "amount": "500.00", "asset": "GBP/2"}
    ]


@pytest.mark.asyncio
async def test_orchestrate_payout_reaches_its_constructor(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """Point 5: a payout facts payload is parsed and constructed.

    ``CONSTRUCTORS`` carried ``payout`` but ``FACTS_MODELS`` did not, so the
    generic chat path died at ``parse_facts`` with "unknown skill id" — only
    tests calling the constructor directly ever worked.
    """
    llm = await _llm_returning(
        '{"skill_id": "payout", "facts": {'
        '"platform": "Shopify", "payout_date": "2026-10-05", '
        '"gross_pence": 100000, "bank_account_code": "1000", '
        '"revenue_account_code": "4000", "fees_account_code": "5000", '
        '"refunds_account_code": "4000", "fees_pence": 5000}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["1000"]),  # get_account_by_code: bank
        _result(scalar=coa["5000"]),  # fees
        _result(scalar=coa["4000"]),  # revenue
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["1000"], coa["5000"], coa["4000"]]),  # validate
    ]

    result = await orchestrate_message(mock_db, "Shopify payout", llm=llm)

    assert result.status == "preview"
    assert result.skill_id == "payout"
    assert result.total_pence == 100000
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("1000", 95000, 0),
        ("5000", 5000, 0),
        ("4000", 0, 100000),
    ]
    # F3: the payout declares its settlement account (1000) as the mirror's
    # hub, so the preview is one flow per non-hub leg — the gross arrives,
    # the fee leaves — not the old greedy split of one credit across two
    # debits (which showed 4000 -> 5000). The draft carries the hub too.
    assert result.formance_preview == [
        {"source": "4000", "destination": "1000", "amount": "1000.00", "asset": "GBP/2"},
        {"source": "1000", "destination": "5000", "amount": "50.00", "asset": "GBP/2"},
    ]
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert len(drafts) == 1
    assert drafts[0].effective_date == date(2026, 10, 5)
    assert drafts[0].mirror_hub_account_code == "1000"


@pytest.mark.asyncio
async def test_orchestrate_payroll_preview(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    llm = await _llm_returning(
        '{"skill_id": "payroll", "facts": {'
        '"period_end_date": "2026-09-30", "pay_date": "2026-09-30", '
        '"gross_pence": 300000, "paye_pence": 40000, "employee_nic_pence": 15000, '
        '"employer_nic_pence": 14000, "bank_account_code": "1000"}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),
        _result(scalar=coa["6600"]),
        _result(scalar=coa["1000"]),
        _result(scalar=coa["2030"]),
        _result(scalar=coa["2030"]),
        _result(scalar=None),
        _result(scalars=[coa["6600"], coa["1000"], coa["2030"]]),
    ]

    result = await orchestrate_message(mock_db, "Payroll: gross £3000, PAYE £400", llm=llm)

    assert result.status == "preview"
    assert result.skill_id == "payroll"
    assert result.total_pence == 300000
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("6600", 300000, 0),
        ("1000", 0, 245000),
        ("2030", 0, 40000),
        ("2030", 0, 15000),
    ]
    assert result.formance_preview == [
        {"source": "1000", "destination": "6600", "amount": "2450.00", "asset": "GBP/2"},
        {"source": "2030", "destination": "6600", "amount": "400.00", "asset": "GBP/2"},
        {"source": "2030", "destination": "6600", "amount": "150.00", "asset": "GBP/2"},
    ]
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert drafts[0].effective_date == date(2026, 9, 30)


# ---------------------------------------------------------------------------
# orchestrate_message — contact auto-creation (Contract F29)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrate_customer_receipt_creates_customer_contact(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """customer-receipt derives the counterparty from ``customer_name``,
    creates the contact and stamps it on the draft."""
    llm = await _llm_returning(
        '{"skill_id": "customer-receipt", "facts": {'
        '"customer_name": "Acme Corp", "receipt_date": "2026-10-05", '
        '"bank_account_code": "1000", "amount_pence": 15000, '
        '"invoice_refs": ["INV-001"], "allocated_pence": [15000]}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["1000"]),  # Dr bank
        _result(scalar=coa["1100"]),  # Cr trade debtors
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["1000"], coa["1100"]]),  # validate accounts
    ]
    contact = _contact_response("Acme Corp")

    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(contact, True))
    ) as mock_find:
        result = await orchestrate_message(
            mock_db, "Customer Acme Corp paid £150 against INV-001", llm=llm
        )

    assert result.status == "preview"
    assert result.skill_id == "customer-receipt"
    mock_find.assert_awaited_once()
    assert mock_find.call_args.args[1] == "Acme Corp"
    assert mock_find.call_args.kwargs == {
        "email": None,
        "vat_number": None,
        "type": "customer",
        # Issue #6 — the customer card is resolved per company.
        "entity_id": None,
    }
    assert result.contact == {
        "id": str(contact.id),
        "name": "Acme Corp",
        "created": True,
    }
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("1000", 15000, 0),
        ("1100", 0, 15000),
    ]
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert drafts[0].contact_id == contact.id


@pytest.mark.asyncio
async def test_orchestrate_multi_line_sale_is_a_clarification(mock_db: AsyncMock) -> None:
    """F57: a request describing MORE THAN ONE line item is answered with a
    clarification — never compressed into one line, and never turned into a
    ledger-only sale or an invoice draft."""
    from src.models.invoice import Invoice

    llm = await _llm_returning(
        '{"skill_id": "sales-invoice", "facts": {'
        '"customer_name": "Acme Corp", "invoice_date": "2026-10-01", '
        '"lines": ['
        '{"description": "Consulting", "net_pence": 10000, '
        '"vat_rate": "20%", "revenue_account_code": "4000"}, '
        '{"description": "Hosting", "net_pence": 5000, '
        '"vat_rate": "20%", "revenue_account_code": "4000"}]}}'
    )
    # A permissive result: the clarification is decided before any draft.
    mock_db.execute.return_value = _result()

    result = await orchestrate_message(
        mock_db, "Invoice Acme Corp for consulting and hosting", llm=llm
    )

    assert result.status == "error", result
    assert result.error["type"] == "clarification"
    assert "Invoices tab" in result.error["message"]
    assert result.invoice_id is None
    assert result.transaction_id is None
    assert not [o for o in mock_db.added if isinstance(o, Transaction)]
    assert not [o for o in mock_db.added if isinstance(o, Invoice)]


@pytest.mark.asyncio
async def test_orchestrate_supplier_payment_uses_supplier_name(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    llm = await _llm_returning(
        '{"skill_id": "supplier-payment", "facts": {'
        '"supplier_name": "Beta Stationery", "payment_date": "2026-10-06", '
        '"bank_account_code": "1000", "amount_pence": 5000, '
        '"invoice_refs": ["INV-1002"], "allocated_pence": [5000]}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["2000"]),  # Dr trade creditors
        _result(scalar=coa["1000"]),  # Cr bank
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["2000"], coa["1000"]]),  # validate accounts
    ]
    contact = _contact_response("Beta Stationery")

    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(contact, True))
    ) as mock_find:
        result = await orchestrate_message(
            mock_db, "Pay Beta Stationery £50 from the bank", llm=llm
        )

    assert result.status == "preview"
    assert result.skill_id == "supplier-payment"
    mock_find.assert_awaited_once()
    assert mock_find.call_args.args[1] == "Beta Stationery"
    assert result.contact is not None
    assert result.contact["created"] is True
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert drafts[0].contact_id == contact.id


@pytest.mark.asyncio
async def test_orchestrate_contact_failure_degrades_to_draft_without_contact(
    mock_db: AsyncMock, coa: dict[str, Account], caplog
) -> None:
    """A contact-service failure NEVER blocks the draft: the entry is still
    created (without contact_id) and the drop is logged as a warning."""
    llm = await _llm_returning(
        '{"skill_id": "supplier-invoice", "facts": {'
        '"supplier_name": "Gamma Supplies", "invoice_ref": "INV-1003", '
        '"invoice_date": "2026-10-03", "lines": [{"description": "Paper", '
        '"net_pence": 10000, "vat_rate": "20%", "expense_account_code": "5000"}]}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["5000"]),
        _result(scalar=coa["2220"]),
        _result(scalar=coa["2000"]),
        _result(scalars=[]),  # counterparty suggestion (F46) — none
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["5000"], coa["2220"], coa["2000"]]),
    ]

    with (
        patch.object(
            ContactService,
            "find_or_create",
            AsyncMock(side_effect=RuntimeError("contacts table unavailable")),
        ),
        caplog.at_level(logging.WARNING, logger="src.services.orchestrator"),
    ):
        result = await orchestrate_message(
            mock_db, "Supplier invoice INV-1003 from Gamma Supplies", llm=llm
        )

    assert result.status == "preview"
    assert result.contact is None
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert len(drafts) == 1
    assert drafts[0].contact_id is None
    # F46: the draft is kept (nothing said is lost) but flagged, so it cannot
    # post until a counterparty is recorded, and the preview asks for one.
    assert drafts[0].counterparty_required is True
    assert result.counterparty_required is True
    assert result.total_pence == 12000
    mock_db.rollback.assert_awaited()  # the aborted statement is cleared
    assert any(
        "Contact auto-creation failed" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_orchestrate_party_less_skill_never_touches_contacts(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """Skills without a counterparty fact (bank-transfer, payroll, …) do no
    contact work at all."""
    llm = await _llm_returning(
        '{"skill_id": "bank-transfer", "facts": {'
        '"source_account_code": "1000", "destination_account_code": "1001", '
        '"amount_pence": 50000, "transfer_date": "2026-10-02"}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["1001"]),
        _result(scalar=coa["1000"]),
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["1001"], coa["1000"]]),
    ]

    with patch.object(ContactService, "find_or_create", AsyncMock()) as mock_find:
        result = await orchestrate_message(
            mock_db, "Move £500 from 1000 to 1001", llm=llm
        )

    assert result.status == "preview"
    assert result.contact is None
    mock_find.assert_not_awaited()


# ---------------------------------------------------------------------------
# orchestrate_message — error paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrate_invalid_facts_structured_error(mock_db: AsyncMock) -> None:
    llm = await _llm_returning(
        '{"skill_id": "supplier-invoice", "facts": {'
        '"supplier_name": "Acme", "invoice_ref": "INV-1", "invoice_date": "2026-10-01", '
        '"lines": [{"description": "x", "net_pence": 1000, '
        '"vat_rate": "twenty%", "expense_account_code": "5000"}]}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "invoice", llm=llm)

    assert result.status == "error"
    assert result.transaction_id is None
    assert result.legs is None
    assert result.error["type"] == "invalid_facts"
    assert "vat_rate" in result.error["message"]
    assert mock_db.execute.await_count >= 2  # scope + COA resolved before the LLM


@pytest.mark.asyncio
async def test_orchestrate_unknown_skill_error(mock_db: AsyncMock) -> None:
    llm = await _llm_returning('{"skill_id": "magic-wand", "facts": {}}')
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "wave wand", llm=llm)

    assert result.status == "error"
    assert result.error["type"] == "unknown_skill"
    assert "magic-wand" in result.error["message"]
    assert mock_db.execute.await_count >= 2


@pytest.mark.asyncio
async def test_orchestrate_llm_unreachable_structured_error(mock_db: AsyncMock) -> None:
    async def broken_llm(system_prompt: str, user_message: str) -> str:
        raise LLMError("LLM API error: connection refused")

    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "hi", llm=broken_llm)

    assert result.status == "error"
    assert result.error["type"] == "llm_unreachable"
    assert "connection refused" in result.error["message"]
    assert mock_db.execute.await_count >= 2


@pytest.mark.asyncio
async def test_orchestrate_llm_transport_raising_raw_exception(
    mock_db: AsyncMock,
) -> None:
    async def broken_llm(system_prompt: str, user_message: str) -> str:
        raise httpx.ConnectError("no route to host")

    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "hi", llm=broken_llm)

    assert result.status == "error"
    assert result.error["type"] == "llm_error"
    assert "ConnectError" in result.error["message"]


@pytest.mark.asyncio
async def test_orchestrate_llm_bad_json_structured_error(mock_db: AsyncMock) -> None:
    llm = await _llm_returning("I think you want to record something, but I am unsure")
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "hi", llm=llm)

    assert result.status == "error"
    assert result.error["type"] == "invalid_response"
    assert "not valid JSON" in result.error["message"]
    assert mock_db.execute.await_count >= 2


@pytest.mark.asyncio
async def test_orchestrate_prose_then_json_retries_and_succeeds(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """deepseek-flash prose flake: the first classify returns prose, the
    one-bounded-retry classifies correctly on the second call."""
    calls = 0

    async def flaky_llm(system_prompt: str, message: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            return "Sure, I can help record that for you!"
        return (
            '{"skill_id": "bank-transfer", "facts": {'
            '"transfer_date": "2026-10-05", "source_account_code": "1000", '
            '"destination_account_code": "1001", "amount_pence": 50000}}'
        )

    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["1000"]),  # Dr bank
        _result(scalar=coa["1001"]),  # Cr bank
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["1000"], coa["1001"]]),  # validate accounts
    ]
    result = await orchestrate_message(
        mock_db, "transfer 500 between accounts", llm=flaky_llm
    )

    assert result.status == "preview"
    assert result.skill_id == "bank-transfer"
    assert calls == 2
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("1001", 50000, 0),
        ("1000", 0, 50000),
    ]


@pytest.mark.asyncio
async def test_orchestrate_clarification_error_preview_absent(
    mock_db: AsyncMock,
) -> None:
    llm = await _llm_returning(
        '{"skill_id": null, "clarification": "Which bank account should the money leave?"}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "pay the supplier", llm=llm)

    assert result.status == "error"
    assert result.error["type"] == "clarification"
    assert "bank account" in result.error["message"]
    assert result.transaction_id is None
    assert result.legs is None
    assert mock_db.execute.await_count >= 2  # scope + COA resolved before the LLM


@pytest.mark.asyncio
async def test_orchestrate_no_skill_id_nor_clarification(
    mock_db: AsyncMock,
) -> None:
    llm = await _llm_returning("{}")
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=[]),  # list_accounts — empty COA (LLM-error paths)
    ]
    result = await orchestrate_message(mock_db, "hi", llm=llm)

    assert result.status == "error"
    assert result.error["type"] == "invalid_response"
    assert "neither a skill_id nor a clarification" in result.error["message"]


async def test_orchestrate_constructor_error_structured(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    # Expense account 9999 is not in the COA -> ConstructorError, not a crash.
    llm = await _llm_returning(
        '{"skill_id": "supplier-invoice", "facts": {'
        '"supplier_name": "Acme", "invoice_ref": "INV-2", "invoice_date": "2026-10-03", '
        '"lines": [{"description": "x", "net_pence": 1000, '
        '"vat_rate": "0%", "expense_account_code": "9999"}]}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),
    ]

    result = await orchestrate_message(mock_db, "invoice", llm=llm)

    assert result.status == "error"
    assert result.error["type"] == "constructor_error"
    assert "9999" in result.error["message"]
    assert not [o for o in mock_db.added if isinstance(o, Transaction)]


# ---------------------------------------------------------------------------
# approve_entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_posts_mirrors_and_runs_parity(
    mock_db: AsyncMock, monkeypatch
) -> None:
    draft = _draft_transaction()
    mock_db.execute.side_effect = [
        _result(scalar=draft),  # post_transaction load
        _result(scalar=None),  # _generate_je_reference
        _result(scalars=[]),  # _post_to_formance account-code lookup
    ]
    mock_create = AsyncMock(return_value={"txid": 1})
    parity = ParityReport(ok=True, summary="Ledger parity OK: 1 transactions verified")
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")

    with (
        patch(
            "src.services.transaction_service.formance_client.create_transaction",
            mock_create,
        ),
        patch(
            "src.services.orchestrator.verify_parity",
            AsyncMock(return_value=parity),
        ) as mock_parity,
    ):
        result = await approve_entry(mock_db, draft.id)

    assert result.transaction.status == "posted"
    assert result.transaction.reference == "JE-2026-0001"
    assert result.parity_ok is True
    assert result.parity_report is parity
    mock_create.assert_called_once()
    assert mock_create.call_args.kwargs["reference"] == "JE-2026-0001"
    mock_parity.assert_awaited_once()


@pytest.mark.asyncio
async def test_approve_parity_drift_flagged_but_result_returned(
    mock_db: AsyncMock, monkeypatch
) -> None:
    draft = _draft_transaction()
    mock_db.execute.side_effect = [
        _result(scalar=draft),
        _result(scalar=None),
        _result(scalars=[]),
    ]
    drift = ParityReport(
        ok=False,
        missing_in_formance=[
            {
                "kind": "missing_mirror",
                "transaction_id": str(draft.id),
                "reference": None,
                "expected": str(draft.id),
                "actual": None,
            }
        ],
        summary="Ledger parity FAILED: 1 missing",
    )
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    mock_create = AsyncMock(return_value={"txid": 1})

    with (
        patch(
            "src.services.transaction_service.formance_client.create_transaction",
            mock_create,
        ),
        patch(
            "src.services.orchestrator.verify_parity",
            AsyncMock(return_value=drift),
        ),
    ):
        result = await approve_entry(mock_db, draft.id)

    # Posting already happened — parity flags drift, it does not roll back.
    assert result.transaction.status == "posted"
    assert result.parity_ok is False
    assert len(result.parity_report.missing_in_formance) == 1
    mock_create.assert_called_once()


@pytest.mark.asyncio
async def test_approve_non_draft_raises(
    mock_db: AsyncMock, monkeypatch
) -> None:
    posted = _draft_transaction()
    posted.status = "posted"
    mock_db.execute.return_value = _result(scalar=posted)
    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")

    with (
        patch(
            "src.services.transaction_service.formance_client.create_transaction",
            AsyncMock(),
        ),
        patch("src.services.orchestrator.verify_parity", AsyncMock()) as mock_parity,
        pytest.raises(TransactionNotDraftError),
    ):
        await approve_entry(mock_db, posted.id)

    mock_parity.assert_not_called()


@pytest.mark.asyncio
async def test_approve_missing_transaction_raises(mock_db: AsyncMock) -> None:
    mock_db.execute.return_value = _result(scalar=None)

    with pytest.raises(TransactionNotFoundError):
        await approve_entry(mock_db, uuid.uuid4())


# ---------------------------------------------------------------------------
# reject_entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reject_discards_draft(mock_db: AsyncMock) -> None:
    draft = _draft_transaction()
    # 1: cancel any pending approval, 2: discard_draft's load,
    # 3: the invoice-ownership check (no invoice).
    mock_db.execute.side_effect = [
        _result(),
        _result(scalar=draft),
        _result(scalar=None),
    ]

    result = await reject_entry(mock_db, draft.id)

    assert result.transaction_id == draft.id
    assert result.status == "discarded"
    mock_db.delete.assert_called_once_with(draft)
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_reject_posted_raises_never_deleted(mock_db: AsyncMock) -> None:
    posted = _draft_transaction()
    posted.status = "posted"
    mock_db.execute.return_value = _result(scalar=posted)

    with pytest.raises(TransactionNotDraftError):
        await reject_entry(mock_db, posted.id)

    mock_db.delete.assert_not_called()
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reject_missing_transaction_raises(mock_db: AsyncMock) -> None:
    mock_db.execute.return_value = _result(scalar=None)

    with pytest.raises(TransactionNotFoundError):
        await reject_entry(mock_db, uuid.uuid4())

    mock_db.delete.assert_not_called()


# ---------------------------------------------------------------------------
# reject_entry — entity ownership (Contract F20)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reject_entry_matching_entity_scope_discards(
    mock_db: AsyncMock,
) -> None:
    """An entity-scoped reject discards a draft stamped with the SAME
    entity — ownership passes, the discard proceeds."""
    entity_id = uuid.uuid4()
    draft = _draft_transaction()
    draft.entity_id = entity_id
    # 1: the entity-scope ownership read, 2: cancel any pending approval,
    # 3: discard_draft's load, 4: the invoice-ownership check (no invoice).
    mock_db.execute.side_effect = [
        _result(scalar=draft),
        _result(),
        _result(scalar=draft),
        _result(scalar=None),
    ]

    result = await reject_entry(mock_db, draft.id, entity_id=entity_id)

    assert result.transaction_id == draft.id
    assert result.status == "discarded"
    mock_db.delete.assert_called_once_with(draft)
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_reject_entry_cross_entity_refused(mock_db: AsyncMock) -> None:
    """A draft stamped with a DIFFERENT entity is refused with
    EntityScopeError (404) — never a cross-entity discard."""
    scope_a = uuid.uuid4()
    scope_b = uuid.uuid4()
    draft = _draft_transaction()
    draft.entity_id = scope_b
    mock_db.execute.return_value = _result(scalar=draft)

    with pytest.raises(EntityScopeError) as excinfo:
        await reject_entry(mock_db, draft.id, entity_id=scope_a)

    assert excinfo.value.status_code == 404
    assert excinfo.value.error_type == "entity_mismatch"
    assert str(scope_b) in excinfo.value.message
    mock_db.delete.assert_not_called()
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_reject_entry_null_scoped_draft_refused_from_entity(
    mock_db: AsyncMock,
) -> None:
    """A NULL-scoped (legacy) draft is invisible within an entity scope —
    an entity-scoped reject refuses it (404) instead of discarding."""
    scope_a = uuid.uuid4()
    draft = _draft_transaction()
    draft.entity_id = None
    mock_db.execute.return_value = _result(scalar=draft)

    with pytest.raises(EntityScopeError) as excinfo:
        await reject_entry(mock_db, draft.id, entity_id=scope_a)

    assert excinfo.value.status_code == 404
    mock_db.delete.assert_not_called()


@pytest.mark.asyncio
async def test_reject_entry_null_scope_legacy_unchanged(
    mock_db: AsyncMock,
) -> None:
    """entity_id=None keeps the legacy discard path — no entity-scope query.

    discard_draft still makes its own load plus the invoice-ownership check
    (F55 fix); the legacy path adds no third read.
    """
    draft = _draft_transaction()
    draft.entity_id = uuid.uuid4()  # even a stamped draft discards unscoped
    mock_db.execute.side_effect = [
        _result(),
        _result(scalar=draft),
        _result(scalar=None),
    ]

    result = await reject_entry(mock_db, draft.id)

    assert result.status == "discarded"
    assert mock_db.execute.call_count == 3  # cancel + load + invoice check
    mock_db.delete.assert_called_once_with(draft)


# ---------------------------------------------------------------------------
# ConstructorError stays a single, catchable exception type
# ---------------------------------------------------------------------------


def test_constructor_error_is_still_an_exception() -> None:
    assert issubclass(ConstructorError, Exception)


def test_discard_draft_is_on_transaction_service() -> None:
    assert callable(TransactionService.discard_draft)


def test_build_system_prompt_includes_coa_when_provided() -> None:
    """The prompt must ground account codes in the REAL chart of accounts."""
    coa = [
        {"code": "1000", "name": "Bank Current", "category": "Asset", "type": "Bank"},
        {"code": "5000", "name": "Office Equipment", "category": "Expense", "type": "Expense"},
    ]
    prompt = build_system_prompt(coa=coa)
    assert "## Chart of accounts" in prompt
    assert "1000 | Bank Current | Asset (Bank)" in prompt
    assert "5000 | Office Equipment | Expense (Expense)" in prompt
    assert "NEVER invent a" in prompt

    without = build_system_prompt()
    assert "## Chart of accounts" not in without


# ---------------------------------------------------------------------------
# Contract F38 — orchestrate_document (uploaded document text → ONE draft)
# ---------------------------------------------------------------------------

DOC_TEXT = (
    "ACME OFFICE SUPPLIES LTD\n"
    "Invoice INV-1001\n"
    "Date: 01/10/2026\n"
    "Printer paper 100.00\n"
    "VAT 20% 20.00\n"
    "Total due 120.00\n"
)

SUPPLIER_INVOICE_JSON = (
    '{"skill_id": "supplier-invoice", "facts": {'
    '"supplier_name": "Acme Office Supplies", "invoice_ref": "INV-1001", '
    '"invoice_date": "2026-10-01", "lines": ['
    '{"description": "Printer paper", "net_pence": 10000, '
    '"vat_rate": "20%", "expense_account_code": "5000"}]}}'
)


def _supplier_invoice_db_side_effects(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """The execute() sequence for a supplier-invoice preview: scope, COA,
    the three account lookups, the F48 duplicate-document lookup, the
    idempotency check and account validation (identical to the
    orchestrate_message happy-path test)."""
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(coa.values())),  # list_accounts
        _result(scalar=coa["5000"]),  # get_account_by_code
        _result(scalar=coa["2220"]),
        _result(scalar=coa["2000"]),
        _result(scalar=None),  # F48 duplicate-document lookup — none
        _result(scalar=None),  # idempotency check
        _result(scalars=[coa["5000"], coa["2220"], coa["2000"]]),
    ]


def test_build_document_system_prompt_carries_filename_and_text() -> None:
    prompt = build_document_system_prompt(
        None, filename="inv-1001.pdf", text=DOC_TEXT
    )

    assert "## Document text (extract ONE transaction from it)" in prompt
    assert "inv-1001.pdf" in prompt
    assert "ACME OFFICE SUPPLIES LTD" in prompt
    assert "Total due 120.00" in prompt
    # The chat rules/skills still apply — same classification surface.
    assert '"skill_id": "supplier-invoice"' in prompt
    assert "INTEGER MINOR UNITS" in prompt


def test_build_document_system_prompt_truncates_long_text() -> None:
    long_text = "H" * (DOCUMENT_TEXT_CHAR_LIMIT + 1000) + "ZZZTAILZZZ"

    prompt = build_document_system_prompt(None, filename="scan.pdf", text=long_text)

    assert "H" * DOCUMENT_TEXT_CHAR_LIMIT in prompt
    assert "H" * (DOCUMENT_TEXT_CHAR_LIMIT + 1) not in prompt
    assert "ZZZTAILZZZ" not in prompt


@pytest.mark.asyncio
async def test_orchestrate_document_supplier_invoice_preview_with_contact(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """A supplier invoice document → preview + legs + auto-created contact,
    with the document text (and filename) carrying the classification."""
    captured: dict[str, str] = {}

    async def transport(system_prompt: str, user_message: str) -> str:
        captured["system_prompt"] = system_prompt
        captured["user_message"] = user_message
        return SUPPLIER_INVOICE_JSON

    _supplier_invoice_db_side_effects(mock_db, coa)
    supplier_contact = _contact_response("Acme Office Supplies")

    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(return_value=(supplier_contact, True)),
    ) as mock_find_or_create:
        result = await orchestrate_document(
            mock_db, DOC_TEXT, filename="inv-1001.pdf", llm=transport
        )

    # The prompt carries the document; the user turn is the fixed instruction.
    assert "inv-1001.pdf" in captured["system_prompt"]
    assert "ACME OFFICE SUPPLIES LTD" in captured["system_prompt"]
    assert captured["user_message"] == DOCUMENT_USER_MESSAGE
    assert "Respond ONLY with JSON" in captured["user_message"]

    assert result.status == "preview"
    assert result.skill_id == "supplier-invoice"
    assert result.transaction_id is not None
    assert result.total_pence == 12000
    assert [(l.code, l.debit_pence, l.credit_pence) for l in result.legs] == [
        ("5000", 10000, 0),
        ("2220", 2000, 0),
        ("2000", 0, 12000),
    ]
    # F38 — the UI panel sources its text from the result.
    assert result.source_text == DOC_TEXT.strip()
    # F49 — the draft description is built from the facts, not the OCR text.
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert len(drafts) == 1
    assert drafts[0].description == (
        "Acme Office Supplies invoice INV-1001, 01 Oct 2026"
    )
    assert len(drafts[0].description) <= 120
    assert "\n" not in drafts[0].description
    assert drafts[0].contact_id == uuid.UUID(result.contact["id"])
    mock_find_or_create.assert_awaited_once()
    assert mock_find_or_create.call_args.args[1] == "Acme Office Supplies"
    assert mock_find_or_create.call_args.kwargs["type"] == "supplier"


@pytest.mark.asyncio
async def test_orchestrate_document_source_text_truncated_to_500(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    long_text = "ACME SUPPLIES Invoice 120.00\n" + ("n" * 700)

    async def transport(system_prompt: str, user_message: str) -> str:
        return SUPPLIER_INVOICE_JSON

    _supplier_invoice_db_side_effects(mock_db, coa)
    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(return_value=(_contact_response("Acme Office Supplies"), True)),
    ):
        result = await orchestrate_document(
            mock_db, long_text, filename="long.pdf", llm=transport
        )

    assert result.status == "preview"
    assert result.source_text == long_text.strip()[:DOCUMENT_SOURCE_TEXT_CHARS]
    assert len(result.source_text) == DOCUMENT_SOURCE_TEXT_CHARS


@pytest.mark.asyncio
async def test_orchestrate_document_clarification_passes_through(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    async def transport(system_prompt: str, user_message: str) -> str:
        return '{"skill_id": null, "clarification": "What is the invoice date?"}'

    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope
        _result(scalars=list(coa.values())),  # list_accounts
    ]

    result = await orchestrate_document(
        mock_db, DOC_TEXT, filename="blurry.jpg", llm=transport
    )

    assert result.status == "error"
    assert result.error == {
        "type": "clarification",
        "message": "What is the invoice date?",
    }
    assert result.source_text is None


@pytest.mark.asyncio
async def test_orchestrate_document_prose_reply_retries_with_json_nudge(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """The F35b prose retry is shared: a first prose reply + a JSON-only
    nudge second call still yields the preview, document text intact."""
    calls: list[tuple[str, str]] = []

    async def transport(system_prompt: str, user_message: str) -> str:
        calls.append((system_prompt, user_message))
        if len(calls) == 1:
            return "This looks like a supplier invoice for printer paper."
        return SUPPLIER_INVOICE_JSON

    _supplier_invoice_db_side_effects(mock_db, coa)
    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(return_value=(_contact_response("Acme Office Supplies"), True)),
    ):
        result = await orchestrate_document(
            mock_db, DOC_TEXT, filename="inv-1001.pdf", llm=transport
        )

    assert len(calls) == 2
    assert "respond with NOTHING but the JSON object" in calls[1][0]
    assert "inv-1001.pdf" in calls[1][0]  # the document survives the retry
    assert result.status == "preview"
    assert result.total_pence == 12000


@pytest.mark.asyncio
async def test_orchestrate_document_ambiguous_entity_fails_loud(
    mock_db: AsyncMock,
) -> None:
    with patch(
        "src.services.orchestrator.resolve_entity_scope",
        AsyncMock(side_effect=AmbiguousEntityError([uuid.uuid4(), uuid.uuid4()])),
    ):
        result = await orchestrate_document(
            mock_db, DOC_TEXT, filename="inv.pdf"
        )

    assert result.status == "error"
    assert result.error is not None
    assert result.error["type"] == "ambiguous_entity"


# ---------------------------------------------------------------------------
# Contract F49 — the uploaded document's description is readable, not the blob
# ---------------------------------------------------------------------------


def test_document_description_composes_facts_and_noun_per_skill() -> None:
    assert _document_description(
        "supplier-invoice",
        contact_name="  Jersey\n Telecom ",
        reference="JT-2026-8841",
        effective_date=date(2026, 11, 12),
        text="Jersey Telecom\nInvoice JT-2026-8841\nTotal 120.00",
    ) == "Jersey Telecom invoice JT-2026-8841, 12 Nov 2026"
    # A missing reference is omitted cleanly — no stray comma, no double space.
    assert _document_description(
        "supplier-invoice",
        contact_name="Jersey Telecom",
        effective_date=date(2026, 11, 12),
        text="blob",
    ) == "Jersey Telecom invoice, 12 Nov 2026"
    assert _document_description(
        "supplier-invoice", contact_name="Jersey Telecom", reference="JT-1"
    ) == "Jersey Telecom invoice JT-1"
    # The noun follows the skill.
    assert _document_description(
        "customer-receipt", contact_name="Acme Ltd", reference="R-9"
    ) == "Acme Ltd receipt R-9"
    assert _document_description(
        "payroll", contact_name="Acme Ltd"
    ) == "Acme Ltd bill"


def test_document_description_falls_back_to_the_first_line_only() -> None:
    text = (
        "\n\n   SCAN  HEADER  LIMITED  \n"
        "Invoice INV-9\n"
        "Total due 120.00\n"
        + ("x" * 500)
    )

    assert _document_description("supplier-invoice", text=text) == (
        "SCAN HEADER LIMITED"
    )
    # One very long first line is cut at 80 chars — never the whole blob.
    fallback = _document_description(
        "supplier-invoice", text=("A" * 200) + "\nB"
    )
    assert fallback == "A" * 80
    assert len(fallback) == 80


def test_document_description_is_capped_single_line_and_never_empty() -> None:
    description = _document_description(
        "supplier-invoice",
        contact_name="Very Long Supplier Name " * 20,
        reference="INV-" + ("9" * 60),
        effective_date=date(2026, 11, 12),
        text="blob\nblob2",
    )

    assert len(description) <= 120
    assert len(description) >= 100
    assert "\n" not in description
    # The name gives way, never the number or the date.
    assert "INV-" + ("9" * 60) in description
    assert "12 Nov 2026" in description
    assert _document_description("supplier-invoice") == "supplier-invoice"
    assert _document_description("sales-invoice", text="\n \n\t") == "sales-invoice"


def test_document_description_keeps_the_number_behind_a_long_name() -> None:
    """A 200-char supplier name must not cost the row its invoice number."""
    description = _document_description(
        "supplier-invoice",
        contact_name="Peninsula Office Supplies and Stationery Wholesale "
        "Company (Northern Region) Limited trading as Peninsula Business "
        "Supplies and Equipment Hire, Registered Office 12 Harbour Street",
        reference="INV-2026-8841",
        effective_date=date(2026, 11, 12),
    )

    assert len(description) <= 120
    assert "INV-2026-8841" in description
    assert "12 Nov 2026" in description
    assert description.startswith("Peninsula")
    # Cut on a word, not mid-word.
    assert not description.split(" invoice ")[0].endswith(("Supplie", "Statio"))


@pytest.mark.asyncio
async def test_orchestrate_document_description_never_carries_the_blob(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """The end-to-end document path: a messy OCR text and a long supplier
    name still yield a single readable line naming the supplier and number."""
    messy_text = DOC_TEXT.replace(
        "ACME OFFICE SUPPLIES LTD",
        "ACME OFFICE SUPPLIES (SOUTHERN) HOLDINGS AND TRADING COMPANY LIMITED",
    )

    async def transport(system_prompt: str, user_message: str) -> str:
        return SUPPLIER_INVOICE_JSON

    _supplier_invoice_db_side_effects(mock_db, coa)
    supplier_name = (
        "Acme Office Supplies (Southern) Holdings and Trading Company Limited"
    )
    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(return_value=(_contact_response(supplier_name), True)),
    ):
        result = await orchestrate_document(
            mock_db, messy_text, filename="messy.pdf", llm=transport
        )

    assert result.status == "preview"
    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    description = drafts[0].description
    assert "INV-1001" in description
    assert len(description) <= 120
    assert "\n" not in description
    assert "Total due" not in description
    assert "Printer paper 100.00" not in description


# ---------------------------------------------------------------------------
# fx-conversion round trip: leg assets survive the orchestrator AND the draft
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrate_fx_conversion_stores_each_legs_asset(
    mock_db: AsyncMock, coa: dict[str, Account]
) -> None:
    """A GBP->USD conversion draft stores GBP/2 and USD/2 per leg.

    The constructor names each leg's asset; if the orchestrator drops it,
    every Posting row is NULL and the mirror defaults the USD legs to
    GBP/2 at the same number — dollars posted as pounds. The draft's
    total_amount is the NOMINAL (GBP) debit total, 80000, never the
    cross-asset sum 180000.
    """
    from_bank = coa["1000"]
    to_bank = _account("1010", "USD Bank", "Asset", "Bank")
    from_clearing = _account("1210", "GBP Clearing", "Asset", "CurrentAsset")
    to_clearing = _account("1211", "USD Clearing", "Asset", "CurrentAsset")
    fx_coa = {
        **coa,
        "1010": to_bank,
        "1210": from_clearing,
        "1211": to_clearing,
    }
    llm = await _llm_returning(
        '{"skill_id": "fx-conversion", "facts": {'
        '"from_account_code": "1000", "from_clearing_code": "1210", '
        '"to_account_code": "1010", "to_clearing_code": "1211", '
        '"from_asset": "GBP/2", "to_asset": "USD/2", '
        '"from_amount": 80000, "to_amount": 100000, '
        '"reference": "FX-2026-001"}}'
    )
    mock_db.execute.side_effect = [
        _result(scalars=[]),  # resolve_entity_scope — no entities (legacy)
        _result(scalars=list(fx_coa.values())),  # list_accounts
        _result(scalar=to_bank),  # Dr USD bank
        _result(scalar=to_clearing),  # Cr USD clearing
        _result(scalar=from_clearing),  # Dr GBP clearing
        _result(scalar=from_bank),  # Cr GBP bank
        _result(scalar=None),  # idempotency check
        _result(scalars=list(fx_coa.values())),  # validate accounts
    ]

    result = await orchestrate_message(
        mock_db,
        "Convert £800 into $1000 from the GBP account to the USD account",
        llm=llm,
    )

    assert result.status == "preview", result.error

    drafts = [o for o in mock_db.added if isinstance(o, Transaction)]
    assert len(drafts) == 1
    assert drafts[0].total_amount == 80_000  # GBP debits, not 180000
    assert drafts[0].total_amount != 180_000

    stored = [o for o in mock_db.added if isinstance(o, Posting)]
    assert len(stored) == 4
    assets_by_account = {p.account_id: p.asset for p in stored}
    assert assets_by_account == {
        to_bank.id: "USD/2",
        to_clearing.id: "USD/2",
        from_clearing.id: "GBP/2",
        from_bank.id: "GBP/2",
    }
    # The mirror reads the same per-leg assets, not a currency-wide default:
    # one balanced send per asset.
    assert sorted(p["asset"] for p in result.formance_preview) == [
        "GBP/2",
        "USD/2",
    ]

