"""Contract F48 — keep the supplier's invoice number and refuse a duplicate bill.

Two seams, both mocked (no Postgres, no LLM):

* :func:`orchestrate_message` against an in-memory fake session whose
  duplicate lookup sees the drafts the run itself added — so "the same bill
  twice" is exercised end to end;
* the HTTP routes, where a ``duplicate_document`` failure must be a 409
  naming the existing transaction (both /message and /document).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.models.account import Account
from src.models.transaction import Transaction
from src.services.contact_service import ContactService
from src.services.orchestrator import OrchestrateResult, orchestrate_message

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fixtures / fake session
# ---------------------------------------------------------------------------


def _result(*, scalar: Any = None, scalars: Any = None) -> MagicMock:
    """MagicMock mimicking an AsyncResult for one execute call."""
    m = MagicMock()
    m.scalar_one_or_none.return_value = scalar
    m.scalars.return_value.all.return_value = scalars if scalars is not None else []
    return m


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
        "2000": _account("2000", "Trade Creditors", "Liability", "CurrentLiability"),
        "2220": _account("2220", "Input VAT", "Liability", "CurrentLiability"),
        "5000": _account("5000", "Office Expenses", "Expense", "Expense"),
    }


class _Contact:
    """The resolved counterparty: just the fields the preview serialises."""

    def __init__(self, name: str = "Acme Office Supplies") -> None:
        self.id = uuid.uuid4()
        self.name = name


class _FakeLedger:
    """A session rich enough for one supplier-invoice preview.

    The F48 duplicate query reads the SAME transaction list the pipeline
    writes to, so a second capture of one bill really does find the first
    draft (and a different contact or number really does not).
    """

    def __init__(self, coa: dict[str, Account]) -> None:
        self.coa = coa
        self.added: list[Any] = []
        self.duplicate_queries: list[tuple[uuid.UUID, str]] = []
        self._queue: list[MagicMock] = []

    def queue_preview(self, scope_calls: int = 1) -> None:
        """Queue the non-duplicate execute() answers for one preview.

        ``scope_calls`` is 1 when calling :func:`orchestrate_message` and 2
        through the HTTP route (the route resolves the scope, then the
        service does it again).
        """
        self._queue.extend(
            [_result(scalars=[])] * scope_calls
            + [
                _result(scalars=list(self.coa.values())),  # list_accounts
                _result(scalar=self.coa["5000"]),  # get_account_by_code
                _result(scalar=self.coa["2220"]),
                _result(scalar=self.coa["2000"]),
                _result(scalar=None),  # idempotency check
                _result(
                    scalars=[self.coa["5000"], self.coa["2220"], self.coa["2000"]]
                ),  # validate accounts
            ]
        )

    async def execute(self, stmt: Any) -> MagicMock:
        params = stmt.compile().params
        if "document_reference_1" in params:
            contact_id = params["contact_id_1"]
            reference = params["document_reference_1"]
            self.duplicate_queries.append((contact_id, reference))
            statuses = params.get("status_1", [])
            for tx in self.added:
                if (
                    isinstance(tx, Transaction)
                    and tx.contact_id == contact_id
                    and tx.document_reference == reference
                    and tx.status in statuses
                ):
                    return _result(scalar=tx)
            return _result(scalar=None)
        return self._queue.pop(0)

    def add(self, obj: Any) -> None:
        if isinstance(obj, Transaction) and obj.id is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, Transaction) and obj.id is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        """Nothing to persist — the objects ARE the store."""

    async def rollback(self) -> None:
        """Used by the /document storage guard; irrelevant here."""

    async def refresh(self, obj: Any, attribute_names: Any = None) -> None:
        """No server defaults to load in the fake."""

    def drafts(self) -> list[Transaction]:
        return [obj for obj in self.added if isinstance(obj, Transaction)]


def _invoice(
    reference: str = "INV-1001",
    supplier: str = "Acme Office Supplies",
) -> str:
    return json.dumps(
        {
            "skill_id": "supplier-invoice",
            "facts": {
                "supplier_name": supplier,
                "invoice_ref": reference,
                "invoice_date": "2026-11-20",
                "lines": [
                    {
                        "description": "Printer paper",
                        "net_pence": 10000,
                        "vat_rate": "20%",
                        "expense_account_code": "5000",
                    }
                ],
            },
        }
    )


def _transport(raw: str):
    async def transport(system_prompt: str, user_message: str) -> str:
        return raw

    return transport


def _posted_invoice(
    *, contact_id: uuid.UUID, reference: str, total_pence: int
) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0001",
        description="Already posted bill",
        contact_id=contact_id,
        document_reference=reference,
        currency="GBP",
        status="posted",
        effective_date=date(2026, 11, 1),
        total_amount=total_pence,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# The duplicate gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_same_number_same_supplier_is_refused_and_creates_no_draft(
    coa: dict[str, Account],
) -> None:
    db = _FakeLedger(coa)
    contact = _Contact()
    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(contact, True))
    ):
        db.queue_preview()
        first = await orchestrate_message(
            db, "Supplier invoice INV-1001, £120", llm=_transport(_invoice())
        )
        db.queue_preview()
        second = await orchestrate_message(
            db, "Supplier invoice INV-1001 again", llm=_transport(_invoice())
        )

    assert first.status == "preview"
    assert first.transaction_id is not None
    assert len(db.drafts()) == 1
    assert db.drafts()[0].document_reference == "INV-1001"

    assert second.status == "error"
    assert second.error["type"] == "duplicate_document"
    # The refusal names the existing entry: id, pounds and status.
    assert second.duplicate_transaction_id == first.transaction_id
    assert str(first.transaction_id) in second.error["message"]
    assert "£120.00" in second.error["message"]
    assert "draft" in second.error["message"]
    # NO second draft row exists.
    assert len(db.drafts()) == 1
    # ... and the lookup was keyed on the resolved contact + the number.
    assert db.duplicate_queries[-1] == (contact.id, "INV-1001")


@pytest.mark.asyncio
async def test_same_supplier_different_number_is_allowed(
    coa: dict[str, Account],
) -> None:
    db = _FakeLedger(coa)
    contact = _Contact()
    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(contact, True))
    ):
        db.queue_preview()
        first = await orchestrate_message(
            db, "Invoice INV-1001", llm=_transport(_invoice("INV-1001"))
        )
        db.queue_preview()
        second = await orchestrate_message(
            db, "Invoice INV-2002", llm=_transport(_invoice("INV-2002"))
        )

    assert first.status == "preview"
    assert second.status == "preview"
    assert second.error is None
    drafts = db.drafts()
    assert len(drafts) == 2
    assert [d.document_reference for d in drafts] == ["INV-1001", "INV-2002"]
    assert all(d.contact_id == contact.id for d in drafts)


@pytest.mark.asyncio
async def test_same_number_different_supplier_is_allowed(
    coa: dict[str, Account],
) -> None:
    db = _FakeLedger(coa)
    acme = _Contact()
    other = _Contact()
    with patch.object(
        ContactService,
        "find_or_create",
        AsyncMock(side_effect=[(acme, True), (other, True)]),
    ):
        db.queue_preview()
        first = await orchestrate_message(
            db, "Acme INV-1001", llm=_transport(_invoice("INV-1001", "Acme"))
        )
        db.queue_preview()
        second = await orchestrate_message(
            db, "Other Co INV-1001", llm=_transport(_invoice("INV-1001", "Other Co"))
        )

    assert first.status == "preview"
    assert second.status == "preview"
    drafts = db.drafts()
    assert len(drafts) == 2
    assert drafts[0].contact_id == acme.id
    assert drafts[1].contact_id == other.id
    # Both looked up the same number — under DIFFERENT contacts.
    assert db.duplicate_queries == [(acme.id, "INV-1001"), (other.id, "INV-1001")]


@pytest.mark.asyncio
async def test_unreadable_number_still_previews_without_a_reference(
    coa: dict[str, Account],
) -> None:
    """A blank invoice_ref means the number was not read — never guess one."""
    db = _FakeLedger(coa)
    contact = _Contact()
    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(contact, True))
    ):
        db.queue_preview()
        result = await orchestrate_message(
            db, "A bill with no legible invoice number", llm=_transport(_invoice(""))
        )

    assert result.status == "preview"
    assert result.error is None
    drafts = db.drafts()
    assert len(drafts) == 1
    assert drafts[0].document_reference is None
    # No number, so there is nothing to look up.
    assert db.duplicate_queries == []


def test_the_classifier_is_asked_for_the_supplier_number() -> None:
    """The facts schema (built from the pydantic model) carries invoice_ref."""
    from src.services.orchestrator import (
        build_document_system_prompt,
        build_system_prompt,
    )

    prompt = build_document_system_prompt(
        None, filename="bill.pdf", text="Some bill with no legible number"
    )
    assert '"invoice_ref"' in prompt
    # ... and an unreadable number must not be invented.
    assert "not legible" in prompt
    assert "NEVER invent" in prompt


def test_a_typed_bill_is_told_not_to_invent_the_number() -> None:
    """The chat path persists invoice_ref too, so it carries the same rule.

    A fabricated number would be stored on the draft and would then refuse
    the supplier's genuine upload as a duplicate.
    """
    from src.services.orchestrator import build_system_prompt

    prompt = build_system_prompt(None)
    assert "invoice_ref" in prompt
    assert "NEVER invent" in prompt
    assert 'empty string ("")' in prompt


@pytest.mark.asyncio
async def test_a_posted_entry_also_blocks_the_same_bill(
    coa: dict[str, Account],
) -> None:
    db = _FakeLedger(coa)
    contact = _Contact()
    existing = _posted_invoice(
        contact_id=contact.id, reference="INV-9001", total_pence=12345
    )
    db.add(existing)

    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(contact, True))
    ):
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice INV-9001", llm=_transport(_invoice("INV-9001"))
        )

    assert result.status == "error"
    assert result.error["type"] == "duplicate_document"
    assert result.duplicate_transaction_id == existing.id
    assert str(existing.id) in result.error["message"]
    assert "£123.45" in result.error["message"]
    assert "posted" in result.error["message"]
    assert db.drafts() == [existing]


# ---------------------------------------------------------------------------
# Route mapping — 409 {type, message, transaction_id} on BOTH paths
# ---------------------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


DUPLICATE_MESSAGE = (
    "Invoice INV-1001 for this supplier is already recorded as transaction "
    "11111111-1111-1111-1111-111111111111 (£120.00, draft); no new draft "
    "was created."
)


def _duplicate_result() -> OrchestrateResult:
    return OrchestrateResult.failure(
        "duplicate_document",
        DUPLICATE_MESSAGE,
        transaction_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
    )


def test_message_duplicate_document_maps_to_409(client: TestClient) -> None:
    with patch(
        "src.routes.orchestrator.orchestrate_message", new_callable=AsyncMock
    ) as mock:
        mock.return_value = _duplicate_result()
        response = client.post(
            "/api/v1/orchestrator/message",
            json={"message": "Supplier invoice INV-1001 for £120"},
        )

    assert response.status_code == 409
    assert response.json() == {
        "type": "duplicate_document",
        "message": DUPLICATE_MESSAGE,
        "transaction_id": "11111111-1111-1111-1111-111111111111",
    }


def test_document_duplicate_document_maps_to_409(client: TestClient) -> None:
    with (
        patch(
            "src.routes.orchestrator.extract_document_text",
            return_value="ACME OFFICE SUPPLIES LTD\nInvoice INV-1001\n",
        ),
        patch(
            "src.routes.orchestrator.orchestrate_document", new_callable=AsyncMock
        ) as mock,
    ):
        mock.return_value = _duplicate_result()
        response = client.post(
            "/api/v1/orchestrator/document",
            files={
                "file": (
                    "acme-invoice.pdf",
                    b"%PDF-1.4 the same bill",
                    "application/pdf",
                )
            },
        )

    assert response.status_code == 409
    body = response.json()
    assert body["type"] == "duplicate_document"
    assert body["transaction_id"] == "11111111-1111-1111-1111-111111111111"
    assert "£120.00" in body["message"]


def test_two_posts_of_one_bill_are_409_at_the_route(
    coa: dict[str, Account],
) -> None:
    """The full seam: two HTTP previews, the second refused by the REAL gate."""
    db = _FakeLedger(coa)
    contact = _Contact()
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        with (
            patch.object(
                ContactService,
                "find_or_create",
                AsyncMock(return_value=(contact, True)),
            ),
            patch(
                "src.services.orchestrator.call_llm",
                AsyncMock(return_value=_invoice()),
            ),
        ):
            db.queue_preview(scope_calls=2)
            first = client.post(
                "/api/v1/orchestrator/message",
                json={"message": "Supplier invoice INV-1001 for £120"},
            )
            db.queue_preview(scope_calls=2)
            second = client.post(
                "/api/v1/orchestrator/message",
                json={"message": "Supplier invoice INV-1001 for £120"},
            )
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous

    assert first.status_code == 200
    first_id = first.json()["preview"]["transaction_id"]

    assert second.status_code == 409
    body = second.json()
    assert body["type"] == "duplicate_document"
    assert body["transaction_id"] == first_id
    assert "£120.00" in body["message"]
    assert "draft" in body["message"]
    # Exactly ONE transaction row exists — the refusal created nothing.
    assert len(db.drafts()) == 1
