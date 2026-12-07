"""The posting gate above the auto-approval threshold (review finding 19).

The live defect this file now guards: the gate built its approval request by
hand, with no `approval_steps` rows, so no approver could ever decide it. The
first test therefore asserts the *steps*, not just that a request appeared.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.approval import ApprovalRequest, ApprovalSettings, ApprovalStep
from src.models.invoice import Invoice
from src.models.transaction import Transaction
from src.models.vat import VatReturn
from src.services.approval_service import (
    ApprovalAmountMismatchError,
    ApprovalPermissionError,
    ApprovalService,
    LinkedEntityNotFoundError,
)
from src.services.orchestrator import ApprovalRequiredError, _enforce_approval
from src.validators.approval import ApprovalCreate, ApprovalResponse

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _draft(total: int):
    return MagicMock(id=uuid.uuid4(), total_amount=total)


def _result(value):
    m = MagicMock()
    m.scalars.return_value.first.return_value = value
    return m


def _session(*, existing=None, approvers: int = 0, dual: bool = False):
    """A session that behaves enough like the real one for create_request."""
    db = AsyncMock()

    settings = ApprovalSettings(
        id=1,
        dual_approval_enabled=dual,
        dual_approval_threshold_pence=50000,
    )
    def _get(model, ident=None, *args, **kwargs):
        if getattr(model, "__name__", "") == "User":
            return MagicMock(id=ident, role="owner", is_active=True)
        return settings

    db.get = AsyncMock(side_effect=_get)
    db.scalar = AsyncMock(return_value=approvers)

    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)

    def _result_for(stmt=None, *args, **kwargs):
        """execute() answers with the request this run just created.

        ``auto_approve`` re-reads the request it is deciding, so a double that
        always returns the pre-existing row would hand it a Mock.
        """
        m = MagicMock()

        def _one_or_none():
            for obj in added:
                if isinstance(obj, ApprovalRequest):
                    # A loaded relationship, as the real selectinload gives.
                    obj.steps = [
                        st for st in added
                        if isinstance(st, ApprovalStep)
                        and st.approval_request_id == obj.id
                    ]
                    return obj
            return existing

        m.scalar_one_or_none = _one_or_none
        m.scalars.return_value.first.return_value = existing
        return m

    db.execute = AsyncMock(side_effect=_result_for)

    async def _flush() -> None:
        for obj in added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def _refresh(obj: object, **kwargs: object) -> None:
        if isinstance(obj, ApprovalRequest):
            obj.created_at = obj.created_at or NOW
            obj.updated_at = obj.updated_at or NOW
            steps = [
                s for s in added
                if isinstance(s, ApprovalStep) and s.approval_request_id == obj.id
            ]
            for step in steps:
                # In production the server default fills this at INSERT.
                if step.id is None:
                    step.id = uuid.uuid4()
            obj.steps = steps

    db.flush = AsyncMock(side_effect=_flush)
    db.refresh = _refresh
    db.added = added
    return db


@pytest.mark.asyncio
async def test_below_threshold_posts_without_an_approval() -> None:
    db = _session()
    await _enforce_approval(db, _draft(49_999), uuid.uuid4())
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_solo_account_records_its_own_decision_instead_of_blocking() -> None:
    """One user, one possible decision — so make it, and say what it was.

    The live defect this replaces: a solo account above £500 was handed a
    request nobody could ever approve (the only possible approver is the
    requester), so the entry could never post and the user was told a second
    approver was needed on a single-user book.
    """
    requester = uuid.uuid4()
    db = _session()
    await _enforce_approval(db, _draft(50_000), requester)

    requests = [o for o in db.added if isinstance(o, ApprovalRequest)]
    steps = [o for o in db.added if isinstance(o, ApprovalStep)]

    assert len(requests) == 1
    # The regression: a request with no steps cannot be approved by anyone.
    assert len(steps) == 1
    assert steps[0].level == 1
    assert steps[0].approval_request_id == requests[0].id
    assert requests[0].total_levels == 1
    assert requests[0].approval_mode == "single"
    # ... and it is decided, honestly.
    assert requests[0].solo_approver is True
    assert requests[0].status == "approved"
    assert steps[0].status == "approved"
    assert steps[0].approver_id == requester
    assert "Self-authorised" in (steps[0].comment or "")
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_dual_approval_and_three_users_require_two_levels() -> None:
    db = _session(approvers=2, dual=True)
    with pytest.raises(ApprovalRequiredError):
        await _enforce_approval(db, _draft(150_000), uuid.uuid4())

    requests = [o for o in db.added if isinstance(o, ApprovalRequest)]
    steps = [o for o in db.added if isinstance(o, ApprovalStep)]
    assert requests[0].total_levels == 2
    assert requests[0].solo_approver is False
    assert len(steps) == 2


@pytest.mark.asyncio
async def test_an_approved_request_lets_the_post_through() -> None:
    db = _session(existing=MagicMock(status="approved", threshold_amount=500_000))
    await _enforce_approval(db, _draft(500_000), uuid.uuid4())
    db.add.assert_not_called()


# ---------------------------------------------------------------------------
# SEC-F1 (2026-12-04) — the gate must check that the approval COVERS the
# amount being posted. Before this, any row with status="approved" released
# any amount, and the row's threshold_amount was whatever the caller sent.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_approval_for_a_smaller_amount_cannot_release_a_large_post() -> None:
    """A £500 approval must not release a £50,000 draft."""
    # A book with a second approver, so create_request cannot self-authorise.
    db = _session(
        existing=MagicMock(status="approved", threshold_amount=50_000),
        approvers=2,
        dual=True,
    )
    with pytest.raises(ApprovalRequiredError):
        await _enforce_approval(db, _draft(5_000_000), uuid.uuid4())


@pytest.mark.asyncio
async def test_an_approval_covering_the_amount_still_lets_the_post_through() -> None:
    """The coverage rule must not break the legitimate case."""
    db = _session(existing=MagicMock(status="approved", threshold_amount=500_000))
    await _enforce_approval(db, _draft(500_000), uuid.uuid4())
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_negative_draft_still_needs_approval() -> None:
    """A refund/reversal draft of -£50,000 is still a £50,000 movement."""
    db = _session(existing=None, approvers=2, dual=True)
    with pytest.raises(ApprovalRequiredError):
        await _enforce_approval(db, _draft(-5_000_000), uuid.uuid4())


# ---------------------------------------------------------------------------
# H4 / H11 (2026-12-06) — the amount on a request is the ROW's amount
#
# Before this, POST /approvals took threshold_amount straight from the body
# and anyone authenticated (a viewer included) could mint a request. The
# posting gate now refuses to release more than the stated amount, but the
# row could still describe a different payment than the one it points at.
# These tests pin the request-creation half: the row's magnitude wins, a
# misstatement is refused, and the caller must be able to write the module.
# ---------------------------------------------------------------------------


class _RowSession:
    """A session whose ``get`` returns a real ORM row for the linked entity."""

    def __init__(self, entity=None, *, dual: bool = False, approvers: int = 0):
        self.entity = entity
        self.settings = ApprovalSettings(
            id=1,
            dual_approval_enabled=dual,
            dual_approval_threshold_pence=50_000,
        )
        self.approvers = approvers
        self.added: list[object] = []
        self.commits = 0

    async def get(self, model, ident=None, *args, **kwargs):
        if model is ApprovalSettings:
            return self.settings
        if getattr(model, "__name__", "") == "User":
            return SimpleNamespace(id=ident, role="bookkeeper", is_active=True)
        return self.entity

    async def scalar(self, statement):
        return self.approvers

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj, attribute_names=None) -> None:
        if isinstance(obj, ApprovalRequest):
            obj.created_at = obj.created_at or NOW
            obj.updated_at = obj.updated_at or NOW
            steps = [
                step
                for step in self.added
                if isinstance(step, ApprovalStep)
                and step.approval_request_id == obj.id
            ]
            for step in steps:
                if step.id is None:
                    step.id = uuid.uuid4()
            obj.steps = steps


def _actor(role: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=role, is_active=True)


def test_a_request_may_not_name_two_entities() -> None:
    """One row supplies the amount; naming two would let them disagree."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ApprovalCreate(
            transaction_id=uuid.uuid4(),
            invoice_id=uuid.uuid4(),
            threshold_amount=100_000,
        )


