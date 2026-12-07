"""F58 — a draft invoice is corrected in place, and every response names
the customer.

Two defects sat behind the same report: a chat sale created the right
invoice for the right contact, but the card showed a blank Customer because
the browser only had the contact id and an `invoiceContactName()` that could
not name an id it had not cached — and there was no way at all to fix a
wrong field afterwards except rejecting the draft and re-running the sale.

So this pins both halves:

* ``InvoiceResponse.contact_name`` is filled from the invoice's own
  ``contact`` relationship (selectin-loaded), on every response path — the
  chat sale's included;
* ``InvoiceService.update_invoice`` edits a draft's customer, dates, lines
  and notes, recomputing VAT and totals exactly as the create path does,
  and refuses the moment a journal exists (draft or posted) or the invoice
  has left draft.

Runs against the real in-memory SQLite world shared with the F57 tests (the
codebase's hand-written DDL pattern for PostgreSQL-native models), through
the real invoice service and posting builder.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from src.models.contact import Contact
from src.models.invoice import Invoice, InvoiceLine
from src.services.invoice_service import (
    ContactNotFoundError,
    InvoiceService,
    InvoiceServiceError,
)
from src.services.orchestrator import orchestrate_message
from src.validators.invoice import (
    InvoiceCreate,
    InvoiceLineCreate,
    InvoiceUpdate,
)
from tests.integration.test_f57_chat_sale_invoice import (
    NOW,
    SALE_RAW,
    TODAY,
    _fake_llm,
    _make_world,
)

WEB_DEV = InvoiceLineCreate(
    description="Web development",
    quantity=1,
    unit_price=100000,
    vat_rate="20%",
    revenue_account_code="4010",
)
HOSTING = InvoiceLineCreate(
    description="Hosting",
    quantity=1,
    unit_price=20000,
    vat_rate="0%",
    revenue_account_code="4000",
)


@pytest.fixture
async def world():
    w = await _make_world()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


def _create_data(world, *, lines=None, notes=None) -> InvoiceCreate:
    return InvoiceCreate(
        contact_id=world.customer.id,
        issue_date=TODAY,
        due_date=TODAY + timedelta(days=30),
        lines=list(lines or [WEB_DEV]),
        notes=notes,
    )


async def _create(world, **kwargs):
    return await InvoiceService.create_invoice(
        world.db, _create_data(world, **kwargs)
    )


def _leg_map(preview) -> dict[str, tuple[int, int]]:
    totals: dict[str, list[int]] = {}
    for leg in preview["legs"]:
        entry = totals.setdefault(leg["account_code"], [0, 0])
        entry[0] += leg["debit_pence"]
        entry[1] += leg["credit_pence"]
    return {code: (debit, credit) for code, (debit, credit) in totals.items()}


# ---------------------------------------------------------------------------
# F58(a) — every response names the customer
# ---------------------------------------------------------------------------


async def test_chat_sale_response_carries_the_customer_name(world) -> None:
    """The reported chat sale, by name: the invoice's response says who.

    A stale client-side contact cache must not be able to blank the customer:
    the name travels on the invoice response itself.
    """
    world.customer.name = "SweetMoments.me"
    await world.db.commit()
    raw = SALE_RAW.replace("ASYS.co.me", "SweetMoments.me")

    result = await orchestrate_message(
        world.db,
        "I just sold a Web Dev project to SweetMoments.me for GBP5000 "
        "due in 14 days",
        llm=_fake_llm(raw),
    )
    assert result.status == "preview", result.error
    assert result.invoice_id is not None

    fetched = await InvoiceService.get_invoice(world.db, result.invoice_id)
    assert fetched is not None
    assert fetched.contact_name == "SweetMoments.me"

    listed, total = await InvoiceService.list_invoices(world.db)
    assert total == 1
    assert listed[0].contact_name == "SweetMoments.me"


async def test_create_response_carries_the_customer_name(world) -> None:
    created = await _create(world)
    assert created.contact_name == "ASYS.co.me"
    assert created.contact_name == world.customer.name


# ---------------------------------------------------------------------------
# F58(b) — editing a draft
# ---------------------------------------------------------------------------


async def test_edit_replaces_lines_recomputes_totals_and_changes_the_legs(
    world,
) -> None:
    """Replace-all lines: totals recomputed, account kept, preview moves."""
    created = await _create(world, lines=[WEB_DEV, HOSTING])
    assert (created.subtotal, created.vat_total, created.total) == (
        120000, 20000, 140000,
    )
    before = await InvoiceService.preview_invoice(world.db, created.id)
    assert _leg_map(before) == {
        "1100": (140000, 0),
        "4000": (0, 20000),
        "4010": (0, 100000),
        "2210": (0, 20000),
    }

    updated = await InvoiceService.update_invoice(
        world.db,
        created.id,
        InvoiceUpdate(
            lines=[
                InvoiceLineCreate(
                    description="Web development — corrected",
                    quantity=2,
                    unit_price=50000,
                    vat_rate="20%",
                    revenue_account_code="4010",
                )
            ]
        ),
    )

    assert (updated.subtotal, updated.vat_total, updated.total) == (
        100000, 20000, 120000,
    )
    assert len(updated.lines) == 1
    line = updated.lines[0]
    assert line.description == "Web development — corrected"
    assert (line.quantity, line.unit_price) == (2, 50000)
    # Re-priced by the create path's helper, and the per-line account kept.
    assert (line.vat_amount, line.line_total) == (20000, 120000)
    assert line.revenue_account_code == "4010"
    assert line.sort_order == 0
    assert updated.contact_name == "ASYS.co.me"

    # Replace-all, not append: the database holds exactly the new line.
    rows = (
        await world.db.execute(
            select(InvoiceLine).where(InvoiceLine.invoice_id == created.id)
        )
    ).scalars().all()
    assert len(rows) == 1

    # The DR/CR the preview shows moves with the edit (4000's leg is gone).
    after = await InvoiceService.preview_invoice(world.db, created.id)
    assert _leg_map(after) == {
        "1100": (120000, 0),
        "4010": (0, 100000),
        "2210": (0, 20000),
    }
    assert after["total"] == 120000 and after["balanced"] is True


async def test_edit_dates_and_notes_only_touches_what_was_sent(world) -> None:
    """An absent field is left alone; a present-but-null notes clears it."""
    created = await _create(world, notes="Customer PO: PO-1")

    moved = await InvoiceService.update_invoice(
        world.db,
        created.id,
        InvoiceUpdate(due_date=TODAY + timedelta(days=45)),
    )
    assert moved.due_date == TODAY + timedelta(days=45)
    assert moved.issue_date == TODAY
    assert moved.notes == "Customer PO: PO-1"  # not wiped by the PATCH

    cleared = await InvoiceService.update_invoice(
        world.db, created.id, InvoiceUpdate(notes=None)
    )
    assert cleared.notes is None
    assert len(cleared.lines) == 1


async def test_edit_moves_the_invoice_to_another_customer(world) -> None:
    created = await _create(world)
    other = Contact(
        id=uuid.uuid4(),
        type="customer",
        name="SweetMoments.me",
        company=None,
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="GB",
        vat_number=None,
        payment_terms="Net 14",
        default_gl_account_id=None,
        currency="GBP",
        status="active",
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )
    world.db.add(other)
    await world.db.commit()

    updated = await InvoiceService.update_invoice(
        world.db, created.id, InvoiceUpdate(contact_id=other.id)
    )
    assert updated.contact_id == other.id
    assert updated.contact_name == "SweetMoments.me"

    stored = await world.db.get(Invoice, created.id)
    assert stored.contact_id == other.id


async def test_edit_refuses_once_a_draft_journal_exists(world) -> None:
    """A journal draft is an approval in flight: the amounts are frozen."""
    created = await _create(world)
    invoice = await world.db.get(Invoice, created.id)
    tx = await InvoiceService.post_invoice_gl(world.db, invoice)
    assert invoice.transaction_id == tx.id
    assert tx.status == "draft"

    with pytest.raises(InvoiceServiceError) as caught:
        await InvoiceService.update_invoice(
            world.db, created.id, InvoiceUpdate(notes="changed after review")
        )
    assert caught.value.status_code == 422
    assert caught.value.error_type == "invoice_not_editable"
    assert "reject" in caught.value.message.lower()
    assert "recreate" in caught.value.message.lower()


async def test_edit_refuses_a_posted_journal(world) -> None:
    """A posted journal is append-only: the invoice is refused, not edited."""
    created = await _create(world)
    outcome = await InvoiceService.approve_invoice(world.db, created.id, None, system_reason="test")
    assert outcome["status"] == "posted"

    with pytest.raises(InvoiceServiceError) as caught:
        await InvoiceService.update_invoice(
            world.db,
            created.id,
            InvoiceUpdate(lines=[HOSTING]),
        )
    assert caught.value.status_code == 422
    assert caught.value.error_type == "invoice_not_editable"

    # Nothing moved: the approved amounts are intact.
    stored = await world.db.get(Invoice, created.id)
    await world.db.refresh(stored)
    assert stored.total == 120000
    assert [line.description for line in stored.lines] == ["Web development"]


async def test_edit_refuses_a_non_draft(world) -> None:
    created = await _create(world)
    invoice = await world.db.get(Invoice, created.id)
    invoice.status = "sent"
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as caught:
        await InvoiceService.update_invoice(
            world.db, created.id, InvoiceUpdate(notes="late")
        )
    assert caught.value.status_code == 422
    assert caught.value.error_type is None  # the lifecycle error, not a code


async def test_edit_due_before_issue_is_a_422_not_an_integrity_error(world) -> None:
    created = await _create(world)

    with pytest.raises(InvoiceServiceError) as caught:
        await InvoiceService.update_invoice(
            world.db,
            created.id,
            InvoiceUpdate(due_date=TODAY - timedelta(days=1)),
        )
    assert caught.value.status_code == 422
    assert caught.value.error_type == "invoice_due_date_before_issue"
    assert "due date" in caught.value.message.lower()
    assert "issue date" in caught.value.message.lower()

    # The effective pair is checked too: moving the issue date past the
    # stored due date is the same refusal.
    with pytest.raises(InvoiceServiceError) as caught2:
        await InvoiceService.update_invoice(
            world.db,
            created.id,
            InvoiceUpdate(issue_date=TODAY + timedelta(days=40)),
        )
    assert caught2.value.error_type == "invoice_due_date_before_issue"

    stored = await world.db.get(Invoice, created.id)
    await world.db.refresh(stored)
    assert stored.issue_date == TODAY
    assert stored.due_date == TODAY + timedelta(days=30)


async def test_edit_unknown_contact_is_a_404(world) -> None:
    created = await _create(world)
    with pytest.raises(ContactNotFoundError) as caught:
        await InvoiceService.update_invoice(
            world.db, created.id, InvoiceUpdate(contact_id=uuid.uuid4())
        )
    assert caught.value.status_code == 404


async def test_edit_unknown_invoice_is_a_404(world) -> None:
    with pytest.raises(InvoiceServiceError) as caught:
        await InvoiceService.update_invoice(
            world.db, uuid.uuid4(), InvoiceUpdate(notes="nowhere")
        )
    assert caught.value.status_code == 404


def test_an_empty_patch_is_refused_by_the_validator() -> None:
    """At least one field: an empty PATCH is a client bug, not a no-op."""
    with pytest.raises(ValidationError):
        InvoiceUpdate()


# ---------------------------------------------------------------------------
# F64-3 — a draft foreign invoice stores its rate and can have it corrected
# ---------------------------------------------------------------------------


async def test_a_foreign_draft_stores_the_rate_and_previews_base(world) -> None:
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            currency="EUR",
            exchange_rate="0.85",
            lines=[WEB_DEV],
        ),
    )
    assert created.currency == "EUR"
    assert created.exchange_rate_e8 == 85_000_000
    # The document keeps its own amounts.
    assert created.subtotal == 100000
    assert created.vat_total == 20000
    assert created.total == 120000

    preview = await InvoiceService.preview_invoice(world.db, created.id)
    legs = _leg_map(preview)
    assert legs["1100"] == (102000, 0)   # €1,200.00 × 0.85
    assert legs["4010"] == (0, 85000)
    assert legs["2210"] == (0, 17000)
    assert sum(d for d, _ in legs.values()) == sum(c for _, c in legs.values())


async def test_a_foreign_drafts_rate_can_be_corrected_but_not_cleared(world) -> None:
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            currency="EUR",
            exchange_rate="0.85",
            lines=[WEB_DEV],
        ),
    )
    updated = await InvoiceService.update_invoice(
        world.db, created.id, InvoiceUpdate(exchange_rate="0.9")
    )
    assert updated.exchange_rate_e8 == 90_000_000

    with pytest.raises(InvoiceServiceError) as cleared:
        await InvoiceService.update_invoice(
            world.db, created.id, InvoiceUpdate(exchange_rate=None)
        )
    assert cleared.value.error_type == "fx_rate_required"


async def test_a_same_currency_draft_refuses_a_rate_other_than_one(world) -> None:
    created = await _create(world)
    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.update_invoice(
            world.db, created.id, InvoiceUpdate(exchange_rate="0.85")
        )
    assert refused.value.error_type == "fx_rate_invalid"
