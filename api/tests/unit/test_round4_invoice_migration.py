"""Round-4 regressions — invoice credit race, tenant scopes and approval binding.

The findings these cover (KolegaDevSec round 4):

- ``create_credit_note`` read the invoice without a row lock, so two callers
  could credit the same invoice twice and post two reversal journals.
- ``MigrationBatchService`` loaded batches by UUID with no entity scope and
  accepted any 64-hex string as the cutover's four-eyes approval.
- ``EInvoiceService.load`` loaded any invoice by UUID, deriving the seller
  from the invoice instead of comparing it with the caller's company.
- ``InvoiceService.create_invoice`` took its book scope from the request body.

The fakes below are small sessions, not mocks of the service under test: the
scope comparisons, the locking SELECT and the approval digest all run.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.models.invoice import Invoice
from src.models.migration import MigrationBatch
from src.services.e_invoice import EInvoiceNotFoundError, EInvoiceService
from src.services.invoice_service import (
    InvoiceLifecycleError,
    InvoiceService,
    InvoiceServiceError,
    _credit_note_transaction_key,
)
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
    _validate_approval,
)
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate
from src.validators.migration import (
    ApprovalInput,
    CutoverPostingInput,
    MigrationCommitRequest,
    MigrationRollbackRequest,
    OpeningTBInput,
)

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 7)
CUTOVER = date(2026, 6, 30)
FREEZE_HASH = "b" * 64
FIXED_HASH = "0" * 64


# ---------------------------------------------------------------------------
# Finding 6 — a credit note locks the invoice before the lifecycle guard
# ---------------------------------------------------------------------------


def _invoice(
    *,
    entity_id: uuid.UUID | None = ENTITY_A,
    status: str = "sent",
    total: int = 10_000,
) -> Invoice:
    return Invoice(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        contact_id=uuid.uuid4(),
        entity_id=entity_id,
        status=status,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31),
        subtotal=total,
        vat_total=0,
        total=total,
        currency="GBP",
        exchange_rate_e8=None,
        created_at=NOW,
        updated_at=NOW,
        lines=[],
    )


@pytest.mark.asyncio
async def test_credit_note_takes_the_invoice_row_lock_before_the_guard() -> None:
    """The read that decides "can this invoice be credited" holds FOR UPDATE."""
    invoice = _invoice(status="cancelled")
    db = AsyncMock()
    db.get = AsyncMock(return_value=invoice)

    with pytest.raises(InvoiceLifecycleError):
        await InvoiceService.create_credit_note(db, invoice.id)

    assert db.get.await_args.kwargs["with_for_update"] is True
    # An identity-map hit must not skip the locking SELECT.
    assert db.get.await_args.kwargs["populate_existing"] is True


def test_credit_note_journal_key_is_deterministic_per_invoice() -> None:
    """The reversal key is derived from the invoice, never random."""
    invoice_id = uuid.uuid4()

    expected = uuid.uuid5(uuid.NAMESPACE_URL, f"invoice-credit:{invoice_id}")
    assert _credit_note_transaction_key(invoice_id) == expected
    assert _credit_note_transaction_key(invoice_id) == expected
    assert _credit_note_transaction_key(uuid.uuid4()) != expected


@pytest.mark.asyncio
async def test_credit_note_reversal_posts_with_the_deterministic_key(
    monkeypatch,
) -> None:
    """A retry cannot mint a second reversal: the journal key is the invoice's."""
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate

    invoice = _invoice(total=10_000)
    db = AsyncMock()
    monkeypatch.setattr(
        InvoiceService,
        "_invoice_entity_scope",
        AsyncMock(return_value=ENTITY_A),
    )
    monkeypatch.setattr(
        InvoiceService,
        "build_invoice_postings",
        AsyncMock(
            return_value=[
                PostingCreate(
                    account_id=uuid.uuid4(),
                    debit_amount=10_000,
                    credit_amount=0,
                    description="Trade debtors",
                ),
                PostingCreate(
                    account_id=uuid.uuid4(),
                    debit_amount=0,
                    credit_amount=10_000,
                    description="Sales",
                ),
            ]
        ),
    )
    create = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    post = AsyncMock()
    monkeypatch.setattr(TransactionService, "create_transaction", create)
    monkeypatch.setattr(TransactionService, "post_transaction", post)

    await InvoiceService._post_credit_note_to_gl(db, invoice, -10_000)

    tx = create.await_args.args[1]
    assert tx.idempotency_key == _credit_note_transaction_key(invoice.id)
    post.assert_awaited_once()


