"""F63-4 C — what a line may say, per tax system.

One table, one place: create, re-price (PATCH) and credit-note all resolve a
line through ``InvoiceService._resolve_line_tax``, so the three paths cannot
disagree. The rows under test are the contract's:

| tax_system | line must carry | rate used | refused with 422 |
|---|---|---|---|
| vat       | a parseable label | the label | a jurisdiction id; an unparseable label; reverse charge at a non-zero rate |
| sales_tax | an ACTIVE US registration id | that row's rate_bp | a missing/foreign jurisdiction; a label that disagrees; reverse charge |
| none      | nothing | 0 | any rate above 0, any jurisdiction |
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.contact import Contact
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate, InvoiceUpdate

OHIO = SimpleNamespace(
    id=uuid.uuid4(),
    country="US",
    state="OH",
    rate_bp=725,
    label="Ohio (state + local, blended)",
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


def _line_raw(**overrides) -> InvoiceLineCreate:
    """A line that bypasses the pattern — the service must still refuse it."""
    data = {
        "description": "Consulting",
        "quantity": 1,
        "unit_price": 10000,
        "vat_rate": "twenty",
    }
    data.update(overrides)
    return InvoiceLineCreate.model_construct(**data)


def _db_with(rows: list) -> AsyncMock:
    """A session whose one query answers ``rows`` and RECORDS that query.

    ``db.executed`` holds the statements actually run, so the registration
    predicates can be asserted rather than assumed — the old fake returned
    rows no matter what was asked, which let a dropped ``is_active`` or
    ``country='US'`` filter pass unseen.
    """
    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.first.return_value = rows[0] if rows else None
    result.scalars.return_value.all.return_value = list(rows)
    db.executed = []

    def _execute(stmt):
        db.executed.append(stmt)
        return result

    db.execute = AsyncMock(side_effect=_execute)
    return db


def _refusal(exc_info) -> str:
    return exc_info.value.error_type or ""


# ---------------------------------------------------------------------------
# vat
# ---------------------------------------------------------------------------


class TestVatSystem:
    @pytest.mark.asyncio
    async def test_label_is_parsed_server_side(self) -> None:
        tax = await InvoiceService._resolve_line_tax(
            _db_with([]), "vat", _line(vat_rate="8.25%"), uuid.uuid4()
        )
        assert (tax.vat_rate_bp, tax.vat_rate) == (825, "8.25%")
        assert tax.tax_jurisdiction_id is None and not tax.reverse_charge

    @pytest.mark.asyncio
    async def test_jurisdiction_id_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]),
                "vat",
                _line(tax_jurisdiction_id=uuid.uuid4()),
                uuid.uuid4(),
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_allowed"

    @pytest.mark.asyncio
    async def test_unparseable_label_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]), "vat", _line_raw(), uuid.uuid4()
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_rate_invalid"
        assert "twenty" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_missing_label_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]), "vat", _line(vat_rate=None), uuid.uuid4()
            )
        assert _refusal(exc_info) == "invoice_line_tax_rate_required"

    @pytest.mark.asyncio
    async def test_reverse_charge_at_a_non_zero_rate_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]),
                "vat",
                _line(vat_rate="20%", reverse_charge=True),
                uuid.uuid4(),
            )
        assert _refusal(exc_info) == "invoice_line_reverse_charge_rated"

    @pytest.mark.asyncio
    async def test_reverse_charge_at_zero_is_accepted_and_stored(self) -> None:
        tax = await InvoiceService._resolve_line_tax(
            _db_with([]),
            "vat",
            _line(vat_rate="0%", reverse_charge=True),
            uuid.uuid4(),
        )
        assert tax.vat_rate_bp == 0
        assert tax.reverse_charge is True


# ---------------------------------------------------------------------------
# sales_tax
# ---------------------------------------------------------------------------


class TestSalesTaxSystem:
    @pytest.mark.asyncio
    async def test_missing_jurisdiction_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]), "sales_tax", _line(vat_rate=None), uuid.uuid4()
            )
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_required"
        assert "register the entity first" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_an_exempt_claim_needs_a_registration(self) -> None:
        """G3: an exempt claim does not make registration optional.

        The exempt short-circuit used to resolve BEFORE the registrations
        were read, so with zero registrations any sale could be recorded as
        exempt and "register the entity first" was advice, not a rule.
        """
        for label in ("0%", "exempt"):
            with pytest.raises(InvoiceServiceError) as exc_info:
                await InvoiceService._resolve_line_tax(
                    _db_with([]), "sales_tax", _line(vat_rate=label), uuid.uuid4()
                )
            assert exc_info.value.status_code == 422, label
            assert (
                _refusal(exc_info) == "invoice_line_tax_jurisdiction_required"
            ), label
            assert "register the entity first" in exc_info.value.message, label

    @pytest.mark.asyncio
    async def test_a_single_registration_answers_a_line_that_names_none(self) -> None:
        """One active US registration is a fact, not a guess: use it."""
        db = _db_with([OHIO])
        tax = await InvoiceService._resolve_line_tax(
            db, "sales_tax", _line(vat_rate=None), uuid.uuid4()
        )
        assert tax.vat_rate_bp == 725
        assert tax.vat_rate == "7.25%"
        assert tax.tax_jurisdiction_id == OHIO.id
        assert tax.reverse_charge is False

        sql = str(db.executed[-1])
        assert "entity_tax_registrations.is_active" in sql
        assert "tax_jurisdictions.country" in sql

    @pytest.mark.asyncio
    async def test_two_registrations_refuse_and_name_the_count(self) -> None:
        california = SimpleNamespace(
            id=uuid.uuid4(),
            country="US",
            state="CA",
            rate_bp=825,
            label="California (state + local, blended)",
        )
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([OHIO, california]),
                "sales_tax",
                _line(vat_rate=None),
                uuid.uuid4(),
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_required"
        assert "2 states" in exc_info.value.message
        assert "OH" in exc_info.value.message
        assert "CA" in exc_info.value.message

    @pytest.mark.asyncio
    async def test_a_single_registration_overrides_a_generic_label(self) -> None:
        """Chat/MCP send their default '20%' with no state; the row wins.

        A caller that cannot name a state is not making a claim about WHICH
        registration applies — the one row supplies the rate, label and id.
        """
        tax = await InvoiceService._resolve_line_tax(
            _db_with([OHIO]), "sales_tax", _line(vat_rate="20%"), uuid.uuid4()
        )
        assert tax.vat_rate_bp == 725
        assert tax.vat_rate == "7.25%"
        assert tax.tax_jurisdiction_id == OHIO.id

    @pytest.mark.asyncio
    async def test_a_stated_zero_under_one_registration_is_an_exempt_sale(self) -> None:
        """'0%'/'exempt' is a CLAIM, not a placeholder: do not tax it.

        Chat/MCP's default '20%' is a placeholder — the one registration wins.
        A stated ZERO says the sale is exempt, and booking 7.25% would charge
        tax the seller never charged. Naming the jurisdiction AND stating zero
        stays a 422: that pair contradicts itself.
        """
        for label in ("0%", "exempt"):
            tax = await InvoiceService._resolve_line_tax(
                _db_with([OHIO]), "sales_tax", _line(vat_rate=label), uuid.uuid4()
            )
            assert tax.vat_rate_bp == 0, label
            assert tax.vat_rate == label
            assert tax.tax_jurisdiction_id is None, label

    @pytest.mark.asyncio
    async def test_an_exempt_claim_needs_no_state_even_with_several(self) -> None:
        """An untaxed sale does not depend on WHERE it would have been taxed.

        Ordering matters: the registration-count refusal must not fire before
        the exempt claim, or a multi-state company could never record an
        exempt sale at all.
        """
        california = SimpleNamespace(
            id=uuid.uuid4(), country="US", state="CA", rate_bp=825,
            label="California (state + local, blended)",
        )
        tax = await InvoiceService._resolve_line_tax(
            _db_with([OHIO, california]), "sales_tax",
            _line(vat_rate="exempt"), uuid.uuid4(),
        )
        assert tax.vat_rate_bp == 0
        assert tax.tax_jurisdiction_id is None

    @pytest.mark.asyncio
    async def test_a_foreign_or_inactive_jurisdiction_is_refused(self) -> None:
        db = _db_with([])
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                db,
                "sales_tax",
                _line(vat_rate=None, tax_jurisdiction_id=uuid.uuid4()),
                uuid.uuid4(),
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_registered"

        # The refusal means "no ACTIVE US registration matched" — so the
        # statement really has to ask both questions. Dropping either filter
        # would make this test pass for the wrong reason.
        sql = str(db.executed[-1])
        assert "entity_tax_registrations.is_active IS true" in sql
        assert "tax_jurisdictions.country" in sql

    @pytest.mark.asyncio
    async def test_the_rate_and_label_come_from_the_row(self) -> None:
        db = _db_with([OHIO])
        tax = await InvoiceService._resolve_line_tax(
            db,
            "sales_tax",
            _line(vat_rate=None, tax_jurisdiction_id=OHIO.id),
            uuid.uuid4(),
        )
        assert tax.vat_rate_bp == 725
        # F63-4 corrections: the STORED label is the parseable rate, not the
        # jurisdiction's prose (which the line schema rejects).
        assert tax.vat_rate == "7.25%"
        assert tax.tax_jurisdiction_id == OHIO.id
        assert tax.reverse_charge is False

        # The query that produced it really filters on an ACTIVE US nexus.
        sql = str(db.executed[-1])
        assert "entity_tax_registrations.is_active" in sql
        assert "tax_jurisdictions.country" in sql
        assert "entity_tax_registrations.entity_id" in sql

    @pytest.mark.asyncio
    async def test_an_agreeing_label_is_accepted(self) -> None:
        tax = await InvoiceService._resolve_line_tax(
            _db_with([OHIO]),
            "sales_tax",
            _line(vat_rate="7.25%", tax_jurisdiction_id=OHIO.id),
            uuid.uuid4(),
        )
        assert tax.vat_rate == "7.25%"

    @pytest.mark.asyncio
    async def test_a_disagreeing_label_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([OHIO]),
                "sales_tax",
                _line(vat_rate="20%", tax_jurisdiction_id=OHIO.id),
                uuid.uuid4(),
            )
        assert _refusal(exc_info) == "invoice_line_tax_rate_mismatch"

    @pytest.mark.asyncio
    async def test_reverse_charge_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([OHIO]),
                "sales_tax",
                _line(
                    vat_rate=None,
                    tax_jurisdiction_id=OHIO.id,
                    reverse_charge=True,
                ),
                uuid.uuid4(),
            )
        assert _refusal(exc_info) == "invoice_line_reverse_charge_not_allowed"


# ---------------------------------------------------------------------------
# none
# ---------------------------------------------------------------------------


class TestNoTaxSystem:
    @pytest.mark.asyncio
    async def test_a_rated_line_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]), "none", _line(vat_rate="20%"), uuid.uuid4()
            )
        assert exc_info.value.status_code == 422
        assert _refusal(exc_info) == "invoice_line_tax_rate_not_allowed"

    @pytest.mark.asyncio
    async def test_nothing_is_a_zero_rate(self) -> None:
        for label in (None, "0%", "exempt"):
            tax = await InvoiceService._resolve_line_tax(
                _db_with([]), "none", _line(vat_rate=label), uuid.uuid4()
            )
            assert tax.vat_rate_bp == 0

    @pytest.mark.asyncio
    async def test_a_jurisdiction_is_refused(self) -> None:
        with pytest.raises(InvoiceServiceError) as exc_info:
            await InvoiceService._resolve_line_tax(
                _db_with([]),
                "none",
                _line(vat_rate=None, tax_jurisdiction_id=uuid.uuid4()),
                uuid.uuid4(),
            )
        assert _refusal(exc_info) == "invoice_line_tax_jurisdiction_not_allowed"


# ---------------------------------------------------------------------------
# The table is wired into create_invoice (not just available)
# ---------------------------------------------------------------------------


def _create_db(entity) -> AsyncMock:
    contact = Contact(id=uuid.uuid4(), name="Customer", status="active")
    db = AsyncMock()
    db.add = MagicMock()

    async def get(model, pk, **kwargs):
        if model is Contact:
            return contact
        return entity

    db.get = get

    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalar_one.return_value = 0
    db.execute.return_value = result

    async def refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = obj.created_at or _NOW
        obj.updated_at = obj.updated_at or _NOW
        for line in getattr(obj, "lines", []):
            line.id = line.id or uuid.uuid4()
            line.invoice_id = obj.id

    db.refresh = refresh
    return db


@pytest.mark.asyncio
async def test_create_refuses_a_rated_line_on_a_none_entity() -> None:
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, tax_system="none", jurisdiction="US")
    db = _create_db(entity)
    data = InvoiceCreate(
        contact_id=uuid.uuid4(),
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 6, 27),
        entity_id=entity_id,
        lines=[_line(vat_rate="20%")],
    )

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.create_invoice(db, data)
    assert exc_info.value.status_code == 422
    assert _refusal(exc_info) == "invoice_line_tax_rate_not_allowed"


@pytest.mark.asyncio
async def test_create_stores_basis_points_for_a_non_uk_rate() -> None:
    """A 'vat' entity may carry 8.25%: the line stores 825 bp and 825 pence."""
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, tax_system="vat", jurisdiction="GB")
    db = _create_db(entity)
    data = InvoiceCreate(
        contact_id=uuid.uuid4(),
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 6, 27),
        entity_id=entity_id,
        lines=[_line(vat_rate="8.25%")],
    )

    response = await InvoiceService.create_invoice(db, data)
    line = response.lines[0]
    assert line.vat_rate == "8.25%"
    assert line.vat_rate_bp == 825
    assert line.vat_amount == 825
    assert response.vat_total == 825


# ---------------------------------------------------------------------------
# The same table governs re-price and credit-note
# ---------------------------------------------------------------------------


def _draft_invoice(entity_id, vat_rate: str = "20%") -> SimpleNamespace:
    line = SimpleNamespace(
        unit_price=10000,
        quantity=1,
        revenue_account_code="4000",
        vat_rate=vat_rate,
        vat_rate_bp=2000,
        reverse_charge=False,
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        entity_id=entity_id,
        status="draft",
        transaction_id=None,
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 6, 27),
        subtotal=10000,
        vat_total=2000,
        total=12000,
        currency="GBP",
        notes=None,
        lines=[line],
    )


@pytest.mark.asyncio
async def test_re_price_refuses_a_rated_line_on_a_none_entity() -> None:
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, tax_system="none", jurisdiction="US")
    invoice = _draft_invoice(entity_id)
    db = _create_db(entity)
    result = MagicMock()
    result.scalar_one_or_none.return_value = invoice
    db.execute.return_value = result

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.update_invoice(
            db,
            invoice.id,
            InvoiceUpdate(lines=[_line(vat_rate="20%")]),
        )
    assert _refusal(exc_info) == "invoice_line_tax_rate_not_allowed"


@pytest.mark.asyncio
async def test_credit_note_refuses_a_rated_line_on_a_none_entity() -> None:
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, tax_system="none", jurisdiction="US")
    invoice = _draft_invoice(entity_id)
    invoice.status = "sent"
    db = _create_db(entity)

    # The invoice load goes through db.get(Invoice, ...); the entity load
    # inside the resolver goes through _entity_tax_system -> db.get(Entity).
    async def get_dispatch(model, pk, **kwargs):
        from src.models.entity import Entity

        return entity if model is Entity else invoice

    db.get = get_dispatch

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.create_credit_note(
            db, invoice.id, lines=[_line(vat_rate="20%")]
        )
    assert _refusal(exc_info) == "invoice_line_tax_rate_not_allowed"


# ---------------------------------------------------------------------------
# Corrections after independent verification — a US label must round-trip
# ---------------------------------------------------------------------------


def _us_invoice_db(entity) -> AsyncMock:
    """A session for create-then-re-price of one sales-tax invoice."""
    contact = Contact(id=uuid.uuid4(), name="Customer", status="active")
    created: list = []
    db = AsyncMock()
    db.add = lambda obj: created.append(obj)

    async def get(model, pk, **kwargs):
        return contact if model is Contact else entity

    db.get = get

    def _jurisdiction():
        result = MagicMock()
        result.scalars.return_value.first.return_value = OHIO
        result.scalars.return_value.all.return_value = [OHIO]
        return result

    def _generic():
        result = MagicMock()
        result.scalar_one_or_none.return_value = created[0] if created else None
        result.scalars.return_value.all.return_value = []
        result.scalar_one.return_value = 0
        return result

    db.execute = AsyncMock(
        side_effect=lambda stmt: (
            _jurisdiction() if "tax_jurisdictions" in str(stmt) else _generic()
        )
    )

    async def refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = obj.created_at or _NOW
        obj.updated_at = obj.updated_at or _NOW
        for line in getattr(obj, "lines", []):
            line.id = line.id or uuid.uuid4()
            line.invoice_id = obj.id

    db.refresh = refresh
    return db


@pytest.mark.asyncio
async def test_a_us_invoice_with_one_registration_and_no_id_books_that_rate() -> None:
    """The chat/MCP shape: no jurisdiction id, the tool's default 20% label.

    With one active OH registration the invoice books 725 bp / 725 pence and
    stores OH's id, instead of refusing every US sale from chat.
    """
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, tax_system="sales_tax", jurisdiction="US")
    db = _us_invoice_db(entity)

    created = await InvoiceService.create_invoice(
        db,
        InvoiceCreate(
            contact_id=uuid.uuid4(),
            issue_date=date(2026, 6, 27),
            due_date=date(2026, 7, 27),
            entity_id=entity_id,
            lines=[_line(vat_rate="20%")],
        ),
    )
    line = created.lines[0]
    assert line.vat_rate_bp == 725
    assert line.vat_amount == 725
    assert line.tax_jurisdiction_id == OHIO.id
    assert line.vat_rate == "7.25%"


@pytest.mark.asyncio
async def test_a_us_lines_stored_label_round_trips_and_re_prices_identically() -> None:
    """GET → PATCH an unchanged US line is not a 422, and re-prices equal.

    The defect: the line stored the jurisdiction's prose ("Ohio (state +
    local, blended)"), which ``InvoiceLineCreate.vat_rate`` rejects — so
    echoing the line back was refused. The stored label is now derived from
    the basis points, and the re-price lands on the same pence.
    """
    entity_id = uuid.uuid4()
    entity = SimpleNamespace(id=entity_id, tax_system="sales_tax", jurisdiction="US")
    db = _us_invoice_db(entity)

    created = await InvoiceService.create_invoice(
        db,
        InvoiceCreate(
            contact_id=uuid.uuid4(),
            issue_date=date(2026, 6, 27),
            due_date=date(2026, 7, 27),
            entity_id=entity_id,
            lines=[_line(vat_rate=None, tax_jurisdiction_id=OHIO.id)],
        ),
    )
    line = created.lines[0]
    assert line.vat_rate == "7.25%"
    assert line.vat_amount == 725

    echo = InvoiceLineCreate(
        description=line.description,
        quantity=line.quantity,
        unit_price=line.unit_price,
        vat_rate=line.vat_rate,
        tax_jurisdiction_id=line.tax_jurisdiction_id,
    )
    updated = await InvoiceService.update_invoice(
        db, created.id, InvoiceUpdate(lines=[echo])
    )
    assert updated.lines[0].vat_rate == "7.25%"
    assert updated.lines[0].vat_amount == line.vat_amount
    assert updated.vat_total == created.vat_total


# ---------------------------------------------------------------------------
# E — reverse charge is visible or it is not real
# ---------------------------------------------------------------------------


def _renderable_invoice(reverse_charge: bool) -> SimpleNamespace:
    line = SimpleNamespace(
        description="Consulting",
        vat_rate="0%",
        quantity=1,
        unit_price=10000,
        vat_amount=0,
        line_total=10000,
        reverse_charge=reverse_charge,
    )
    return SimpleNamespace(
        reference="INV-2026-0001",
        status="draft",
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 7, 27),
        currency="GBP",
        contact=None,
        notes=None,
        subtotal=10000,
        vat_total=0,
        total=10000,
        lines=[line],
    )


def _seller() -> SimpleNamespace:
    return SimpleNamespace(
        name="Acme Ltd",
        address_line1="1 High Street",
        address_line2=None,
        city="London",
        postcode="E1 1AA",
        country="United Kingdom",
        company_number=None,
        vat_registered=False,
        vat_number=None,
        email=None,
        phone=None,
    )


@pytest.mark.asyncio
async def test_a_reverse_charged_invoice_prints_the_note(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService,
        "_resolve_invoice_seller",
        AsyncMock(return_value=_seller()),
    )
    html = await InvoiceService.render_invoice_html(
        AsyncMock(), _renderable_invoice(reverse_charge=True)
    )
    assert (
        "Reverse charge: VAT to be accounted for by the recipient." in html
    )


@pytest.mark.asyncio
async def test_an_ordinary_invoice_does_not_print_the_note(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        InvoiceService,
        "_resolve_invoice_seller",
        AsyncMock(return_value=_seller()),
    )
    html = await InvoiceService.render_invoice_html(
        AsyncMock(), _renderable_invoice(reverse_charge=False)
    )
    assert "accounted for by the recipient" not in html
