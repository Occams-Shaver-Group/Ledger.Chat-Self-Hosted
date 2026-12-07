"""Round-4 regressions: transaction / reconciliation / setup / VAT / banking.

Each test drives the REAL service through a small session double and asserts
the behaviour the finding requires — the cross-book request is refused and
the legitimate same-book request still works. Nothing here stubs the guard
itself.

Findings covered:
  8  reconciliation start_session had no entity scope
 11  discard_draft deleted any entity's draft by id
 24  Open Banking scope defaulted to fail-open (_UNSET)
 28  setup opening draft resolved accounts across entities
 29  VAT calculate_return enforced scope only when one was supplied
 34  JE reference MAX+1 was racy between concurrent posters
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from src.models.account import Account
from src.models.bank_account import BankAccount
from src.models.transaction import Transaction
from src.models.vat import VatPeriod, VatReturn
from src.services.bank_service import (
    BankAccountNotFoundError as OpenBankingBankAccountNotFoundError,
)
from src.services.open_banking_service import OpenBankingService, _connections
from src.services.reconciliation_service import (
    BankAccountNotFoundError,
    ReconciliationService,
)
from src.services.setup_service import SetupError, _create_opening_draft, _resolve_leg_account
from src.services.transaction_service import (
    JE_REFERENCE_LOCK_KEY,
    TransactionNotFoundError,
    TransactionService,
)
from src.services.vat_service import VatPeriodNotFoundError, VatService, VatServiceError
from src.validators.entity import SetupOpeningBalanceItem, SetupOpeningBalances
from src.validators.reconciliation import StartReconciliation

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Small result / session doubles
# ---------------------------------------------------------------------------


class _Result:
    """Enough of a SQLAlchemy result for the scalar and list reads."""

    def __init__(self, scalar=None, rows=()) -> None:
        self._scalar = scalar
        self._rows = list(rows)

    def scalar_one_or_none(self):
        if self._scalar is not None:
            return self._scalar
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        return self._scalar if self._scalar is not None else len(self._rows)

    def scalars(self):
        return self

    def all(self):
        return self._rows


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalars.return_value.all.return_value = (
        value if isinstance(value, list) else [value]
    )
    return result


def _count(value: int):
    result = MagicMock()
    result.scalar_one.return_value = value
    return result


def _account(code: str, category: str, type_: str, entity_id) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=f"{code} account",
        category=category,
        type=type_,
        entity_id=entity_id,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _bank_account(entity_id) -> BankAccount:
    return BankAccount(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Current Account",
        currency="GBP",
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# Finding 8 — start_session is entity-scoped
# ---------------------------------------------------------------------------


def _start_request(account: BankAccount) -> StartReconciliation:
    return StartReconciliation(
        bank_account_id=account.id,
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 30),
        opening_balance=0,
        closing_balance=0,
    )


@pytest.mark.asyncio
async def test_start_session_refuses_another_entitys_bank_account() -> None:
    """A session on company A's account is a 404 under company B's scope."""
    account = _bank_account(ENTITY_A)
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.execute.side_effect = [_result(account)]

    with pytest.raises(BankAccountNotFoundError) as exc_info:
        await ReconciliationService.start_session(
            db, _start_request(account), entity_id=ENTITY_B
        )

    assert exc_info.value.status_code == 404
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_start_session_in_the_owners_scope_still_opens() -> None:
    account = _bank_account(ENTITY_A)
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()

    async def _refresh(obj) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = NOW

    db.refresh = _refresh
    db.execute.side_effect = [_result(account), _count(10), _count(8)]

    session = await ReconciliationService.start_session(
        db, _start_request(account), entity_id=ENTITY_A
    )

    assert session.bank_account_id == account.id
    assert session.total_bank_lines == 10
    assert session.unmatched_count == 8


# ---------------------------------------------------------------------------
# Finding 11 — discard_draft is entity-scoped and locks the row
# ---------------------------------------------------------------------------


def _draft(entity_id) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        entity_id=entity_id,
        reference=None,
        description="Pending accrual",
        currency="GBP",
        status="draft",
        total_amount=1_000,
        effective_date=date(2026, 6, 15),
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.asyncio
async def test_discard_draft_refuses_another_entitys_draft() -> None:
    draft = _draft(ENTITY_A)
    db = AsyncMock()
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    db.execute.side_effect = [_result(draft)]

    with pytest.raises(TransactionNotFoundError):
        await TransactionService.discard_draft(
            db, draft.id, entity_id=ENTITY_B
        )

    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()
    # The row is read FOR UPDATE, like posting, so a draft cannot be deleted
    # while another request is posting it.
    stmt = db.execute.await_args_list[0].args[0]
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in compiled


@pytest.mark.asyncio
async def test_discard_draft_in_the_owners_scope_still_deletes() -> None:
    draft = _draft(ENTITY_A)
    db = AsyncMock()
    db.delete = AsyncMock()
    db.commit = AsyncMock()
    db.execute.side_effect = [_result(draft), _result(None)]

    await TransactionService.discard_draft(db, draft.id, entity_id=ENTITY_A)

    db.delete.assert_awaited_once_with(draft)
    db.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# Finding 24 — omitted Open Banking scope fails closed to the legacy book
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_connections():
    _connections.clear()
    yield
    _connections.clear()


def _open_banking_db(account: BankAccount) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.execute = AsyncMock(return_value=_result(account))
    return db


@pytest.mark.asyncio
async def test_open_banking_omitted_scope_cannot_connect_an_entity_account() -> None:
    """The old _UNSET default allowed any account; None means legacy only."""
    account = _bank_account(ENTITY_A)
    db = _open_banking_db(account)

    with pytest.raises(OpenBankingBankAccountNotFoundError):
        await OpenBankingService.connect_account(
            db, account.id, "test", {}
        )

    assert _connections.find(account.id, None) is None
    assert _connections.find(account.id, ENTITY_A) is None


@pytest.mark.asyncio
async def test_open_banking_omitted_sync_all_skips_entity_connections() -> None:
    account = _bank_account(ENTITY_A)
    db = _open_banking_db(account)
    await OpenBankingService.connect_account(
        db, account.id, "test", {}, entity_scope=ENTITY_A
    )

    result = await OpenBankingService.sync_all(db)

    assert result.accounts_synced == 0
    assert result.results == {}
    assert result.total_imported == 0


@pytest.mark.asyncio
async def test_open_banking_omitted_scope_keeps_the_legacy_book_working() -> None:
    """None is a real scope — the legacy book — not 'no scope at all'."""
    account = _bank_account(None)
    db = _open_banking_db(account)

    response = await OpenBankingService.connect_account(
        db, account.id, "test", {}
    )

    assert response.status == "connected"
    assert _connections.find(account.id, None) is not None


# ---------------------------------------------------------------------------
# Finding 28 — setup never resolves a leg into another entity's COA
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_setup_leg_resolution_discards_a_foreign_global_hit() -> None:
    """The unscoped lookup may return another book's row; it is not used."""
    own = _account("1000", "Asset", "Bank", ENTITY_A)

    with patch(
        "src.services.setup_service.CoaService.get_account_by_code",
        AsyncMock(return_value=_account("1000", "Asset", "Bank", ENTITY_B)),
    ):
        resolved = await _resolve_leg_account(
            AsyncMock(), "1000", {"1000": own}, entity_id=ENTITY_A
        )

    assert resolved is own