@pytest.mark.asyncio
async def test_credit_note_re_reads_the_row_and_refuses_a_stale_copy() -> None:
    """An identity-map hit must be refreshed under the lock, not trusted.

    Reproduces the route's sequence: the invoice is already in the session
    (the scoped read), then is cancelled underneath it. A plain ``db.get``
    returns the stale ``sent`` copy and credits an already-cancelled invoice.
    """
    from sqlalchemy import text

    from tests.integration.test_f57_chat_sale_invoice import _make_world

    world = await _make_world()
    try:
        db = world.db
        invoice = Invoice(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            status="sent",
            issue_date=date(2026, 1, 1),
            due_date=date(2026, 1, 31),
            subtotal=1000,
            vat_total=0,
            total=1000,
            currency="GBP",
            reference="INV-RACE-0001",
            created_at=NOW,
            updated_at=NOW,
            lines=[],
        )
        db.add(invoice)
        await db.commit()

        cached = await db.get(Invoice, invoice.id)
        assert cached.status == "sent"

        await db.execute(
            text("UPDATE invoices SET status='cancelled' WHERE id=:id"),
            {"id": invoice.id.hex},
        )
        await db.commit()
        assert cached.status == "sent"  # the stale identity-map copy

        with pytest.raises(InvoiceLifecycleError):
            await InvoiceService.create_credit_note(db, invoice.id)
    finally:
        await world.db.close()
        await world.engine.dispose()


# ---------------------------------------------------------------------------
# Finding 21 — the resolved company, not the body, decides the invoice's book
# ---------------------------------------------------------------------------


def _invoice_create(entity_id: uuid.UUID | None) -> InvoiceCreate:
    return InvoiceCreate(
        contact_id=uuid.uuid4(),
        entity_id=entity_id,
        issue_date=TODAY,
        due_date=TODAY,
        lines=[
            InvoiceLineCreate(
                description="Consulting",
                quantity=1,
                unit_price=10_000,
                vat_rate="20%",
            )
        ],
    )


class _BalanceResult:
    """The empty AR-balance read a create performs after the insert."""

    def scalars(self):
        return self

    def all(self):
        return []

    def scalar_one(self):
        return 0


class _CreateInvoiceSession:
    def __init__(self, contact, entity) -> None:
        self.contact = contact
        self.entity = entity
        self.added: list[object] = []
        self.commits = 0

    async def get(self, model, pk, **kwargs):
        name = getattr(model, "__name__", "")
        if name == "Contact":
            return self.contact
        if name == "Entity":
            return self.entity
        return None

    async def execute(self, statement):
        return _BalanceResult()

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        return None


@pytest.mark.asyncio
async def test_create_invoice_refuses_a_body_entity_that_differs_from_scope() -> None:
    """A body cannot name a different company from the request's resolved one."""
    db = AsyncMock()
    data = _invoice_create(ENTITY_B)

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.create_invoice(db, data, entity_id=ENTITY_A)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invoice_entity_mismatch"
    db.get.assert_not_awaited()
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_invoice_stamps_the_resolved_scope_when_body_omits_it() -> None:
    """The server-selected company wins and the row carries it."""
    contact = SimpleNamespace(id=uuid.uuid4(), entity_id=None, name="Acme")
    entity = SimpleNamespace(
        id=ENTITY_A, name="A Ltd", currency="GBP", tax_system="vat"
    )
    db = _CreateInvoiceSession(contact, entity)
    data = _invoice_create(None)

    with (
        patch.object(
            InvoiceService, "_update_contact_balance", AsyncMock()
        ),
        patch(
            "src.services.invoice_service._invoice_to_response",
            return_value="created",
        ),
    ):
        assert (
            await InvoiceService.create_invoice(db, data, entity_id=ENTITY_A)
            == "created"
        )

    assert len(db.added) == 1
    assert db.added[0].entity_id == ENTITY_A


