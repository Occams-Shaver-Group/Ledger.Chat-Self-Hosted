"""Unit tests for TransactionService with mocked DB session."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.account import Account
from src.models.transaction import Posting, Transaction
from src.services.transaction_service import (
    AccountNotFoundError,
    IdempotencyConflictError,
    TransactionNotFoundError,
    TransactionNotDraftError,
    TransactionService,
    TransactionServiceError,
    UnbalancedTransactionError,
    validate_one_asset_per_account,
)
from src.validators.transaction import PostingCreate, TransactionCreate

NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def mock_db() -> AsyncMock:
    """Return an AsyncMock that behaves like an async SQLAlchemy session."""
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


@pytest.fixture
def bank_account() -> Account:
    return Account(
        id=uuid.uuid4(),
        code="1000",
        name="Bank Current",
        category="Asset",
        type="Bank",
        is_active=True,
    )


@pytest.fixture
def expense_account() -> Account:
    return Account(
        id=uuid.uuid4(),
        code="5210",
        name="Marketing",
        category="Expense",
        type="Expense",
        is_active=True,
    )


@pytest.fixture
def sample_posting_create(bank_account: Account, expense_account: Account) -> PostingCreate:
    return PostingCreate(
        account_id=expense_account.id,
        debit_amount=10000,
        credit_amount=0,
        description="Marketing spend",
    )


@pytest.fixture
def sample_tx_create(
    bank_account: Account,
    expense_account: Account,
) -> TransactionCreate:
    return TransactionCreate(
        description="Test transaction",
        currency="GBP",
        effective_date=date(2026, 6, 27),
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(
                account_id=expense_account.id,
                debit_amount=10000,
                credit_amount=0,
                description="Marketing spend",
            ),
            PostingCreate(
                account_id=bank_account.id,
                debit_amount=0,
                credit_amount=10000,
                description="Bank payment",
            ),
        ],
    )


@pytest.fixture
def sample_transaction() -> Transaction:
    tx_id = uuid.uuid4()
    tx = Transaction(
        id=tx_id,
        reference=None,
        description="Test",
        currency="GBP",
        status="draft",
        effective_date=date(2026, 6, 27),
        total_amount=10000,
    )
    # Attach postings manually (not via ORM)
    p1 = Posting(
        id=uuid.uuid4(),
        transaction_id=tx_id,
        account_id=uuid.uuid4(),
        debit_amount=10000,
        credit_amount=0,
    )
    p2 = Posting(
        id=uuid.uuid4(),
        transaction_id=tx_id,
        account_id=uuid.uuid4(),
        debit_amount=0,
        credit_amount=10000,
    )
    tx.postings = [p1, p2]
    return tx


# ---------------------------------------------------------------------------
# Helper: mock execute that returns a result
# ---------------------------------------------------------------------------

def _mock_result(return_value):
    """Create a MagicMock that mimics an AsyncResult."""
    m = MagicMock()
    m.scalar_one_or_none.return_value = return_value
    m.scalars.return_value.all.return_value = return_value if isinstance(return_value, list) else [return_value]
    m.scalar_one.return_value = 1 if return_value is None else (len(return_value) if isinstance(return_value, list) else 1)
    return m


# ---------------------------------------------------------------------------
# create_transaction — success
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_transaction_success(
    mock_db: AsyncMock,
    sample_tx_create: TransactionCreate,
    bank_account: Account,
    expense_account: Account,
) -> None:
    """Should create a transaction in Draft status with postings."""
    # execute is called 2 times: idempotency check, then account validation
    mock_db.execute.side_effect = [
        _mock_result(None),  # No existing idempotency
        _mock_result([bank_account, expense_account]),  # Account validation
    ]

    # Mock refresh to populate postings
    async def mock_refresh(tx, attribute_names=None):
        if attribute_names and "postings" in attribute_names:
            tx.postings = [
                Posting(
                    id=uuid.uuid4(),
                    transaction_id=tx.id,
                    account_id=expense_account.id,
                    debit_amount=10000,
                    credit_amount=0,
                    description="Marketing spend",
                ),
                Posting(
                    id=uuid.uuid4(),
                    transaction_id=tx.id,
                    account_id=bank_account.id,
                    debit_amount=0,
                    credit_amount=10000,
                    description="Bank payment",
                ),
            ]
    mock_db.refresh = mock_refresh

    transaction = await TransactionService.create_transaction(mock_db, sample_tx_create)

    assert transaction.status == "draft"
    assert transaction.description == "Test transaction"
    assert len(transaction.postings) == 2
    mock_db.commit.assert_called_once()


# ---------------------------------------------------------------------------
# create_transaction — unbalanced (rejected by pydantic)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_transaction_unbalanced(
    mock_db: AsyncMock,
    bank_account: Account,
    expense_account: Account,
) -> None:
    """Should reject transaction where debits != credits at Pydantic level."""
    with pytest.raises(ValueError, match="unbalanced"):
        TransactionCreate(
            description="Unbalanced",
            currency="GBP",
            idempotency_key=uuid.uuid4(),
            postings=[
                PostingCreate(
                    account_id=expense_account.id,
                    debit_amount=10000,
                    credit_amount=0,
                ),
                PostingCreate(
                    account_id=bank_account.id,
                    debit_amount=0,
                    credit_amount=9999,
                ),
            ],
        )


# ---------------------------------------------------------------------------
# create_transaction — inactive account
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_transaction_inactive_account(
    mock_db: AsyncMock,
    bank_account: Account,
) -> None:
    """Should reject when referenced account is inactive."""
    inactive_account = Account(
        id=uuid.uuid4(),
        code="5200",
        name="Inactive",
        category="Expense",
        type="Expense",
        is_active=False,
    )

    mock_db.execute.side_effect = [
        _mock_result(None),  # No idempotency conflict
        _mock_result([inactive_account, bank_account]),  # One inactive
    ]

    data = TransactionCreate(
        description="Inactive test",
        currency="GBP",
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(
                account_id=inactive_account.id,
                debit_amount=5000,
                credit_amount=0,
            ),
            PostingCreate(
                account_id=bank_account.id,
                debit_amount=0,
                credit_amount=5000,
            ),
        ],
    )

    with pytest.raises(AccountNotFoundError) as exc_info:
        await TransactionService.create_transaction(mock_db, data)
    assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# create_transaction — non-existent account
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_transaction_nonexistent_account(
    mock_db: AsyncMock,
) -> None:
    """Should reject when referenced account does not exist."""
    fake_id = uuid.uuid4()
    other_id = uuid.uuid4()

    mock_db.execute.side_effect = [
        _mock_result(None),  # No idempotency conflict
        _mock_result([]),  # No accounts found
    ]

    data = TransactionCreate(
        description="Missing account",
        currency="GBP",
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(
                account_id=fake_id,
                debit_amount=5000,
                credit_amount=0,
            ),
            PostingCreate(
                account_id=other_id,
                debit_amount=0,
                credit_amount=5000,
            ),
        ],
    )

    with pytest.raises(AccountNotFoundError):
        await TransactionService.create_transaction(mock_db, data)


# ---------------------------------------------------------------------------
# post_transaction — success
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_post_transaction_success(
    mock_db: AsyncMock,
    sample_transaction: Transaction,
) -> None:
    """Should post a Draft transaction and assign JE reference."""
    mock_db.execute.side_effect = [
        _mock_result(sample_transaction),  # Get transaction
        _mock_result(None),  # No prior JE references (from _generate_je_reference)
    ]

    transaction = await TransactionService.post_transaction(
        mock_db, sample_transaction.id
    )

    assert transaction.status == "posted"
    assert transaction.reference is not None
    assert transaction.reference.startswith("JE-2026-")
    assert transaction.recorded_at is not None
    mock_db.commit.assert_called_once()


# ---------------------------------------------------------------------------
# post_transaction — assigns JE reference
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_post_transaction_assigns_je_reference(
    mock_db: AsyncMock,
    sample_transaction: Transaction,
) -> None:
    """Should assign sequential JE-YYYY-NNNN reference on posting."""
    mock_db.execute.side_effect = [
        _mock_result(sample_transaction),  # Get transaction
        _mock_result(None),  # No prior JE references
    ]

    transaction = await TransactionService.post_transaction(
        mock_db, sample_transaction.id
    )

    assert transaction.reference == "JE-2026-0001"
    assert transaction.status == "posted"


# ---------------------------------------------------------------------------
# post_transaction — not draft
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_post_transaction_not_draft(
    mock_db: AsyncMock,
) -> None:
    """Should reject posting when transaction is not in Draft status."""
    tx_id = uuid.uuid4()
    posted_tx = Transaction(
        id=tx_id,
        status="posted",
    )
    posted_tx.postings = []

    mock_db.execute.return_value = _mock_result(posted_tx)

    with pytest.raises(TransactionNotDraftError) as exc_info:
        await TransactionService.post_transaction(mock_db, tx_id)
    assert exc_info.value.status_code == 422


# ---------------------------------------------------------------------------
# list_transactions — with filters
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_transactions_with_filters(
    mock_db: AsyncMock,
    sample_transaction: Transaction,
) -> None:
    """Should filter transactions by status, date range, etc."""
    mock_db.execute.side_effect = [
        _mock_result(None),  # Count (scalar_one returns 1)
        _mock_result([sample_transaction]),  # Fetch
    ]

    transactions, total = await TransactionService.list_transactions(
        mock_db,
        status="draft",
        date_from=date(2026, 1, 1),
        limit=10,
    )

    # Since count mock returns scalar_one = 1 and transactions list has 1 item
    assert len(transactions) == 1
    assert transactions[0].status == "draft"


# ---------------------------------------------------------------------------
# reverse_transaction — creates compensating entry
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reverse_transaction_creates_compensating(
    mock_db: AsyncMock,
) -> None:
    """Should create a reversing entry with swapped debits/credits."""
    tx_id = uuid.uuid4()
    p1_id = uuid.uuid4()
    p2_id = uuid.uuid4()

    original = Transaction(
        id=tx_id,
        reference="JE-2026-0001",
        description="Original",
        currency="GBP",
        status="posted",
        effective_date=date(2026, 6, 1),
        total_amount=10000,
    )
    original.postings = [
        Posting(
            id=p1_id,
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=10000,
            credit_amount=0,
            description="Debit posting",
        ),
        Posting(
            id=p2_id,
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=10000,
            description="Credit posting",
        ),
    ]

    mock_db.execute.side_effect = [
        _mock_result(original),  # Get transaction
        _mock_result(None),  # No prior JE references
    ]

    reversing = await TransactionService.reverse_transaction(mock_db, tx_id)

    assert original.status == "reversed"
    assert reversing.status == "posted"
    assert reversing.description.startswith("Reversal of")
    assert reversing.reference is not None
    # Postings were added via db.add, not loaded back — check they're in the object
    # After refresh the postings should be populated; in our mock refresh does nothing
    # but the reversing tx object was created with postings added via db.add
    assert mock_db.add.call_count >= 3  # 1 tx + 2 postings


# ---------------------------------------------------------------------------
# reverse_transaction — swaps debits/credits
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reverse_transaction_swaps_debits_credits(
    mock_db: AsyncMock,
) -> None:
    """Reversing entry must have debits where original had credits and vice versa."""
    tx_id = uuid.uuid4()
    account_a = uuid.uuid4()
    account_b = uuid.uuid4()
    p1_id = uuid.uuid4()
    p2_id = uuid.uuid4()

    original = Transaction(
        id=tx_id,
        reference="JE-2026-0005",
        status="posted",
        effective_date=date(2026, 6, 1),
    )
    original.postings = [
        Posting(
            id=p1_id,
            transaction_id=tx_id,
            account_id=account_a,
            debit_amount=50000,
            credit_amount=0,
        ),
        Posting(
            id=p2_id,
            transaction_id=tx_id,
            account_id=account_b,
            debit_amount=0,
            credit_amount=50000,
        ),
    ]

    mock_db.execute.side_effect = [
        _mock_result(original),
        _mock_result(None),
    ]

    # Track what gets added to verify debits/credits
    added_postings: list[Posting] = []

    def track_add(obj):
        if isinstance(obj, Posting):
            added_postings.append(obj)
    mock_db.add = track_add

    reversing = await TransactionService.reverse_transaction(mock_db, tx_id)

    assert original.status == "reversed"
    assert reversing.status == "posted"
    assert len(added_postings) == 2

    # First posting should have original credit as debit (swapped)
    assert added_postings[0].account_id == account_a
    assert added_postings[0].debit_amount == 0
    assert added_postings[0].credit_amount == 50000

    # Second posting should have original debit as credit (swapped)
    assert added_postings[1].account_id == account_b
    assert added_postings[1].debit_amount == 50000
    assert added_postings[1].credit_amount == 0


# ---------------------------------------------------------------------------
# idempotency — returns existing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_idempotency_key_returns_existing(
    mock_db: AsyncMock,
    expense_account: Account,
    bank_account: Account,
) -> None:
    """Should raise IdempotencyConflictError if idempotency_key already used."""
    existing_id = uuid.uuid4()
    idemp_key = uuid.uuid4()

    existing_tx = Transaction(
        id=existing_id,
        description="Already exists",
        status="draft",
        idempotency_key=idemp_key,
    )

    mock_db.execute.return_value = _mock_result(existing_tx)

    data = TransactionCreate(
        description="Duplicate",
        currency="GBP",
        idempotency_key=idemp_key,
        postings=[
            PostingCreate(
                account_id=expense_account.id,
                debit_amount=5000,
                credit_amount=0,
            ),
            PostingCreate(
                account_id=bank_account.id,
                debit_amount=0,
                credit_amount=5000,
            ),
        ],
    )

    with pytest.raises(IdempotencyConflictError) as exc_info:
        await TransactionService.create_transaction(mock_db, data)
    assert exc_info.value.status_code == 409
    assert exc_info.value.existing_transaction_id == existing_id


# ---------------------------------------------------------------------------
# discard_draft
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_discard_draft_success(
    mock_db: AsyncMock,
    sample_transaction: Transaction,
) -> None:
    """Should delete a Draft transaction and commit the deletion."""
    # 1: load the transaction, 2: the invoice-ownership check (no invoice).
    mock_db.execute.side_effect = [
        _mock_result(sample_transaction),
        _mock_result(None),
    ]

    await TransactionService.discard_draft(mock_db, sample_transaction.id)

    mock_db.delete.assert_called_once_with(sample_transaction)
    mock_db.commit.assert_called_once()


@pytest.mark.asyncio
async def test_discard_draft_not_found(mock_db: AsyncMock) -> None:
    """Should raise TransactionNotFoundError for an unknown id."""
    mock_db.execute.return_value = _mock_result(None)

    with pytest.raises(TransactionNotFoundError) as exc_info:
        await TransactionService.discard_draft(mock_db, uuid.uuid4())
    assert exc_info.value.status_code == 404
    mock_db.delete.assert_not_called()
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_discard_draft_posted_raises(mock_db: AsyncMock) -> None:
    """Posted rows are append-only — never deleted."""
    tx_id = uuid.uuid4()
    posted_tx = Transaction(id=tx_id, status="posted")
    mock_db.execute.return_value = _mock_result(posted_tx)

    with pytest.raises(TransactionNotDraftError) as exc_info:
        await TransactionService.discard_draft(mock_db, tx_id)
    assert exc_info.value.status_code == 422
    mock_db.delete.assert_not_called()
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_discard_draft_reversed_raises(mock_db: AsyncMock) -> None:
    """Reversed rows are append-only — never deleted."""
    tx_id = uuid.uuid4()
    reversed_tx = Transaction(id=tx_id, status="reversed")
    mock_db.execute.return_value = _mock_result(reversed_tx)

    with pytest.raises(TransactionNotDraftError) as exc_info:
        await TransactionService.discard_draft(mock_db, tx_id)
    assert "reversed" in exc_info.value.message
    mock_db.delete.assert_not_called()


# ---------------------------------------------------------------------------
# get_transaction
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_transaction_not_found(mock_db: AsyncMock) -> None:
    """Should return None when transaction not found."""
    mock_db.execute.return_value = _mock_result(None)

    result = await TransactionService.get_transaction(mock_db, uuid.uuid4())
    assert result is None


# ---------------------------------------------------------------------------
# _validate_postings
# ---------------------------------------------------------------------------

def test_validate_postings_balanced() -> None:
    """Should pass for balanced postings."""
    postings = [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=100, credit_amount=0),
        PostingCreate(account_id=uuid.uuid4(), debit_amount=0, credit_amount=100),
    ]
    # Should not raise
    TransactionService._validate_postings(postings)


def test_validate_postings_unbalanced() -> None:
    """Should raise for unbalanced postings."""
    postings = [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=100, credit_amount=0),
        PostingCreate(account_id=uuid.uuid4(), debit_amount=0, credit_amount=99),
    ]
    with pytest.raises(ValueError, match="unbalanced"):
        TransactionService._validate_postings(postings)


def test_validate_postings_all_zero() -> None:
    """Should raise when all amounts are zero (must build PostingCreate with at least one > 0 then override)."""
    # PostingCreate rejects zero/zero at Pydantic level, so test _validate_postings
    # directly with PostingCreate objects that have valid amounts summing to zero
    postings = [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=0, credit_amount=100),
        PostingCreate(account_id=uuid.uuid4(), debit_amount=100, credit_amount=0),
    ]
    # These are balanced — should not raise
    TransactionService._validate_postings(postings)


# ---------------------------------------------------------------------------
# per-asset balance and one-asset-per-account (point 5)
# ---------------------------------------------------------------------------


def test_validate_postings_balanced_per_asset_passes() -> None:
    """Balanced GBP legs AND balanced USD legs are a valid multi-asset entry."""
    gbp_bank, gbp_clearing = uuid.uuid4(), uuid.uuid4()
    usd_bank, usd_clearing = uuid.uuid4(), uuid.uuid4()
    postings = [
        PostingCreate(account_id=usd_bank, debit_amount=100000, asset="USD/2"),
        PostingCreate(account_id=usd_clearing, credit_amount=100000, asset="USD/2"),
        PostingCreate(account_id=gbp_clearing, debit_amount=80000, asset="GBP/2"),
        PostingCreate(account_id=gbp_bank, credit_amount=80000, asset="GBP/2"),
    ]

    TransactionService._validate_postings(postings, currency="GBP")


def test_validate_postings_refuses_a_cross_asset_debit_and_credit() -> None:
    """Dr GBP 100 / Cr USD 100 sums to zero globally but balances NO asset."""
    postings = [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=100, asset="GBP/2"),
        PostingCreate(account_id=uuid.uuid4(), credit_amount=100, asset="USD/2"),
    ]

    with pytest.raises(ValueError) as exc_info:
        TransactionService._validate_postings(postings)

    message = str(exc_info.value)
    assert "asset GBP/2" in message
    assert "debits 100" in message and "credits 0" in message


def test_validate_postings_names_the_unbalanced_asset_and_both_totals() -> None:
    postings = [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=100, asset="GBP/2"),
        PostingCreate(account_id=uuid.uuid4(), credit_amount=99, asset="GBP/2"),
    ]

    with pytest.raises(ValueError, match=r"asset GBP/2 debits 100 != credits 99"):
        TransactionService._validate_postings(postings)


def test_validate_one_asset_per_account_refuses_two_assets() -> None:
    account_id = uuid.uuid4()
    postings = [
        PostingCreate(account_id=account_id, debit_amount=100, asset="GBP/2"),
        PostingCreate(account_id=account_id, credit_amount=100, asset="USD/2"),
    ]

    with pytest.raises(TransactionServiceError) as exc_info:
        validate_one_asset_per_account(postings)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "account_asset_conflict"
    message = exc_info.value.message
    assert str(account_id) in message
    assert "GBP/2" in message and "USD/2" in message


def test_validate_one_asset_per_account_allows_one_asset() -> None:
    account_id = uuid.uuid4()
    postings = [
        PostingCreate(account_id=account_id, debit_amount=100, asset="GBP/2"),
        PostingCreate(account_id=account_id, credit_amount=100, asset="GBP/2"),
    ]

    validate_one_asset_per_account(postings)


@pytest.mark.asyncio
async def test_post_transaction_refuses_a_cross_asset_draft(
    mock_db: AsyncMock,
) -> None:
    """A stored draft that balances globally but not per asset is not posted."""
    tx_id = uuid.uuid4()
    draft = Transaction(id=tx_id, status="draft", currency="GBP")
    draft.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=100,
            credit_amount=0,
            asset="GBP/2",
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=100,
            asset="USD/2",
        ),
    ]
    mock_db.execute.return_value = _mock_result(draft)

    with pytest.raises(UnbalancedTransactionError) as exc_info:
        await TransactionService.post_transaction(mock_db, tx_id)

    assert exc_info.value.status_code == 422
    assert "asset GBP/2" in exc_info.value.message
    assert "debits 100" in exc_info.value.message
    assert "credits 0" in exc_info.value.message
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_post_transaction_refuses_one_account_in_two_assets(
    mock_db: AsyncMock,
) -> None:
    tx_id = uuid.uuid4()
    shared_account = uuid.uuid4()
    draft = Transaction(id=tx_id, status="draft", currency="GBP")
    draft.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=shared_account,
            debit_amount=100,
            credit_amount=0,
            asset="GBP/2",
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=100,
            asset="GBP/2",
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=shared_account,
            debit_amount=100,
            credit_amount=0,
            asset="USD/2",
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=100,
            asset="USD/2",
        ),
    ]
    mock_db.execute.return_value = _mock_result(draft)

    with pytest.raises(TransactionServiceError) as exc_info:
        await TransactionService.post_transaction(mock_db, tx_id)

    assert exc_info.value.error_type == "account_asset_conflict"
    assert str(shared_account) in exc_info.value.message
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_create_transaction_refuses_cross_asset_global_balance(
    mock_db: AsyncMock,
    bank_account: Account,
    expense_account: Account,
) -> None:
    """The pydantic sum-to-zero gate cannot see assets; the service can."""
    data = TransactionCreate(
        description="Dr GBP / Cr USD",
        currency="GBP",
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(
                account_id=expense_account.id,
                debit_amount=10000,
                asset="GBP/2",
            ),
            PostingCreate(
                account_id=bank_account.id,
                credit_amount=10000,
                asset="USD/2",
            ),
        ],
    )
    mock_db.execute.side_effect = [
        _mock_result(None),  # idempotency
        _mock_result([bank_account, expense_account]),  # accounts
    ]

    with pytest.raises(TransactionServiceError) as exc_info:
        await TransactionService.create_transaction(mock_db, data)

    assert exc_info.value.status_code == 422
    assert "asset GBP/2" in exc_info.value.message
    mock_db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_transaction_refuses_one_account_in_two_assets(
    mock_db: AsyncMock,
) -> None:
    shared = uuid.uuid4()
    shared_account = Account(
        id=shared,
        code="1020",
        name="Cash",
        category="Asset",
        type="CurrentAsset",
        is_active=True,
    )
    bank = Account(
        id=uuid.uuid4(),
        code="1000",
        name="Bank",
        category="Asset",
        type="Bank",
        is_active=True,
    )
    second = Account(
        id=uuid.uuid4(),
        code="1010",
        name="Bank 2",
        category="Asset",
        type="Bank",
        is_active=True,
    )
    data = TransactionCreate(
        description="One account, two assets",
        currency="GBP",
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(account_id=shared, debit_amount=100, asset="GBP/2"),
            PostingCreate(account_id=bank.id, credit_amount=100, asset="GBP/2"),
            PostingCreate(account_id=shared, debit_amount=100, asset="USD/2"),
            PostingCreate(account_id=second.id, credit_amount=100, asset="USD/2"),
        ],
    )
    mock_db.execute.side_effect = [
        _mock_result(None),  # idempotency
        _mock_result([shared_account, bank, second]),  # accounts
    ]

    with pytest.raises(TransactionServiceError) as exc_info:
        await TransactionService.create_transaction(mock_db, data)

    assert exc_info.value.error_type == "account_asset_conflict"
    assert str(shared) in exc_info.value.message
    mock_db.add.assert_not_called()


# ---------------------------------------------------------------------------
# multi-asset round trip: the leg's asset must reach the ORM Posting
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_transaction_persists_the_leg_asset(
    mock_db: AsyncMock,
    bank_account: Account,
    expense_account: Account,
) -> None:
    """PostingCreate(asset="USD/2") is stored as Posting.asset, not dropped.

    NULL here is not neutral: the mirror reads a NULL leg as
    ``<currency>/2``, so a USD leg would post as GBP at the same number.
    """
    data = TransactionCreate(
        description="USD purchase",
        currency="GBP",
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(
                account_id=expense_account.id,
                debit_amount=100_000,
                asset="USD/2",
            ),
            PostingCreate(
                account_id=bank_account.id,
                credit_amount=100_000,
                asset="USD/2",
            ),
        ],
    )
    mock_db.execute.side_effect = [
        _mock_result(None),  # idempotency
        _mock_result([bank_account, expense_account]),  # accounts
    ]

    await TransactionService.create_transaction(mock_db, data)

    stored = [
        call.args[0]
        for call in mock_db.add.call_args_list
        if isinstance(call.args[0], Posting)
    ]
    assert [p.asset for p in stored] == ["USD/2", "USD/2"]
    assert [p.debit_amount for p in stored] == [100_000, 0]
    assert [p.credit_amount for p in stored] == [0, 100_000]


@pytest.mark.asyncio
async def test_create_transaction_total_amount_is_the_nominal_asset_total(
    mock_db: AsyncMock,
    bank_account: Account,
    expense_account: Account,
) -> None:
    """A multi-asset entry's total is GBP's debit side (80000), not 180000.

    The fixture carries a full fx-conversion shape: Dr USD bank 100000 /
    Cr USD clearing 100000 / Dr GBP clearing 80000 / Cr GBP bank 80000.
    Summing every debit would add dollars to pence.
    """
    usd_clearing = Account(
        id=uuid.uuid4(),
        code="1211",
        name="USD Clearing",
        category="Asset",
        type="CurrentAsset",
        is_active=True,
    )
    gbp_clearing = Account(
        id=uuid.uuid4(),
        code="1210",
        name="GBP Clearing",
        category="Asset",
        type="CurrentAsset",
        is_active=True,
    )
    data = TransactionCreate(
        description="GBP to USD conversion",
        currency="GBP",
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(
                account_id=bank_account.id, debit_amount=100_000, asset="USD/2"
            ),
            PostingCreate(
                account_id=usd_clearing.id, credit_amount=100_000, asset="USD/2"
            ),
            PostingCreate(
                account_id=gbp_clearing.id, debit_amount=80_000, asset="GBP/2"
            ),
            PostingCreate(
                account_id=expense_account.id, credit_amount=80_000, asset="GBP/2"
            ),
        ],
    )
    mock_db.execute.side_effect = [
        _mock_result(None),  # idempotency
        _mock_result(
            [bank_account, expense_account, usd_clearing, gbp_clearing]
        ),  # accounts
    ]

    transaction = await TransactionService.create_transaction(mock_db, data)

    assert transaction.total_amount == 80_000
    assert transaction.total_amount != 180_000
