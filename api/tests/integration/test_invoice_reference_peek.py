"""F59 — the number an invoice WILL be issued as, without taking it.

Numbering happens at approval (``_generate_inv_reference``: highest live
reference for the issue year + 1). A draft therefore has no number, and the
owner asked to see the one approval would take. ``peek_invoice_reference``
answers from the same MAX+1 query as a computed proposal: nothing is written
and no number is reserved, so two drafts can be shown the same one.

Runs against the real in-memory SQLite world the F55 tests use, through the
real invoice service, approval gate and posting builder.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy import select

from src.models.invoice import Invoice
from src.services.invoice_service import InvoiceService
from tests.integration.test_invoice_approval_flow import (
    _make_world,
    _pdf_for_html,
)


@pytest.fixture
async def world():
    w = await _make_world()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


async def _stored_reference(db, invoice_id) -> str | None:
    """The reference as the ROW has it, not as the session remembers it."""
    return (
        await db.execute(select(Invoice.reference).where(Invoice.id == invoice_id))
    ).scalar_one()


async def test_two_drafts_are_shown_the_same_number_and_neither_takes_it(
    world,
) -> None:
    """Both drafts peek the same INV-2026-0001; both rows stay unnumbered."""
    first = await InvoiceService.peek_invoice_reference(world.db, world.big.issue_date)
    second = await InvoiceService.peek_invoice_reference(world.db, world.small.issue_date)

    assert first == second == "INV-2026-0001"
    # A proposal persists nothing: looking at the number took neither draft's.
    for invoice in (world.big, world.small):
        assert await _stored_reference(world.db, invoice.id) is None


async def test_approving_one_draft_advances_the_other_drafts_peek(world) -> None:
    """The first approval takes 0001; the remaining draft is then 0002."""
    assert await InvoiceService.peek_invoice_reference(
        world.db, world.big.issue_date
    ) == "INV-2026-0001"

    approved = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )

    assert approved["reference"] == "INV-2026-0001"
    assert await _stored_reference(world.db, world.small.id) == "INV-2026-0001"
    # The other draft still has no reference, and its proposal moved on.
    assert await _stored_reference(world.db, world.big.id) is None
    assert await InvoiceService.peek_invoice_reference(
        world.db, world.big.issue_date
    ) == "INV-2026-0002"


async def test_preview_carries_the_proposed_reference_for_a_draft(world) -> None:
    """The preview payload names the number approval would take."""
    preview = await InvoiceService.preview_invoice(world.db, world.big.id)

    assert preview["reference"] is None
    assert preview["proposed_reference"] == "INV-2026-0001"
    # Showing it still did not consume it.
    assert await _stored_reference(world.db, world.big.id) is None


async def test_a_sent_invoice_previews_with_its_stored_reference(world) -> None:
    """Once issued, the real reference is shown and no proposal is made."""
    approved = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        await InvoiceService.send_invoice(world.db, world.small.id)
    await world.db.refresh(world.small)

    preview = await InvoiceService.preview_invoice(world.db, world.small.id)

    assert world.small.status == "sent"
    assert preview["reference"] == world.small.reference == approved["reference"]
    assert preview["proposed_reference"] is None