# ---------------------------------------------------------------------------
# Finding 17 — the e-invoice builder scopes the invoice it loads
# ---------------------------------------------------------------------------


class _Scalars:
    def __init__(self, value) -> None:
        self.value = value

    def first(self):
        return self.value


class _ExecuteResult:
    def __init__(self, value) -> None:
        self.value = value

    def scalars(self) -> _Scalars:
        return _Scalars(self.value)


class _EInvoiceSession:
    """Answers the invoice SELECT and the seller's entity load."""

    def __init__(self, invoice, entity=None) -> None:
        self.invoice = invoice
        self.entity = entity
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _ExecuteResult(self.invoice)

    async def get(self, model, pk, **kwargs):
        return self.entity


def _einvoice_invoice(entity_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        entity_id=entity_id,
        status="sent",
        reference="INV-2026-0001",
        issue_date=date(2026, 1, 10),
        due_date=date(2026, 2, 9),
        currency="GBP",
        buyer_reference="PO-1",
        payment_means_code="30",
        notes=None,
        vat_exemption_reason=None,
        contact=SimpleNamespace(
            name="Northwind Traders",
            address_line1="2 Market Street",
            city="Leeds",
            postcode="LS1 2AB",
            country="GB",
            vat_number="GB987654321",
            payment_terms=None,
        ),
        lines=[
            SimpleNamespace(
                description="Consulting",
                quantity=1,
                unit_price=100_000,
                vat_rate="20%",
                vat_rate_bp=2000,
                vat_amount=20_000,
                reverse_charge=False,
                tax_jurisdiction_id=None,
            )
        ],
        subtotal=100_000,
        vat_total=20_000,
        total=120_000,
    )


def _einvoice_entity() -> SimpleNamespace:
    return SimpleNamespace(
        name="Blue Harbour Ltd",
        address_line1="1 Harbour Road",
        city="Bristol",
        postcode="BS1 4AA",
        country="GB",
        company_number="01234567",
        vat_number="GB123456789",
        vat_registered=True,
    )


@pytest.mark.asyncio
async def test_e_invoice_load_hides_another_entitys_invoice() -> None:
    invoice = SimpleNamespace(id=uuid.uuid4(), entity_id=ENTITY_B)
    db = _EInvoiceSession(invoice)

    with pytest.raises(EInvoiceNotFoundError):
        await EInvoiceService.load(db, invoice.id, entity_id=ENTITY_A)

    # The ownership predicate is in the SELECT, not only in a later compare.
    assert "invoices.entity_id = :entity_id_1" in str(db.statements[0])


@pytest.mark.asyncio
async def test_e_invoice_assemble_checks_the_scope_before_mapping() -> None:
    invoice = _einvoice_invoice(ENTITY_B)
    db = _EInvoiceSession(invoice, _einvoice_entity())

    with pytest.raises(EInvoiceNotFoundError):
        await EInvoiceService.assemble(db, invoice.id, entity_id=ENTITY_A)

    assert "invoices.entity_id = :entity_id_1" in str(db.statements[0])


@pytest.mark.asyncio
async def test_e_invoice_build_still_maps_the_matching_entitys_invoice(
    monkeypatch,
) -> None:
    invoice = _einvoice_invoice(ENTITY_A)
    db = _EInvoiceSession(invoice, _einvoice_entity())
    monkeypatch.setattr(
        "src.services.invoice_service.InvoiceService._invoice_entity_scope",
        AsyncMock(return_value=ENTITY_A),
    )

    document = await EInvoiceService.build(
        db, invoice.id, profile="en16931", entity_id=ENTITY_A
    )

    assert document.number == "INV-2026-0001"
    assert document.seller.name == "Blue Harbour Ltd"


@pytest.mark.asyncio
async def test_e_invoice_load_without_a_scope_keeps_the_historic_read() -> None:
    """The routes already pre-scope; omitting the argument stays compatible."""
    invoice = SimpleNamespace(id=uuid.uuid4(), entity_id=ENTITY_B)
    db = _EInvoiceSession(invoice)

    assert await EInvoiceService.load(db, invoice.id) is invoice
    assert "entity_id_1" not in str(db.statements[0])


# ---------------------------------------------------------------------------
# Finding 7 — migration batches are scoped to the caller's company
# ---------------------------------------------------------------------------