@pytest.mark.asyncio
async def test_a_viewer_cannot_mint_an_approval_for_a_transaction() -> None:
    """A viewer may read a transaction; asking to release one is a write."""
    tx = Transaction(id=uuid.uuid4(), total_amount=5_000_000)
    db = _RowSession(tx, dual=True, approvers=3)
    viewer = _actor("viewer")

    with pytest.raises(ApprovalPermissionError):
        await ApprovalService.create_request(
            db,
            ApprovalCreate(transaction_id=tx.id, threshold_amount=5_000_000),
            viewer.id,
            actor=viewer,
        )

    assert [o for o in db.added if isinstance(o, ApprovalRequest)] == []


@pytest.mark.asyncio
async def test_a_bookkeeper_cannot_mint_a_transactions_approval() -> None:
    """Transactions write is accountant; bookkeeper is below it."""
    tx = Transaction(id=uuid.uuid4(), total_amount=5_000_000)
    db = _RowSession(tx, dual=True, approvers=3)
    bookkeeper = _actor("bookkeeper")

    with pytest.raises(ApprovalPermissionError):
        await ApprovalService.create_request(
            db,
            ApprovalCreate(transaction_id=tx.id, threshold_amount=5_000_000),
            bookkeeper.id,
            actor=bookkeeper,
        )


