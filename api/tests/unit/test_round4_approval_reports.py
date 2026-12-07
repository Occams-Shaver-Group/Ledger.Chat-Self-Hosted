"""Round-4 security regressions for the approval / reports stream.

Finding map (Kolega round-4 scan):

* 13 — ``ApprovalService.auto_approve`` must lock the request and refuse a
  request that is no longer ``pending`` (a rejection must not be undone).
* 14 — ``ApprovalService.linked_amount`` / ``create_request`` must resolve the
  referenced row in the caller's book; ``None`` is the legacy NULL book, not
  "every company", and a foreign row answers 404.
* 19 — period-end FX revaluation must pass the posting approval gate instead
  of promoting its own journal draft with a bare ``post_transaction``.
* 20 — the instrumentation log allow-lists snapshot keys and never persists
  names/free prose.
* 25 — a stated ``system_reason`` must not skip the content gates
  (counterparty / duplicate bill). The threshold bypass for the legacy
  internal callers remains a documented residual.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.approval import ApprovalRequest, ApprovalStep
from src.models.invoice import Invoice
from src.models.transaction import Posting, Transaction
from src.models.vat import VatReturn
from src.services.approval_service import (
    ApprovalService,
    LinkedEntityNotFoundError,
    RequestNotPendingError,
)
from src.services.fx_revaluation import FxRevaluationError, FxRevaluationService
from src.services.instrument import InstrumentLog
from src.services.orchestrator import (
    ApprovalRequiredError,
    CounterpartyRequiredError,
    DuplicateDocumentError,
    _enforce_approval,
    approve_entry,
)
from src.services.transaction_service import TransactionService
from src.routes._entity_scope import entity_scope
from src.validators.approval import ApprovalCreate, ApprovalResponse

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()


# ---------------------------------------------------------------------------
# Small doubles (no mock hides the behaviour under test: these only answer the
# session protocol; the assertions are on the service's decisions).
# ---------------------------------------------------------------------------


class _Result:
    """The minimal AsyncResult surface the services read."""

    def __init__(self, *, one=None, first=None, rows=None) -> None:
        self._one = one
        self._first = first
        self._rows = [] if rows is None else rows

    def scalar_one_or_none(self):
        return self._one

    def scalars(self):
        return self

    def first(self):
        return self._first

    def all(self):
        return self._rows


class _QuestionedDb:
    """A session double that records every statement it is asked to run."""

    def __init__(self, *results) -> None:
        self._results = list(results)
        self.statements: list[object] = []
        self.commits = 0
        self.refreshed: list[object] = []

    async def execute(self, stmt, *args, **kwargs):
        self.statements.append(stmt)
        if not self._results:
            raise AssertionError("unexpected database query")
        return self._results.pop(0)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj, **kwargs) -> None:
        self.refreshed.append(obj)


def _request(
    *,
    status: str = "pending",
    approval_id: uuid.UUID | None = None,
) -> ApprovalRequest:
    req_id = approval_id or uuid.uuid4()
    req = ApprovalRequest(
        id=req_id,
        transaction_id=uuid.uuid4(),
        status=status,
        current_level=1,
        total_levels=1,
        requested_by=uuid.uuid4(),
        threshold_amount=100_000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(),
            approval_request_id=req_id,
            level=1,
            status="pending" if status == "pending" else "cancelled",
        )
    ]
    return req


def _transaction(
    *,
    entity_id: uuid.UUID | None = None,
    total: int = 100_000,
    status: str = "draft",
    contact_id: uuid.UUID | None = None,
    document_reference: str | None = None,
    counterparty_required: bool = False,
) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        entity_id=entity_id,
        reference=None,
        description="Test entry",
        currency="GBP",
        status=status,
        total_amount=total,
        effective_date=date(2026, 12, 1),
        contact_id=contact_id,
        document_reference=document_reference,
        counterparty_required=counterparty_required,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# Finding 13 — auto_approve lock + pending guard
# ---------------------------------------------------------------------------


async def test_auto_approve_refuses_a_rejected_request_and_keeps_it_rejected() -> None:
    req = _request(status="rejected")
    step = req.steps[0]
    db = _QuestionedDb(_Result(one=req))

    with pytest.raises(RequestNotPendingError) as refused:
        await ApprovalService.auto_approve(db, req.id)

    assert refused.value.status_code == 422
    assert req.status == "rejected"
    assert step.status == "cancelled"
    assert db.commits == 0


async def test_auto_approve_refuses_a_cancelled_request() -> None:
    req = _request(status="cancelled")
    db = _QuestionedDb(_Result(one=req))

    with pytest.raises(RequestNotPendingError):
        await ApprovalService.auto_approve(db, req.id)

    assert req.status == "cancelled"


async def test_auto_approve_locks_the_request_row() -> None:
    req = _request(status="pending")
    db = _QuestionedDb(_Result(one=req))

    await ApprovalService.auto_approve(db, req.id)

    # The pending guard is only race-free if the read itself locks the row,
    # the same ordering approve_step/reject_step use.
    assert "FOR UPDATE" in str(db.statements[0])
    assert req.status == "approved"
    assert req.steps[0].status == "approved"
    assert db.commits == 1


# ---------------------------------------------------------------------------
# Finding 14 — linked lookup is scoped to the caller's book
# ---------------------------------------------------------------------------


async def test_linked_amount_accepts_a_row_in_the_callers_book() -> None:
    tx = _transaction(entity_id=ENTITY_A, total=123_456)
    db = AsyncMock()
    db.get = AsyncMock(return_value=tx)

    linked = await ApprovalService.linked_amount(
        db,
        ApprovalCreate(transaction_id=tx.id, threshold_amount=123_456),
        entity_id=ENTITY_A,
    )

    assert linked is not None
    assert linked.module == "transactions"
    assert linked.amount_pence == 123_456


@pytest.mark.parametrize(
    "row,data_factory,needed",
    [
        (
            _transaction(entity_id=ENTITY_A),
            lambda row: ApprovalCreate(
                transaction_id=row.id, threshold_amount=100_000
            ),
            "transaction",
        ),
        (
            Invoice(id=uuid.uuid4(), entity_id=ENTITY_A, total=100_000),
            lambda row: ApprovalCreate(
                invoice_id=row.id, threshold_amount=100_000
            ),
            "invoice",
        ),
        (
            VatReturn(id=uuid.uuid4(), entity_id=ENTITY_A, box5=100_000),
            lambda row: ApprovalCreate(
                vat_return_id=row.id, threshold_amount=100_000
            ),
            "VAT return",
        ),
    ],
)
async def test_linked_amount_hides_a_row_from_another_book(row, data_factory, needed) -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=row)

    with pytest.raises(LinkedEntityNotFoundError) as refused:
        await ApprovalService.linked_amount(
            db, data_factory(row), entity_id=ENTITY_B
        )

    # The same 404 as a missing row: the error must not reveal the row exists.
    assert refused.value.status_code == 404


async def test_a_null_scope_matches_only_legacy_null_rows() -> None:
    """``None`` is the legacy book, never "any company"."""
    modern = _transaction(entity_id=ENTITY_A)
    legacy = _transaction(entity_id=None)

    scoped_db = AsyncMock()
    scoped_db.get = AsyncMock(return_value=modern)
    with pytest.raises(LinkedEntityNotFoundError):
        await ApprovalService.linked_amount(
            scoped_db,
            ApprovalCreate(transaction_id=modern.id, threshold_amount=100_000),
            entity_id=None,
        )

    legacy_db = AsyncMock()
    legacy_db.get = AsyncMock(return_value=legacy)
    linked = await ApprovalService.linked_amount(
        legacy_db,
        ApprovalCreate(transaction_id=legacy.id, threshold_amount=100_000),
        entity_id=None,
    )
    assert linked is not None and linked.module == "transactions"


async def test_create_request_refuses_a_foreign_row_before_minting() -> None:
    tx = _transaction(entity_id=ENTITY_A, total=500_000)
    db = AsyncMock()
    db.get = AsyncMock(return_value=tx)
    db.add = MagicMock()

    with pytest.raises(LinkedEntityNotFoundError):
        await ApprovalService.create_request(
            db,
            ApprovalCreate(transaction_id=tx.id, threshold_amount=500_000),
            uuid.uuid4(),
            entity_id=ENTITY_B,
        )

    db.add.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 19 — revaluation journals go through the approval gate
# ---------------------------------------------------------------------------


def _approval(status: str, amount: int) -> ApprovalRequest:
    req = _request(status=status)
    req.threshold_amount = amount
    return req


async def test_revaluation_below_threshold_needs_no_approval_query() -> None:
    db = _QuestionedDb()  # any query is a failure

    await FxRevaluationService._require_posting_approval(
        db,
        transaction_id=uuid.uuid4(),
        magnitude=49_999,
        user_id=None,
    )

    assert db.statements == []


async def test_revaluation_above_threshold_without_an_approved_request_is_refused() -> None:
    db = _QuestionedDb(_Result(first=None))

    with pytest.raises(FxRevaluationError) as refused:
        await FxRevaluationService._require_posting_approval(
            db,
            transaction_id=uuid.uuid4(),
            magnitude=50_000,
            user_id=None,
        )

    assert refused.value.error_type == "fx_revaluation_approval_required"
    assert refused.value.status_code == 409


async def test_revaluation_posts_when_an_approved_request_covers_it() -> None:
    db = _QuestionedDb(_Result(first=_approval("approved", 50_000)))

    await FxRevaluationService._require_posting_approval(
        db,
        transaction_id=uuid.uuid4(),
        magnitude=50_000,
        user_id=None,
    )


async def test_revaluation_refuses_a_pending_or_smaller_approval() -> None:
    for request in (_approval("pending", 50_000), _approval("approved", 49_999)):
        db = _QuestionedDb(_Result(first=request))
        with pytest.raises(FxRevaluationError):
            await FxRevaluationService._require_posting_approval(
                db,
                transaction_id=uuid.uuid4(),
                magnitude=50_000,
                user_id=None,
            )


async def test_revaluation_with_an_actor_uses_the_shared_gate(monkeypatch) -> None:
    approval_id = uuid.uuid4()

    async def _refuse(db, transaction_id, user_id):
        raise ApprovalRequiredError(approval_id)

    monkeypatch.setattr(
        "src.services.orchestrator.ensure_approved", _refuse
    )

    with pytest.raises(FxRevaluationError) as refused:
        await FxRevaluationService._require_posting_approval(
            _QuestionedDb(),
            transaction_id=uuid.uuid4(),
            magnitude=60_000,
            user_id=uuid.uuid4(),
        )

    assert refused.value.error_type == "fx_revaluation_approval_required"
    assert str(approval_id) in refused.value.message


def _journal_with_legs(total: int) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=ENTITY_A,
        reference=None,
        description="Revaluation",
        currency="GBP",
        status="draft",
        effective_date=date(2026, 12, 31),
        total_amount=total,
        created_at=NOW,
        updated_at=NOW,
    )
    account = uuid.uuid4()
    other = uuid.uuid4()
    tx.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx.id,
            account_id=account,
            debit_amount=total,
            credit_amount=0,
            created_at=NOW,
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx.id,
            account_id=other,
            debit_amount=0,
            credit_amount=total,
            created_at=NOW,
        ),
    ]
    return tx


async def test_ensure_journal_refuses_to_post_without_approval() -> None:
    """The call site, not just the helper: no post when the gate refuses."""
    total = 50_000
    journal = _journal_with_legs(total)
    postings = [
        SimpleNamespace(
            account_id=p.account_id,
            debit_amount=p.debit_amount,
            credit_amount=p.credit_amount,
        )
        for p in journal.postings
    ]
    db = _QuestionedDb(
        _Result(one=journal),  # idempotency-key lookup
        _Result(first=None),  # no approved request
    )

    with patch.object(
        TransactionService, "post_transaction", new_callable=AsyncMock
    ) as posting:
        with pytest.raises(FxRevaluationError) as refused:
            await FxRevaluationService._ensure_journal(
                db,
                invoice=SimpleNamespace(id=uuid.uuid4(), contact_id=None),
                description="Revaluation",
                effective_date=date(2026, 12, 31),
                postings=postings,
                currency="GBP",
                entity_id=ENTITY_A,
                key=uuid.uuid4(),
                expected_total=total,
            )

    assert refused.value.error_type == "fx_revaluation_approval_required"
    posting.assert_not_awaited()


# ---------------------------------------------------------------------------
# Finding 20 — instrumentation allow-list
# ---------------------------------------------------------------------------


def _instrument_entry(caplog, **kwargs) -> dict:
    log = InstrumentLog()
    with caplog.at_level(
        logging.WARNING, logger="accounting-api.instrument"
    ):
        log.event(module="contacts", function="merge", event="contact_merged", **kwargs)
    record = [r for r in caplog.records if r.name == "accounting-api.instrument"][-1]
    return json.loads(record.getMessage().split("INSTRUMENT ", 1)[1])


def test_instrumentation_drops_names_and_keeps_identifiers(caplog) -> None:
    target_id = str(uuid.uuid4())
    entry = _instrument_entry(
        caplog,
        state_snapshot={
            "target_id": target_id,
            "target_name": "Jane Doe Consulting Ltd",
            "source_id": str(uuid.uuid4()),
            "source_name": "Acme Trading",
            "moved": {"transactions": 2},
            "carried": ["email"],
            "by": str(uuid.uuid4()),
        },
    )

    snapshot = entry["state_snapshot"]
    assert snapshot["target_id"] == target_id
    assert snapshot["moved"] == {"transactions": 2}
    assert snapshot["carried"] == ["email"]
    # Human-readable counterparty names never reach the sink.
    assert "target_name" not in snapshot
    assert "source_name" not in snapshot
    assert "Jane Doe" not in json.dumps(entry)


def test_instrumentation_redacts_free_prose_errors(caplog) -> None:
    entry = _instrument_entry(
        caplog, error="duplicate key for customer Jane Doe (email jane@example.com)"
    )
    assert entry["error"] == "<redacted>"


def test_instrumentation_keeps_a_machine_error_code(caplog) -> None:
    entry = _instrument_entry(caplog, error="contact_merge.conflict")
    assert entry["error"] == "contact_merge.conflict"


def test_instrumentation_drops_nested_payloads(caplog) -> None:
    entry = _instrument_entry(
        caplog,
        state_snapshot={"transaction_id": "t-1", "moved": {"who": "Jane Doe"}},
    )
    # A nested/opaque value is not a flat counter: it is dropped, not logged.
    assert "moved" not in entry["state_snapshot"]
    assert entry["state_snapshot"]["transaction_id"] == "t-1"


# ---------------------------------------------------------------------------
# Finding 25 — a system_reason cannot skip the content or threshold gates
# ---------------------------------------------------------------------------


async def test_the_public_door_runs_content_gates_for_a_system_attributed_post() -> None:
    """A system reason no longer buys a skip of the duplicate-bill gate."""
    tx = _transaction(
        total=100,
        contact_id=uuid.uuid4(),
        document_reference="SUP-INV-1",
    )
    db = _QuestionedDb()
    db.get = AsyncMock(return_value=tx)

    with patch(
        "src.services.orchestrator._find_duplicate_document",
        new=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    ), patch.object(
        TransactionService, "post_transaction", new_callable=AsyncMock
    ) as posting:
        with pytest.raises(DuplicateDocumentError):
            await approve_entry(db, tx.id, system_reason="scheduled batch")

    posting.assert_not_awaited()


async def test_content_gates_run_even_for_a_system_attributed_post() -> None:
    """The legacy internal path keeps its threshold bypass, not the content gates."""
    tx = _transaction(
        total=100,
        contact_id=uuid.uuid4(),
        document_reference="SUP-INV-1",
    )
    existing = SimpleNamespace(id=uuid.uuid4())

    with patch(
        "src.services.orchestrator._find_duplicate_document",
        new=AsyncMock(return_value=existing),
    ):
        with pytest.raises(DuplicateDocumentError):
            await _enforce_approval(
                _QuestionedDb(),
                tx,
                None,
                system_reason="internal replay",
                require_actor=False,
            )


async def test_counterparty_gate_runs_for_a_system_attributed_post() -> None:
    tx = _transaction(total=100, counterparty_required=True, contact_id=None)

    with (
        patch(
            "src.services.orchestrator._posting_account_ids",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "src.services.orchestrator._suggest_counterparty",
            new=AsyncMock(return_value=None),
        ),
    ):
        with pytest.raises(CounterpartyRequiredError):
            await _enforce_approval(
                _QuestionedDb(),
                tx,
                None,
                system_reason="internal replay",
                require_actor=False,
            )


async def test_a_system_post_below_the_threshold_still_posts() -> None:
    """The legacy internal callers keep working for ordinary amounts."""
    tx = _transaction(total=49_999)

    await _enforce_approval(
        _QuestionedDb(), tx, None, system_reason="internal replay"
    )


# ---------------------------------------------------------------------------
# Finding 14 — the route hands the resolved book to create_request
# ---------------------------------------------------------------------------


def test_create_approval_route_passes_the_resolved_entity_scope() -> None:
    """A request minted over HTTP carries the company the route resolved.

    Without this wiring the service's scope check exists but is inert: the
    route called ``create_request`` without ``entity_id``, so the legacy
    unscoped path won and a foreign row could still be linked.
    """
    user = SimpleNamespace(id=uuid.uuid4(), role="owner", is_active=True)
    created = ApprovalResponse(
        id=uuid.uuid4(),
        status="pending",
        requested_by=user.id,
        current_level=1,
        total_levels=1,
        threshold_amount=1_000,
        created_at=NOW,
        updated_at=NOW,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[entity_scope] = lambda: ENTITY_A
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    try:
        with patch(
            "src.routes.approvals.ApprovalService.create_request",
            new_callable=AsyncMock,
            return_value=created,
        ) as creating:
            response = TestClient(app).post(
                "/api/v1/approvals/", json={"threshold_amount": 1_000}
            )
    finally:
        for dependency in (get_current_user, entity_scope, get_db):
            app.dependency_overrides.pop(dependency, None)

    assert response.status_code == 201, response.text
    assert creating.await_args.kwargs["entity_id"] == ENTITY_A