def _batch(
    *,
    entity_id: uuid.UUID = ENTITY_A,
    status: str = "staged",
    freeze_proof_hash: str | None = FREEZE_HASH,
) -> MigrationBatch:
    return MigrationBatch(
        id=uuid.uuid4(),
        entity_id=entity_id,
        status=status,
        cutover_date=CUTOVER,
        currency="GBP",
        freeze_proof_hash=freeze_proof_hash,
        clearing_account_id=uuid.uuid4(),
    )


def _commit_request(
    batch: MigrationBatch,
    *,
    approval_hash: str = FIXED_HASH,
    debit_amount: int = 1000,
    freeze_proof_hash: str = FREEZE_HASH,
) -> MigrationCommitRequest:
    return MigrationCommitRequest(
        opening_tb=OpeningTBInput(
            description="MIG-TB-001",
            effective_date=batch.cutover_date,
            postings=[
                CutoverPostingInput(
                    account_code="1200", debit_amount=debit_amount
                ),
                CutoverPostingInput(
                    account_code="3000", credit_amount=debit_amount
                ),
            ],
        ),
        opening_items=[],
        schedules=[],
        approval=ApprovalInput(
            name="A. Accountant",
            at=datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc),
            scope="entity + batch hash",
            hash=approval_hash,
        ),
        freeze_proof_hash=freeze_proof_hash,
    )


def _with_approval_hash(
    batch: MigrationBatch, data: MigrationCommitRequest
) -> MigrationCommitRequest:
    digest = MigrationBatchService.approval_digest(batch, data)
    batch.approval_payload_hash = MigrationBatchService.payload_digest(
        batch, data
    )
    return data.model_copy(
        update={
            "approval": data.approval.model_copy(update={"hash": digest})
        }
    )


class _BatchResult:
    def __init__(self, value) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _BatchSession:
    """Answers the locking SELECT and records every other load/commit."""

    def __init__(self, batch) -> None:
        self.batch = batch
        self.statements = []
        self.gets = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, statement):
        self.statements.append(statement)
        return _BatchResult(self.batch)

    async def scalar(self, statement):
        # The target-empty precondition: unit fixtures model an empty book.
        return 0

    async def flush(self) -> None:
        return None

    async def get(self, model, pk, **kwargs):
        self.gets.append((model, pk))

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    def add(self, obj) -> None:
        return None