@pytest.mark.asyncio
async def test_setup_leg_resolution_does_not_fall_through_to_another_book() -> None:
    """A code only present in another COA is a miss, not a foreign hit.

    The scoped path queries this book's rows and the shared NULL-scoped rows
    only; a foreign row is never a candidate.  The unscoped service lookup is
    not consulted at all when the entity is known.
    """
    missing = MagicMock()
    missing.scalars.return_value.first.return_value = None
    db = AsyncMock()
    db.execute = AsyncMock(return_value=missing)

    with patch(
        "src.services.setup_service.CoaService.get_account_by_code",
        AsyncMock(return_value=_account("3000", "Equity", "Equity", ENTITY_B)),
    ) as unscoped:
        resolved = await _resolve_leg_account(
            db, "3000", {}, entity_id=ENTITY_A
        )

    assert resolved is None
    unscoped.assert_not_awaited()


@pytest.mark.asyncio
async def test_opening_draft_refuses_an_account_from_another_entity() -> None:
    """Even if the scoped query returns a foreign row, the draft refuses it."""
    foreign_bank = _account("1000", "Asset", "Bank", ENTITY_B)
    foreign_equity = _account("3000", "Equity", "Equity", ENTITY_B)

    accounts_result = MagicMock()
    accounts_result.scalars.return_value.all.return_value = [
        foreign_bank,
        foreign_equity,
    ]

    db = AsyncMock()
    db.execute = AsyncMock(return_value=accounts_result)

    opening = SetupOpeningBalances(
        opening_date=date(2026, 4, 6),
        equity_account_code="3000",
        assets=[SetupOpeningBalanceItem(code="1000", balance_pence=1_000_000)],
    )

    with (
        patch(
            "src.services.setup_service.CoaService.get_account_by_code",
            AsyncMock(return_value=None),
        ),
        pytest.raises(SetupError) as exc_info,
    ):
        await _create_opening_draft(db, opening, entity_id=ENTITY_A)

    assert exc_info.value.status_code == 422
    # The draft was never created from foreign legs.
    assert db.add.call_count == 0


# ---------------------------------------------------------------------------
# Finding 29 — VAT calculate_return fails closed on an omitted scope
# ---------------------------------------------------------------------------


def _vat_period(entity_id) -> VatPeriod:
    period = VatPeriod(
        id=uuid.uuid4(),
        entity_id=entity_id,
        start_date=date(2026, 4, 1),
        end_date=date(2026, 6, 30),
        scheme="standard",
        flat_rate_percentage=None,
        status="open",
        closed_at=None,
        created_at=NOW,
    )
    period.returns = []
    return period


