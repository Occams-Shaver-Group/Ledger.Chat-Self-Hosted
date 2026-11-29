"""F63-4c — a chat sale can name the state it is taxed in.

``_preview_chat_sale`` is the chat path that builds the invoice: it forwards
the fact's ``tax_state`` into ``InvoiceLineCreate`` and the resolver turns it
into the entity's registration. Two cases matter:

* a multi-state US company with ``tax_state="CA"`` drafts the invoice against
  the CA registration (825 bp), even though the facts' ``vat_rate`` is the
  generic 20% placeholder;
* without a state, the refusal reaches the caller as an
  ``OrchestrateResult.failure`` whose message names the registered states —
  that message is what the assistant reads to ASK instead of picking one.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.constructors.facts import parse_facts
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice
from src.services.invoice_service import InvoiceService
from src.services.orchestrator import _preview_chat_sale

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

OHIO = SimpleNamespace(
    id=uuid.uuid4(),
    country="US",
    state="OH",
    rate_bp=725,
    label="Ohio (state + local, blended)",
)
CALIFORNIA = SimpleNamespace(
    id=uuid.uuid4(),
    country="US",
    state="CA",
    rate_bp=825,
    label="California (state + local, blended)",
)

PREVIEW = {
    "legs": [
        {
            "account_code": "1100",
            "account_name": "Trade Debtors",
            "account_class": "Asset",
            "debit_pence": 10825,
            "credit_pence": 0,
            "description": "Consulting",
        },
        {
            "account_code": "4000",
            "account_name": "Sales",
            "account_class": "Revenue",
            "debit_pence": 0,
            "credit_pence": 10000,
            "description": "Consulting",
        },
        {
            "account_code": "2200",
            "account_name": "Sales Tax Payable",
            "account_class": "Liability",
            "debit_pence": 0,
            "credit_pence": 825,
            "description": "Consulting",
        },
    ],
    "total": 10825,
}


def _db(*, registration=None, registrations: list | None = None) -> AsyncMock:
    """A session that answers the registration query and nothing else."""
    contact = Contact(id=uuid.uuid4(), name="Acme Corp", status="active")
    entity = SimpleNamespace(
        id=uuid.uuid4(), tax_system="sales_tax", jurisdiction="US"
    )

    db = AsyncMock()
    db.added = []
    db.add = lambda obj: db.added.append(obj)

    async def get(model, pk, **kwargs):
        if model is Contact:
            return contact
        if model is Entity:
            return entity
        return None

    db.get = get

    def _registrations() -> MagicMock:
        result = MagicMock()
        result.scalars.return_value.first.return_value = registration
        result.scalars.return_value.all.return_value = list(registrations or [])
        return result

    def _empty() -> MagicMock:
        result = MagicMock()
        result.scalars.return_value.first.return_value = None
        result.scalars.return_value.all.return_value = []
        result.scalar_one_or_none.return_value = None
        result.scalar_one.return_value = 0
        return result

    db.executed = []

    def _execute(stmt):
        db.executed.append(stmt)
        return _registrations() if "tax_jurisdictions" in str(stmt) else _empty()

    db.execute = AsyncMock(side_effect=_execute)

    async def refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = obj.created_at or NOW
        obj.updated_at = obj.updated_at or NOW
        for line in getattr(obj, "lines", []):
            line.id = line.id or uuid.uuid4()
            line.invoice_id = obj.id

    db.refresh = refresh
    db.contact = contact
    db.entity = entity
    return db


def _facts(**overrides):
    data = {
        "customer_name": "Acme Corp",
        "invoice_date": "2026-11-29",
        "description": "Consulting",
        "net_pence": 10000,
        "vat_rate": "20%",
        "revenue_account_code": "4000",
    }
    data.update(overrides)
    return parse_facts("sales-invoice", data)


async def _preview(db, facts):
    return await _preview_chat_sale(
        db,
        facts,
        scope_id=db.entity.id,
        contact_id=db.contact.id,
        contact_obj=SimpleNamespace(name="Acme Corp", payment_terms=None),
        contact_payload={"id": str(db.contact.id), "name": "Acme Corp"},
        blocked_by_similarity=False,
        best_similar=None,
        captured_name=None,
        suggested_counterparty=None,
    )


@pytest.mark.asyncio
async def test_a_chat_sale_with_a_state_uses_that_registration() -> None:
    db = _db(registration=CALIFORNIA, registrations=[OHIO, CALIFORNIA])

    with patch.object(
        InvoiceService, "preview_invoice", AsyncMock(return_value=PREVIEW)
    ):
        result = await _preview(db, _facts(tax_state="CA"))

    assert result.status == "preview", result
    assert result.skill_id == "sales-invoice"

    invoice = next(o for o in db.added if isinstance(o, Invoice))
    line = invoice.lines[0]
    assert line.tax_jurisdiction_id == CALIFORNIA.id
    assert line.vat_rate_bp == 825
    assert line.vat_rate == "8.25%"
    assert line.vat_amount == 825

    # The lookup really filtered on CA: the state is a bound value, so the
    # compiled parameters are where the claim is visible.
    registration_stmt = next(
        s for s in db.executed if "tax_jurisdictions" in str(s)
    )
    params = registration_stmt.compile().params
    assert "CA" in [v for v in params.values() if isinstance(v, str)]


@pytest.mark.asyncio
async def test_without_a_state_the_refusal_names_the_states_for_the_assistant() -> None:
    db = _db(registration=None, registrations=[OHIO, CALIFORNIA])

    result = await _preview(db, _facts())

    assert result.status == "error", result
    assert result.error["type"] == "invoice_line_tax_jurisdiction_required"
    message = result.error["message"]
    assert "2 states" in message
    assert "OH" in message and "CA" in message
    assert not [o for o in db.added if isinstance(o, Invoice)]