@pytest.mark.asyncio
async def test_an_accountant_mints_a_transaction_request_at_the_rows_amount() -> None:
    tx = Transaction(id=uuid.uuid4(), total_amount=150_000)
    db = _RowSession(tx, dual=True, approvers=2)
    accountant = _actor("accountant")

    result = await ApprovalService.create_request(
        db,
        ApprovalCreate(transaction_id=tx.id, threshold_amount=150_000),
        accountant.id,
        actor=accountant,
    )

    assert result.threshold_amount == 150_000
    assert result.total_levels == 2


@pytest.mark.asyncio
async def test_a_misstated_amount_is_refused() -> None:
    """The body must not describe a £1,000 payment against a £50,000 row."""
    tx = Transaction(id=uuid.uuid4(), total_amount=5_000_000)
    db = _RowSession(tx, dual=True, approvers=3)
    accountant = _actor("accountant")

    with pytest.raises(ApprovalAmountMismatchError) as exc_info:
        await ApprovalService.create_request(
            db,
            ApprovalCreate(transaction_id=tx.id, threshold_amount=100_000),
            accountant.id,
            actor=accountant,
        )

    assert exc_info.value.status_code == 422
    assert [o for o in db.added if isinstance(o, ApprovalRequest)] == []


@pytest.mark.asyncio
async def test_the_posting_gate_tier_comes_from_the_row_not_the_body() -> None:
    """The internal re-creation at posting passes a body that must not tier.

    No ``actor``: this is the orchestrator's own call. The stored amount and
    the level count follow the row, so a stale/tampered body cannot put the
    request in a lower tier than the post it describes.
    """
    tx = Transaction(id=uuid.uuid4(), total_amount=5_000_000)
    db = _RowSession(tx, dual=True, approvers=3)

    result = await ApprovalService.create_request(
        db,
        ApprovalCreate(transaction_id=tx.id, threshold_amount=150_000),
        uuid.uuid4(),
    )

    assert result.threshold_amount == 5_000_000
    assert result.total_levels == 3


