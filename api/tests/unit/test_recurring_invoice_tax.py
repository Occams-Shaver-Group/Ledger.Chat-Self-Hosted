"""F63-4 — the recurring invoice path uses the ONE tax pipeline.

``RecurringService`` used to carry a second arithmetic: ``VAT_MULTIPLIERS``
with a float ``round()`` and its own ``_calculate_vat``, and
``_create_invoice_from_template`` built ``InvoiceLine`` rows directly — no
``entity_id``, no basis points, no jurisdiction, ``currency="GBP"``. A live
path (``POST /recurring/process``) that booked different pence from every
other invoice and silently zero for any label outside the four UK ones.

These tests are the witness: a GB entity's 20% template stores 2000 bp and
2000 pence, a US entity's template without a jurisdiction is refused before
any invoice exists, and an unparseable label is refused BY NAME.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from src.models.recurring import RecurringInvoice, RecurringTemplate
from src.services.recurring_service import (
    RecurringProcessResult,
    RecurringService,
    RecurringServiceError,
)

NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)


def _entity(currency: str, tax_system: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        currency=currency,
        tax_system=tax_system,
        jurisdiction="US" if tax_system == "sales_tax" else "GB",
    )


class _Db:
    """A session that answers the two reads the path makes and records writes.

    ``select(Entity)`` → the active entities (none, one, or several);
    anything else → the sales-tax jurisdiction lookup (no registration in
    these tests). ``add`` is the write log the assertions inspect.
    """

    def __init__(self, entities: list, jurisdiction=None) -> None:
        self.entities = entities
        self.jurisdiction = jurisdiction
        self.added: list = []
        self.commits = 0

    async def execute(self, stmt):
        result = MagicMock()
        if "FROM entities" in str(stmt):
            result.scalars.return_value.all.return_value = list(self.entities)
        else:
            result.scalars.return_value.first.return_value = self.jurisdiction
            result.scalars.return_value.all.return_value = (
                [self.jurisdiction] if self.jurisdiction is not None else []
            )
        return result

    async def get(self, model, pk, **kwargs):
        return self.entities[0] if model.__name__ == "Entity" and self.entities else None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


def _template_with(items: list) -> tuple[RecurringTemplate, RecurringInvoice]:
    template = RecurringTemplate(
        id=uuid.uuid4(),
        name="Monthly retainer",
        template_type="invoice",
        frequency="monthly",
        next_run_date=date(2026, 7, 1),
        end_type="never",
        is_active=True,
        run_count=0,
        created_at=NOW,
        updated_at=NOW,
    )
    detail = RecurringInvoice(
        id=uuid.uuid4(),
        template_id=template.id,
        contact_id=uuid.uuid4(),
        items=items,
        payment_terms="Net 30",
        notes=None,
    )
    return template, detail


TWENTY_PERCENT = [
    {"description": "Consulting", "quantity": 2, "unit_price": 10000, "vat_rate": "20%"}
]


@pytest.mark.asyncio
async def test_a_gb_entity_invoice_carries_entity_currency_and_basis_points() -> None:
    entity = _entity("GBP", "vat")
    db = _Db([entity])
    template, detail = _template_with(TWENTY_PERCENT)

    await RecurringService._create_invoice_from_template(db, template, detail)

    assert len(db.added) == 1
    invoice = db.added[0]
    assert invoice.entity_id == entity.id
    assert invoice.currency == "GBP"
    assert invoice.subtotal == 20000
    assert invoice.vat_total == 4000  # floor(20000 × 2000 / 10000)
    line = invoice.lines[0]
    assert line.vat_rate == "20%"
    assert line.vat_rate_bp == 2000
    assert line.vat_amount == 4000
    assert line.tax_jurisdiction_id is None


@pytest.mark.asyncio
async def test_a_fractional_rate_books_the_same_pence_as_vat_math() -> None:
    """8.25% of 100.00 is 825, not 8 — the old float lookup booked 0."""
    entity = _entity("GBP", "vat")
    db = _Db([entity])
    template, detail = _template_with(
        [{"description": "Consulting", "quantity": 1, "unit_price": 10000, "vat_rate": "8.25%"}]
    )

    await RecurringService._create_invoice_from_template(db, template, detail)

    line = db.added[0].lines[0]
    assert (line.vat_rate_bp, line.vat_amount) == (825, 825)


@pytest.mark.asyncio
async def test_a_us_entity_without_a_jurisdiction_is_refused_and_writes_nothing() -> None:
    entity = _entity("USD", "sales_tax")
    db = _Db([entity])
    template, detail = _template_with(TWENTY_PERCENT)

    with pytest.raises(Exception) as exc_info:
        await RecurringService._create_invoice_from_template(db, template, detail)

    message = str(getattr(exc_info.value, "message", exc_info.value))
    assert "tax_jurisdiction_id" in message
    assert getattr(exc_info.value, "status_code", None) == 422
    assert db.added == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_an_unknown_rate_label_is_refused_by_name() -> None:
    """A label the schema cannot parse is refused at the template boundary.

    ``19%`` is legal now (the four UK labels are no longer the whole
    vocabulary); the label that cannot mean anything — "twenty" — is not,
    and the refusal names the field.
    """
    entity = _entity("GBP", "vat")
    db = _Db([entity])
    template, detail = _template_with(
        [{"description": "Consulting", "quantity": 1, "unit_price": 10000, "vat_rate": "twenty"}]
    )

    with pytest.raises(ValidationError) as exc_info:
        await RecurringService._create_invoice_from_template(db, template, detail)

    assert "vat_rate" in str(exc_info.value)
    assert db.added == []


@pytest.mark.asyncio
async def test_an_ambiguous_entity_is_the_services_own_409() -> None:
    db = _Db([_entity("GBP", "vat"), _entity("USD", "sales_tax")])
    template, detail = _template_with(TWENTY_PERCENT)

    with pytest.raises(RecurringServiceError) as exc_info:
        await RecurringService._create_invoice_from_template(db, template, detail)

    assert exc_info.value.status_code == 409
    assert db.added == []


@pytest.mark.asyncio
async def test_no_active_entity_keeps_the_legacy_gbp_vat_book() -> None:
    db = _Db([])
    template, detail = _template_with(TWENTY_PERCENT)

    await RecurringService._create_invoice_from_template(db, template, detail)

    invoice = db.added[0]
    assert invoice.entity_id is None
    assert invoice.currency == "GBP"
    assert invoice.lines[0].vat_rate_bp == 2000
    assert invoice.vat_total == 4000


# ---------------------------------------------------------------------------
# G1 — a refusal in one template is reported and must not stop the others
# ---------------------------------------------------------------------------


class _ProcessDb:
    """A session for one ``process_due_templates`` pass.

    It answers the due-template query, the ENTITY query (through the patched
    ``get_active_entity``) and the registration query. Writes are the log.
    """

    def __init__(self, templates: list, entities: list) -> None:
        self.templates = templates
        self.entities = {entity.id: entity for entity in entities}
        self.added: list = []
        self.commits = 0

    async def execute(self, stmt):
        text = str(stmt)
        result = MagicMock()
        if "FROM recurring_templates" in text:
            result.scalars.return_value.all.return_value = list(self.templates)
        elif "FROM entities" in text:
            result.scalars.return_value.all.return_value = list(
                self.entities.values()
            )
        else:  # the ACTIVE US registration lookup → none in this book
            result.scalars.return_value.all.return_value = []
        return result

    async def get(self, model, pk, **kwargs):
        if model.__name__ == "Entity":
            return self.entities.get(pk)
        return None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_a_failing_template_is_reported_and_the_good_one_still_runs(
    monkeypatch, caplog
) -> None:
    """One GB invoice + one US invoice with no jurisdiction, in one pass.

    The US template's 422 used to be swallowed by ``except Exception:
    continue`` with no log: the endpoint answered "Processed 0" and the
    template stayed due forever. Now the pass returns processed=1 and one
    named failure, the GB template advances, and the US one stays due.
    """
    gb = _entity("GBP", "vat")
    us = _entity("USD", "sales_tax")
    gb_template, gb_detail = _template_with(TWENTY_PERCENT)
    us_template, us_detail = _template_with(
        [{"description": "Consulting", "quantity": 1, "unit_price": 10000}]
    )
    gb_template.recurring_invoice = gb_detail
    us_template.recurring_invoice = us_detail
    db = _ProcessDb([us_template, gb_template], [gb, us])

    # Each template resolves the active book; this is the mixed-entity case.
    # The US one is FIRST, so the good one behind it must still run.
    monkeypatch.setattr(
        "src.services.entity_service.get_active_entity",
        AsyncMock(side_effect=[us, gb]),
    )

    with caplog.at_level(
        logging.WARNING, logger="src.services.recurring_service"
    ):
        result = await RecurringService.process_due_templates(db)

    assert isinstance(result, RecurringProcessResult)
    assert result.processed == 1
    assert len(result.failures) == 1
    failed_id, reason = result.failures[0]
    assert failed_id == str(us_template.id)
    assert "tax_jurisdiction_id" in reason

    # The good one advanced; the failed one is still due for the next pass.
    assert gb_template.next_run_date == date(2026, 8, 1)
    assert gb_template.run_count == 1
    assert us_template.next_run_date == date(2026, 7, 1)
    assert us_template.run_count == 0

    # And the failure is in the log BY NAME, not swallowed.
    assert any(
        "recurring template" in record.message
        and str(us_template.id) in record.getMessage()
        for record in caplog.records
    )