class _VatSession:
    """Session double: a period, company rows, and no transactions."""

    def __init__(
        self,
        period: VatPeriod,
        *,
        company_ids=(),
        transactions=(),
        probe_error: Exception | None = None,
    ) -> None:
        self.period = period
        self.company_ids = list(company_ids)
        self.transactions = list(transactions)
        self.probe_error = probe_error
        self.added: list = []
        self.commits = 0
        self.statements: list[str] = []

    async def get(self, model, pk, **kwargs):
        if model is VatPeriod:
            return self.period
        return None

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        if "FROM entities" in sql:
            if self.probe_error is not None:
                raise self.probe_error
            return _Result(rows=self.company_ids)
        if "FROM transactions" in sql:
            return _Result(rows=self.transactions)
        return _Result(rows=[])

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj, attribute_names=None) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = NOW
        if isinstance(obj, VatPeriod) and obj.status is None:
            obj.status = "open"


@pytest.mark.asyncio
async def test_vat_unscoped_caller_cannot_calculate_a_company_period() -> None:
    """The deployment has a company row, so an omitted scope is refused."""
    period = _vat_period(ENTITY_A)
    db = _VatSession(period, company_ids=[ENTITY_A])

    with pytest.raises(VatPeriodNotFoundError):
        await VatService.calculate_return(db, period.id)

    assert db.commits == 0
    assert not [obj for obj in db.added if isinstance(obj, VatReturn)]


@pytest.mark.asyncio
async def test_vat_scoped_caller_can_calculate_its_own_period() -> None:
    period = _vat_period(ENTITY_A)
    db = _VatSession(period, company_ids=[ENTITY_A])

    result = await VatService.calculate_return(
        db, period.id, entity_id=ENTITY_A
    )

    created = next(obj for obj in db.added if isinstance(obj, VatReturn))
    assert created.entity_id == ENTITY_A
    assert result.vat_return.period_id == period.id
    assert db.commits == 1


@pytest.mark.asyncio
async def test_vat_unscoped_probe_failure_refuses_instead_of_failing_open() -> None:
    period = _vat_period(ENTITY_A)
    db = _VatSession(
        period, company_ids=[ENTITY_A], probe_error=RuntimeError("db down")
    )

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.calculate_return(db, period.id)

    assert exc_info.value.status_code == 503
    assert db.commits == 0


@pytest.mark.asyncio
async def test_vat_legacy_period_still_calculates_in_a_legacy_deployment() -> None:
    """A deployment with no company rows keeps the NULL book working."""
    period = _vat_period(None)
    db = _VatSession(period, company_ids=[])

    result = await VatService.calculate_return(db, period.id)

    created = next(obj for obj in db.added if isinstance(obj, VatReturn))
    assert created.entity_id is None
    assert result.vat_return.period_id == period.id
    assert db.commits == 1


# ---------------------------------------------------------------------------
# Finding 34 — JE reference allocation is serialised before MAX+1
# ---------------------------------------------------------------------------


class _Dialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _Bind:
    def __init__(self, name: str) -> None:
        self.dialect = _Dialect(name)


class _JeSession:
    """Records the statements of ``_generate_je_reference`` in order."""

    def __init__(self, dialect: str, last_reference: str | None) -> None:
        self.bind = _Bind(dialect)
        self.last_reference = last_reference
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params))
        if "pg_advisory_xact_lock" in sql:
            # The advisory lock returns void.
            return _Result()
        return _Result(self.last_reference)


@pytest.mark.asyncio
async def test_je_reference_takes_the_advisory_lock_before_reading_max() -> None:
    db = _JeSession("postgresql", "JE-2026-0042")

    reference = await TransactionService._generate_je_reference(
        db, date(2026, 7, 1)
    )

    assert reference == "JE-2026-0043"
    assert len(db.calls) == 2, db.calls
    lock_sql, lock_params = db.calls[0]
    assert "pg_advisory_xact_lock" in lock_sql
    assert lock_params == {"key": JE_REFERENCE_LOCK_KEY + 2026}
    select_sql, _ = db.calls[1]
    assert "FROM transactions" in select_sql


@pytest.mark.asyncio
async def test_je_reference_first_number_still_starts_at_one() -> None:
    db = _JeSession("postgresql", None)

    reference = await TransactionService._generate_je_reference(
        db, date(2026, 1, 15)
    )

    assert reference == "JE-2026-0001"
    assert "pg_advisory_xact_lock" in db.calls[0][0]


@pytest.mark.asyncio
async def test_je_reference_skips_the_postgres_lock_on_sqlite() -> None:
    """SQLite is single-writer; the unique index remains its backstop."""
    db = _JeSession("sqlite", "JE-2026-0009")

    reference = await TransactionService._generate_je_reference(
        db, date(2026, 3, 1)
    )

    assert reference == "JE-2026-0010"
    assert len(db.calls) == 1
    assert "pg_advisory_xact_lock" not in db.calls[0][0]