@pytest.mark.asyncio
async def test_get_batch_answers_404_for_another_entitys_batch() -> None:
    batch = _batch(entity_id=ENTITY_B)
    db = AsyncMock()
    db.get = AsyncMock(return_value=batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.get_batch(
            db, batch.id, entity_id=ENTITY_A
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.error_type == "not_found"


@pytest.mark.asyncio
async def test_commit_refuses_another_entitys_batch_before_reading_it() -> None:
    batch = _batch(entity_id=ENTITY_B)
    db = _BatchSession(batch)
    data = _commit_request(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, data, user_id=uuid.uuid4(), entity_id=ENTITY_A
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.error_type == "not_found"
    # Nothing was posted, loaded or approved.
    assert db.gets == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_rollback_refuses_another_entitys_batch_before_reading_it() -> None:
    batch = _batch(entity_id=ENTITY_B, status="posted")
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.rollback_batch(
            db,
            batch.id,
            MigrationRollbackRequest(reason="wrong book"),
            user_id=uuid.uuid4(),
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.error_type == "not_found"
    assert db.commits == 0


@pytest.mark.asyncio
async def test_a_matching_scope_reaches_the_batch_state_check() -> None:
    """The positive control: a matching company is not a 404."""
    batch = _batch(entity_id=ENTITY_A, status="staged")
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.rollback_batch(
            db,
            batch.id,
            MigrationRollbackRequest(reason="not posted"),
            entity_id=ENTITY_A,
        )

    assert exc_info.value.error_type == "invalid_state"
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_the_locking_select_carries_the_entity_predicate() -> None:
    batch = _batch(entity_id=ENTITY_A)
    db = _BatchSession(batch)

    loaded = await MigrationBatchService._load_for_update(
        db, batch.id, entity_id=ENTITY_A
    )

    assert loaded is batch
    sql = str(db.statements[0])
    assert "migration_batches.entity_id = :entity_id_1" in sql
    assert "FOR UPDATE" in sql


@pytest.mark.asyncio
async def test_an_unscoped_locking_select_keeps_the_legacy_read() -> None:
    batch = _batch(entity_id=ENTITY_A)
    db = _BatchSession(batch)

    assert (
        await MigrationBatchService._load_for_update(db, batch.id) is batch
    )
    assert "entity_id_1" not in str(db.statements[0])


# ---------------------------------------------------------------------------
# Finding 23 — the approval hash is bound to the cutover payload
# ---------------------------------------------------------------------------


def test_the_approval_digest_matches_the_documented_canonical_payload() -> None:
    """Expected value is built here, not read back from the implementation."""
    batch = MigrationBatch(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        entity_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        cutover_date=CUTOVER,
        currency="GBP",
        clearing_account_id=uuid.uuid4(),
    )
    data = _commit_request(batch, approval_hash="a" * 64)

    canonical = (
        '{"approval":{"at":"2026-06-30T17:00:00Z",'
        '"name":"A. Accountant","scope":"entity + batch hash"},'
        '"batch_id":"11111111-1111-1111-1111-111111111111",'
        '"currency":"GBP","cutover_date":"2026-06-30",'
        '"entity_id":"22222222-2222-2222-2222-222222222222",'
        '"freeze_proof_hash":"'
        + FREEZE_HASH
        + '","manifest_hash":null,"opening_items":[],'
        '"opening_tb":{"description":"MIG-TB-001",'
        '"effective_date":"2026-06-30","postings":['
        '{"account_code":"1200","credit_amount":0,"debit_amount":1000,'
        '"description":null},'
        '{"account_code":"3000","credit_amount":1000,"debit_amount":0,'
        '"description":null}]},'
        '"schedules":[],"tax_basis":null}'
    )

    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert MigrationBatchService.approval_digest(batch, data) == expected


def test_the_approval_digest_binds_the_freeze_proof_and_the_numbers() -> None:
    batch = _batch()
    data = _commit_request(batch)
    digest = MigrationBatchService.approval_digest(batch, data)

    assert digest != MigrationBatchService.approval_digest(
        batch, data.model_copy(update={"freeze_proof_hash": "c" * 64})
    )
    assert digest != MigrationBatchService.approval_digest(
        batch, _commit_request(batch, debit_amount=999_999)
    )
    # The hash is what is compared, so it is not part of what it hashes.
    assert digest == MigrationBatchService.approval_digest(
        batch,
        data.model_copy(
            update={
                "approval": data.approval.model_copy(
                    update={"hash": "d" * 64}
                )
            }
        ),
    )


def test_payload_digest_binds_numbers_and_ignores_approval_metadata() -> None:
    batch = _batch()
    data = _commit_request(batch)
    digest = MigrationBatchService.payload_digest(batch, data)

    assert digest != MigrationBatchService.payload_digest(
        batch, _commit_request(batch, debit_amount=999_999)
    )
    assert digest != MigrationBatchService.payload_digest(
        batch, data.model_copy(update={"freeze_proof_hash": "c" * 64})
    )
    assert digest == MigrationBatchService.payload_digest(
        batch,
        data.model_copy(
            update={
                "approval": data.approval.model_copy(
                    update={"scope": "different approval wording"}
                )
            }
        ),
    )


def test_validate_approval_requires_an_approval_and_a_matching_hash() -> None:
    with pytest.raises(MigrationBatchError) as exc_info:
        _validate_approval(None)
    assert exc_info.value.error_type == "approval_required"

    approval = ApprovalInput(
        name="A. Accountant",
        at=datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc),
        scope="entity + batch hash",
        hash="0" * 64,
    )
    with pytest.raises(MigrationBatchError) as exc_info:
        _validate_approval(approval, expected_hash="a" * 64)
    assert exc_info.value.error_type == "approval_hash_mismatch"


@pytest.mark.asyncio
async def test_commit_refuses_a_target_book_that_already_has_postings() -> None:
    batch = _batch()
    db = _BatchSession(batch)
    db.scalar = AsyncMock(return_value=1)
    data = _with_approval_hash(batch, _commit_request(batch))

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(db, batch.id, data)

    assert exc_info.value.error_type == "target_not_empty"
    assert db.commits == 0


@pytest.mark.asyncio
async def test_a_fixed_64_hex_string_no_longer_satisfies_the_approval_gate() -> None:
    batch = _batch()
    db = _BatchSession(batch)
    data = _commit_request(batch, approval_hash=FIXED_HASH)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, data, entity_id=ENTITY_A
        )

    assert exc_info.value.error_type == "approval_hash_mismatch"
    assert db.gets == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_an_approval_for_different_numbers_is_refused() -> None:
    """An approval issued for payload X cannot authorise payload Y."""
    batch = _batch()
    original = _commit_request(batch)
    approved = _with_approval_hash(batch, original)
    tampered = approved.model_copy(
        update={
            "opening_tb": approved.opening_tb.model_copy(
                update={
                    "postings": [
                        CutoverPostingInput(
                            account_code="1200", debit_amount=999_999
                        ),
                        CutoverPostingInput(
                            account_code="3000", credit_amount=999_999
                        ),
                    ]
                }
            )
        }
    )
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, tampered, entity_id=ENTITY_A
        )

    assert exc_info.value.error_type == "approval_hash_mismatch"
    assert db.gets == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_an_approval_for_this_payload_passes_the_gate() -> None:
    """The positive control: the canonical hash is accepted and preflight runs."""
    batch = _batch()
    approved = _with_approval_hash(batch, _commit_request(batch))
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, approved, entity_id=ENTITY_A
        )

    # It got past the approval gate and into preflight, which refuses the
    # missing clearing account the fake session returns.
    assert exc_info.value.error_type == "clearing_account_unavailable"
    assert db.gets and db.gets[0][0].__name__ == "Account"
    assert db.commits == 0


