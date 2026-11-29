"""F63-4c — a line may name the US STATE its registration is in.

The state is a lookup KEY, not a rate: the resolver turns it into the
entity's ACTIVE US registration, and that row supplies the rate, the
stored label and the id exactly as naming the id would. A state the
entity is not registered in is refused with the registered states named,
so the assistant can ask instead of guess.

Rules pinned here:
* ``tax_jurisdiction_id`` and ``tax_state`` may both be named only when
  they agree (422 conflict otherwise — a GET echo must round-trip);
* the state normalises to upper case and must be two letters;
* a 'vat' / 'none' entity refuses a state, naming its tax system;
* a state with no ACTIVE registration is a 422 that lists the registered
  states, sorted;
* a resolving state books the registration's rate and stores its id.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from src.services.invoice_service import (
    InvoiceService,
    InvoiceServiceError,
    _invoice_to_response,
)
from src.validators.invoice import InvoiceLineCreate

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

_NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)


def _line(**overrides) -> InvoiceLineCreate:
    data = {
        "description": "Consulting",
        "quantity": 1,
        "unit_price": 10000,
        "vat_rate": "20%",
    }
    data.update(overrides)
    return InvoiceLineCreate(**data)


def _db(
    *, first=None, all_rows: list | None = None,
    first_rows: list | None = None,
) -> AsyncMock:
    """A session whose single-row and list queries answer separately.

    ``first`` is what a by-id / by-state lookup returns; ``all_rows`` is what
    the "every registration" lookup returns. Keeping them separate is what
    lets the not-registered case be exercised: the state lookup misses while
    the entity still has registrations to list.
    """
    db = AsyncMock()
    queue = list(first_rows or [])
    db.executed = []

    def _execute(stmt):
        db.executed.append(stmt)
        result = MagicMock()
        result.scalars.return_value.first.return_value = (
            queue.pop(0) if queue else first
        )
        result.scalars.return_value.all.return_value = list(all_rows or [])
        return result

    db.execute = AsyncMock(side_effect=_execute)
    return db


def _refusal(exc_info) -> str:
    return exc_info.value.error_type or ""


# ---------------------------------------------------------------------------
# The field
# ---------------------------------------------------------------------------


class TestTheField:
    def test_lower_case_normalises_to_upper(self) -> None:
        assert _line(tax_state="oh").tax_state == "OH"
        assert _line(tax_state="Ca").tax_state == "CA"

    def test_a_three_letter_code_is_rejected_by_the_schema(self) -> None:
        with pytest.raises(ValidationError):
            _line(tax_state="OHI")

    def test_it_is_optional(self) -> None:
        assert _line().tax_state is None


# ---------------------------------------------------------------------------
# Refusals that happen before any lookup
# ---------------------------------------------------------------------------


class TestRefusals:
    @pytest.mark.asyncio
    async def test_naming_both_is_refused_only_when_they_disagree(self) -> None:
        """A GET returns both id and state; an echoed line must round-trip.

        The refusal is for DISAGREEMENT — the id says one registration, the
        state another — not for naming them both.
        """
        # by-state answers CA, by-id answers OH: two different registrations.
        db = _db(first_rows=[CALIFORNIA, OHIO])
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                db,
                "sales_tax",
                _line(vat_rate=None, tax_jurisdiction_id=OHIO.id, tax_state="CA"),
                uuid.uuid4(),
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_conflict"

        # Agreeing: both answer the same row, so the line resolves normally.
        tax = await InvoiceService._resolve_line_tax(
            _db(first=OHIO),
            "sales_tax",
            _line(vat_rate=None, tax_jurisdiction_id=OHIO.id, tax_state="OH"),
            uuid.uuid4(),
        )
        assert tax.vat_rate_bp == 725
        assert tax.tax_jurisdiction_id == OHIO.id

    @pytest.mark.asyncio
    async def test_a_vat_entity_refuses_a_state_and_names_its_tax_system(
        self,
    ) -> None:
        db = _db()
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                db, "vat", _line(tax_state="OH"), uuid.uuid4()
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_allowed"
        assert "'vat'" in exc_info.value.message
        assert db.executed == []

    @pytest.mark.asyncio
    async def test_a_none_entity_refuses_a_state_and_names_its_tax_system(
        self,
    ) -> None:
        db = _db()
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                db, "none", _line(vat_rate=None, tax_state="OH"), uuid.uuid4()
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_allowed"
        assert "'none'" in exc_info.value.message
        assert db.executed == []


# ---------------------------------------------------------------------------
# The lookup
# ---------------------------------------------------------------------------


class TestResolution:
    @pytest.mark.asyncio
    async def test_a_resolving_state_books_the_registration_rate(self) -> None:
        db = _db(first=CALIFORNIA)
        tax = await InvoiceService._resolve_line_tax(
            db, "sales_tax", _line(vat_rate=None, tax_state="CA"), uuid.uuid4()
        )
        assert tax.vat_rate_bp == 825
        assert tax.vat_rate == "8.25%"
        assert tax.tax_jurisdiction_id == CALIFORNIA.id

        sql = str(db.executed[-1])
        assert "entity_tax_registrations.is_active" in sql
        assert "tax_jurisdictions.country" in sql
        assert "entity_tax_registrations.entity_id" in sql

    @pytest.mark.asyncio
    async def test_an_unregistered_state_lists_the_registered_ones_sorted(
        self,
    ) -> None:
        db = _db(first=None, all_rows=[OHIO, CALIFORNIA])
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                db, "sales_tax", _line(vat_rate=None, tax_state="TX"), uuid.uuid4()
            )
        assert exc_info.value.status_code == 422
        assert (
            _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_registered"
        )
        message = exc_info.value.message
        assert '"TX"' in message
        assert "registered: CA, OH" in message

    @pytest.mark.asyncio
    async def test_no_registrations_reads_registered_none(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db(first=None, all_rows=[]),
                "sales_tax",
                _line(vat_rate=None, tax_state="OH"),
                uuid.uuid4(),
            )
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_registered"
        assert "registered: none" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_a_generic_label_is_a_placeholder_under_a_state(self) -> None:
        """Chat/MCP cannot spell '8.25%': their facts enum has no US rates.

        Naming the state IS the claim about which registration applies; the
        generic 20% placeholder is ignored, exactly as the
        single-registration path already ignores it. A stated ZERO is not a
        placeholder though — naming a state and charging nothing contradicts
        itself (F63-4 G4), so it is refused.
        """
        tax = await InvoiceService._resolve_line_tax(
            _db(first=CALIFORNIA),
            "sales_tax",
            _line(vat_rate="20%", tax_state="CA"),
            uuid.uuid4(),
        )
        assert (tax.vat_rate_bp, tax.tax_jurisdiction_id) == (
            825,
            CALIFORNIA.id,
        )

        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db(first=CALIFORNIA),
                "sales_tax",
                _line(vat_rate="0%", tax_state="CA"),
                uuid.uuid4(),
            )
        assert _refusal(exc_info) == "invoice_line_tax_rate_mismatch"


# ---------------------------------------------------------------------------
# The response carries the state — without a lazy load
# ---------------------------------------------------------------------------


def _orm_invoice(line):
    from src.models.invoice import Invoice

    invoice = Invoice(
        id=uuid.uuid4(),
        contact_id=uuid.uuid4(),
        entity_id=None,
        status="draft",
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 7, 27),
        subtotal=10000,
        vat_total=825,
        total=10825,
        currency="USD",
        notes=None,
        created_at=_NOW,
        updated_at=_NOW,
        lines=[line],
    )
    line.invoice_id = invoice.id
    return invoice


def _orm_line():
    from src.models.invoice import InvoiceLine

    return InvoiceLine(
        id=uuid.uuid4(),
        description="Consulting",
        quantity=1,
        unit_price=10000,
        vat_rate="8.25%",
        vat_rate_bp=825,
        tax_jurisdiction_id=CALIFORNIA.id,
        reverse_charge=False,
        vat_amount=825,
        line_total=10825,
        sort_order=0,
    )


def test_the_response_names_the_stored_state_when_the_row_is_loaded() -> None:
    from src.models.tax import TaxJurisdiction

    line = _orm_line()
    line.tax_jurisdiction = TaxJurisdiction(
        id=CALIFORNIA.id,
        country="US",
        state="CA",
        locality=None,
        label=CALIFORNIA.label,
        rate_bp=825,
    )
    response = _invoice_to_response(_orm_invoice(line))
    assert response.lines[0].tax_state == "CA"
    assert response.lines[0].tax_jurisdiction_id == CALIFORNIA.id


def test_an_unloaded_row_leaves_the_state_absent_not_lazy_loaded(monkeypatch) -> None:
    """The contact_name rule: an unloaded relationship is left alone.

    The line's relationship here is an object whose ``state`` RAISES, and
    ``sa_inspect`` reports it unloaded. With the guard the mapper never
    touches it; without the guard this test fails instead of quietly
    returning None (which is what made the first version vacuous).
    """
    import src.services.invoice_service as svc

    class _Boom:
        @property
        def state(self):  # noqa: D401 — the assertion IS the test
            raise AssertionError("the mapper lazy-loaded tax_jurisdiction")

    line = _orm_line()
    line.tax_jurisdiction = _Boom()

    real_inspect = svc.sa_inspect

    def fake_inspect(obj):
        if obj is line:
            return SimpleNamespace(unloaded={"tax_jurisdiction"})
        return real_inspect(obj)

    monkeypatch.setattr(svc, "sa_inspect", fake_inspect)
    response = _invoice_to_response(_orm_invoice(line))
    assert response.lines[0].tax_state is None