@pytest.mark.asyncio
async def test_a_foreign_transaction_is_measured_in_base_currency() -> None:
    """The posting gate compares base units; the request must store them."""
    tx = Transaction(
        id=uuid.uuid4(),
        total_amount=100_000,
        exchange_rate_e8=85_000_000,  # €1.00 → £0.85
    )
    db = _RowSession(tx, dual=True, approvers=2)
    accountant = _actor("accountant")

    result = await ApprovalService.create_request(
        db,
        ApprovalCreate(transaction_id=tx.id, threshold_amount=85_000),
        accountant.id,
        actor=accountant,
    )

    assert result.threshold_amount == 85_000


@pytest.mark.asyncio
async def test_an_invoice_request_uses_the_invoice_total() -> None:
    invoice = Invoice(id=uuid.uuid4(), total=1_234_567)
    db = _RowSession(invoice, dual=True, approvers=2)
    bookkeeper = _actor("bookkeeper")

    result = await ApprovalService.create_request(
        db,
        ApprovalCreate(invoice_id=invoice.id, threshold_amount=1_234_567),
        bookkeeper.id,
        actor=bookkeeper,
    )

    assert result.threshold_amount == 1_234_567


@pytest.mark.asyncio
async def test_a_vat_return_request_uses_the_absolute_box5() -> None:
    """A repayment (negative Box 5) is as large a movement as a payment."""
    vat_return = VatReturn(id=uuid.uuid4(), box5=-123_456)
    db = _RowSession(vat_return, dual=True, approvers=2)
    accountant = _actor("accountant")

    result = await ApprovalService.create_request(
        db,
        ApprovalCreate(vat_return_id=vat_return.id, threshold_amount=123_456),
        accountant.id,
        actor=accountant,
    )

    assert result.threshold_amount == 123_456


@pytest.mark.asyncio
async def test_a_named_but_missing_row_is_refused() -> None:
    """A dangling FK must not fall back to the caller's number."""
    db = _RowSession(None)

    with pytest.raises(LinkedEntityNotFoundError):
        await ApprovalService.create_request(
            db,
            ApprovalCreate(transaction_id=uuid.uuid4(), threshold_amount=100_000),
            uuid.uuid4(),
            actor=_actor("accountant"),
        )


@pytest.mark.asyncio
async def test_a_direct_request_keeps_the_callers_amount() -> None:
    """No linked entity means no row to read; the exception is explicit."""
    db = _RowSession(None, dual=False, approvers=1)
    viewer = _actor("viewer")

    result = await ApprovalService.create_request(
        db,
        ApprovalCreate(threshold_amount=75_000, reason="Direct request"),
        viewer.id,
        actor=viewer,
    )

    assert result.threshold_amount == 75_000
    assert result.status == "pending"


def test_the_create_route_passes_the_authenticated_caller_as_actor() -> None:
    """The service check only exists if the HTTP door hands it the caller."""
    from fastapi.testclient import TestClient

    from src.index import app
    from src.middleware.auth import get_current_user
    from src.models.user import User

    viewer = User(
        id=uuid.uuid4(),
        email="viewer@example.com",
        hashed_password="hash",
        display_name="Viewer",
        role="viewer",
        is_active=True,
    )
    app.dependency_overrides[get_current_user] = lambda: viewer

    response = ApprovalResponse(
        id=uuid.uuid4(),
        status="pending",
        requested_by=viewer.id,
        current_level=1,
        total_levels=1,
        created_at=NOW,
        updated_at=NOW,
    )
    create = AsyncMock(return_value=response)

    try:
        with patch(
            "src.routes.approvals.ApprovalService.create_request", new=create
        ):
            resp = TestClient(app).post(
                "/api/v1/approvals/",
                json={
                    "transaction_id": str(uuid.uuid4()),
                    "threshold_amount": 1_000,
                },
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert resp.status_code == 201
    assert create.await_args.kwargs["actor"] is viewer