@pytest.mark.asyncio
async def test_a_replaced_freeze_proof_is_refused_at_commit() -> None:
    """A staged batch's recorded freeze cannot be swapped at commit."""
    batch = _batch(freeze_proof_hash="d" * 64)
    data = _commit_request(batch, freeze_proof_hash="b" * 64)
    approved = _with_approval_hash(batch, data)
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, approved, entity_id=ENTITY_A
        )

    assert exc_info.value.error_type == "freeze_proof_mismatch"
    assert db.commits == 0


@pytest.mark.asyncio
async def test_the_staged_freeze_proof_is_accepted() -> None:
    batch = _batch(freeze_proof_hash=FREEZE_HASH)
    approved = _with_approval_hash(batch, _commit_request(batch))
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, approved, entity_id=ENTITY_A
        )

    assert exc_info.value.error_type == "clearing_account_unavailable"


@pytest.mark.asyncio
async def test_a_committer_cannot_also_be_the_cutover_approver() -> None:
    """Four eyes: the authenticated approver must not be the poster."""
    batch = _batch()
    committer = uuid.uuid4()
    # The approval was recorded against this same user, as the service's
    # approve endpoint can be called by the committer.
    batch.approval_approver_id = committer
    data = _commit_request(batch)
    approved = _with_approval_hash(batch, data)
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, approved, user_id=committer, entity_id=ENTITY_A
        )

    assert exc_info.value.error_type == "approval_separation_required"
    assert db.commits == 0


@pytest.mark.asyncio
async def test_an_actor_commit_must_name_an_approver() -> None:
    """A self-asserted approval name is not a second person."""
    batch = _batch()
    approved = _with_approval_hash(batch, _commit_request(batch))
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, approved, user_id=uuid.uuid4(), entity_id=ENTITY_A
        )

    assert exc_info.value.error_type == "approval_required"
    assert db.commits == 0


@pytest.mark.asyncio
async def test_an_actorless_commit_keeps_the_legacy_internal_path() -> None:
    """An internal batch has no second identity; the actor path is the gate."""
    batch = _batch()
    approved = _with_approval_hash(batch, _commit_request(batch))
    db = _BatchSession(batch)

    with pytest.raises(MigrationBatchError) as exc_info:
        await MigrationBatchService.commit_batch(
            db, batch.id, approved, entity_id=ENTITY_A
        )

    # It reached preflight (the fake clearing account), so the approver
    # check did not demand an identity an internal caller cannot have.
    assert exc_info.value.error_type == "clearing_account_unavailable"
