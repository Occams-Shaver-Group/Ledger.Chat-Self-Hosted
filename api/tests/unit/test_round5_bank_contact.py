"""Round 5 regressions: contact-merge scope, bank-rule apply bounds,
unbounded statement imports and bank-rule entity authority.

Findings:
* cbd3aaee — a contact merge repointed references across every company when
  no entity scope was supplied (and never scoped the UPDATEs).
* b5cac917 — ``apply_all_pending`` ran rules × transactions without a total
  work bound (ReDoS residual / event-loop DoS).
* f54a239f — CSV/OFX import had no service-level byte, row or error cap.
* 239129bb — bank-rule routes took entity authority from a raw query
  parameter instead of the shared resolved scope.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://test:test@localhost:5432/test_db",
)

from src.models.bank_account import BankAccount, BankTransaction
from src.models.bank_rule import BankRule
from src.models.contact import Contact
from src.routes import bank_rules as bank_rules_routes
from src.routes.bank_rules import (
    ApplyRulesRequest,
    _require_account_in_scope,
    _resolve_scope,
    apply_rules_to_pending,
    list_rules,
)
from src.services import bank_rule_service, bank_service
from src.services.bank_rule_service import (
    BankRuleService,
    _MatchBudget,
    _regex_matches,
)
from src.services.bank_service import (
    MAX_IMPORT_BYTES,
    MAX_IMPORT_ERRORS,
    MAX_IMPORT_ROWS,
    BankService,
    BankServiceError,
)
from src.services.contact_service import (
    ContactMergeError,
    ContactNotFoundError,
    ContactService,
)
from src.validators.bank_rule import MAX_REGEX_LENGTH

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
TODAY = date(2026, 7, 1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _result(value=None, *, rowcount: int = 0) -> MagicMock:
    """A MagicMock standing in for an AsyncResult."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    result.scalar_one.return_value = 1
    result.rowcount = rowcount
    if isinstance(value, list):
        result.scalars.return_value.all.return_value = value
    elif value is None:
        result.scalars.return_value.all.return_value = []
    else:
        result.scalars.return_value.all.return_value = [value]
    return result


def _contact(entity_id, name: str) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        entity_id=entity_id,
        type="supplier",
        name=name,
        country="GB",
        payment_terms="Net 30",
        currency="GBP",
        status="active",
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _account(entity_id) -> BankAccount:
    return BankAccount(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Current account",
        sort_code="20-00-00",
        account_number="12345678",
        currency="GBP",
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _transaction(account: BankAccount, description: str) -> BankTransaction:
    return BankTransaction(
        id=uuid.uuid4(),
        bank_account_id=account.id,
        date=TODAY,
        description=description,
        amount=-500,
        status="imported",
        created_at=NOW,
    )


def _rule(
    *,
    field: str = "description",
    operator: str = "contains",
    value: str = "TESCO",
    entity_id=None,
) -> BankRule:
    return BankRule(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name="Rule",
        condition_field=field,
        condition_operator=operator,
        condition_value=value,
        action_type="set_category",
        action_value="Groceries",
        priority=100,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _update_statements(db: AsyncMock) -> list:
    return [
        call.args[0]
        for call in db.execute.await_args_list
        if getattr(call.args[0], "is_update", False)
    ]


# ===========================================================================
# Finding cbd3aaee — contact merge is confined to one book
# ===========================================================================


@pytest.mark.asyncio
async def test_merge_null_scope_targets_the_legacy_null_book_only() -> None:
    """``entity_id=None`` is the NULL book, not "every company"."""
    db = AsyncMock()
    db.execute.return_value = _result(None)

    with pytest.raises(ContactNotFoundError):
        await ContactService.merge(
            db, uuid.uuid4(), uuid.uuid4(), entity_id=None
        )

    stmt = db.execute.await_args.args[0]
    assert "contacts.entity_id IS NULL" in str(stmt)


@pytest.mark.asyncio
async def test_merge_refuses_a_contact_from_another_company() -> None:
    db = AsyncMock()
    db.execute.return_value = _result(None)

    with pytest.raises(ContactNotFoundError):
        await ContactService.merge(
            db, uuid.uuid4(), uuid.uuid4(), entity_id=ENTITY_A
        )

    stmt = db.execute.await_args.args[0]
    assert ENTITY_A in stmt.compile().params.values()


@pytest.mark.asyncio
async def test_merge_repoints_only_rows_of_the_same_book(monkeypatch) -> None:
    """Entity-owned tables carry an entity predicate; the blast radius is one book."""
    target = _contact(ENTITY_A, "Ryman")
    source = _contact(ENTITY_A, "RYMAN STATIONERY")
    db = AsyncMock()
    db.execute.side_effect = [
        _result(target),
        _result(source),
    ] + [_result(rowcount=2) for _ in range(6)]
    monkeypatch.setattr(
        ContactService, "_to_response", staticmethod(lambda contact: None)
    )

    await ContactService.merge(
        db, target.id, source.id, entity_id=ENTITY_A
    )

    updates = _update_statements(db)
    assert len(updates) == 6
    for stmt in updates:
        assert "contact_id" in str(stmt), str(stmt)
    scoped_sql = " ".join(str(stmt) for stmt in updates)
    assert "transactions.entity_id" in scoped_sql
    assert "invoices.entity_id" in scoped_sql
    for stmt in updates:
        if "transactions.entity_id" in str(stmt) or "invoices.entity_id" in str(
            stmt
        ):
            assert ENTITY_A in stmt.compile().params.values(), str(stmt)
    assert source.status == "archived"


@pytest.mark.asyncio
async def test_null_scope_merge_is_refused_once_a_company_exists() -> None:
    """The NULL book stops being a safe merge target in a multi-company DB."""
    db = AsyncMock()
    db.execute.return_value = _result(uuid.uuid4())

    with pytest.raises(ContactMergeError) as exc:
        await ContactService.merge(
            db, uuid.uuid4(), uuid.uuid4(), entity_id=None
        )

    assert "legacy" in str(exc.value)


# ===========================================================================
# Finding f54a239f — import caps are enforced in the service
# ===========================================================================


@pytest.mark.asyncio
async def test_import_csv_refuses_oversized_payload() -> None:
    db = AsyncMock()
    account = _account(ENTITY_A)
    db.execute.return_value = _result(account)

    with pytest.raises(BankServiceError) as exc:
        await BankService.import_csv(
            db,
            account.id,
            b"x" * (MAX_IMPORT_BYTES + 1),
            entity_id=ENTITY_A,
        )

    assert exc.value.status_code == 422
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_import_csv_refuses_too_many_rows() -> None:
    db = AsyncMock()
    account = _account(ENTITY_A)
    db.execute.return_value = _result(account)
    payload = (
        b"Date,Description,Amount\n"
        + b"01/06/2026,Test,-1.00\n" * (MAX_IMPORT_ROWS + 1)
    )

    with pytest.raises(BankServiceError) as exc:
        await BankService.import_csv(
            db, account.id, payload, entity_id=ENTITY_A
        )

    assert exc.value.status_code == 422
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_import_csv_caps_retained_error_list() -> None:
    db = AsyncMock()
    account = _account(ENTITY_A)
    bad_rows = b",Missing date,-1.00\n" * (MAX_IMPORT_ERRORS + 5)
    db.execute.side_effect = [_result(account), _result([])]

    result = await BankService.import_csv(
        db,
        account.id,
        b"Date,Description,Amount\n" + bad_rows,
        entity_id=ENTITY_A,
    )

    assert result.imported_count == 0
    assert result.skipped_count == MAX_IMPORT_ERRORS + 5
    assert len(result.errors) == MAX_IMPORT_ERRORS + 1
    assert "omitted" in result.errors[-1]


@pytest.mark.asyncio
async def test_import_ofx_refuses_too_many_transactions(monkeypatch) -> None:
    db = AsyncMock()
    account = _account(ENTITY_A)
    db.execute.side_effect = [_result(account), _result([])]
    monkeypatch.setattr(bank_service, "MAX_IMPORT_ROWS", 2)

    transactions = [
        SimpleNamespace(
            id=f"FITID-{i}",
            date=datetime(2026, 7, 1),
            amount=-1.0,
            memo="Test",
            payee=None,
            name=None,
            checknum=None,
            type=None,
        )
        for i in range(3)
    ]

    class FakeParser:
        def parse(self, handle):
            statement = SimpleNamespace(transactions=transactions)
            return SimpleNamespace(
                account=SimpleNamespace(statement=statement)
            )

    monkeypatch.setattr(bank_service.ofxparse, "OfxParser", FakeParser)

    with pytest.raises(BankServiceError) as exc:
        await BankService.import_ofx(
            db, account.id, b"OFXHEADER:100\n", entity_id=ENTITY_A
        )

    assert exc.value.status_code == 422
    db.add.assert_not_called()


# ===========================================================================
# Finding b5cac917 — apply_all_pending has a total work bound
# ===========================================================================


def test_regex_matcher_refuses_an_overlong_stored_pattern() -> None:
    assert _regex_matches("a" * (MAX_REGEX_LENGTH + 1), "aaaa") is False


@pytest.mark.asyncio
async def test_apply_all_pending_caps_transactions(monkeypatch) -> None:
    monkeypatch.setattr(bank_rule_service, "MAX_TRANSACTIONS_PER_APPLY", 2)
    monkeypatch.setattr(bank_rule_service, "MAX_RULE_EVALUATIONS", 1_000)

    db = AsyncMock()
    account = _account(ENTITY_A)
    db.get.return_value = account
    transactions = [_transaction(account, "TESCO STORE") for _ in range(5)]
    db.execute.side_effect = [
        _result([_rule(entity_id=ENTITY_A)]),
        _result(transactions),
    ]

    response = await BankRuleService.apply_all_pending(db, account.id)

    assert response.categorized_count == 2
    assert all(tx.status == "categorized" for tx in transactions[:2])
    assert all(tx.status == "imported" for tx in transactions[2:])


@pytest.mark.asyncio
async def test_apply_all_pending_caps_total_evaluations(monkeypatch) -> None:
    monkeypatch.setattr(bank_rule_service, "MAX_RULE_EVALUATIONS", 2)
    monkeypatch.setattr(bank_rule_service, "MAX_TRANSACTIONS_PER_APPLY", 100)

    db = AsyncMock()
    account = _account(ENTITY_A)
    db.get.return_value = account
    transactions = [_transaction(account, "TESCO STORE") for _ in range(5)]
    db.execute.side_effect = [
        _result([_rule(entity_id=ENTITY_A)]),
        _result(transactions),
    ]

    response = await BankRuleService.apply_all_pending(db, account.id)

    assert response.categorized_count == 2
    assert all(tx.status == "imported" for tx in transactions[2:])


@pytest.mark.asyncio
async def test_apply_all_pending_caps_failed_patterns(monkeypatch) -> None:
    """A pattern that keeps failing cannot be paid for on every row."""
    monkeypatch.setattr(bank_rule_service, "MAX_MATCH_FAILURES", 2)
    monkeypatch.setattr(bank_rule_service, "MAX_RULE_EVALUATIONS", 1_000)

    def always_fails(rule, transaction, *, budget=None):
        assert budget is not None
        budget.refuse()
        return False

    monkeypatch.setattr(
        BankRuleService,
        "_evaluate_condition",
        staticmethod(always_fails),
    )

    db = AsyncMock()
    account = _account(ENTITY_A)
    db.get.return_value = account
    transactions = [_transaction(account, "ANY") for _ in range(10)]
    db.execute.side_effect = [
        _result([_rule(entity_id=ENTITY_A)]),
        _result(transactions),
    ]

    response = await BankRuleService.apply_all_pending(db, account.id)

    assert response.categorized_count == 0
    assert all(tx.status == "imported" for tx in transactions)


def test_match_budget_exhausts_at_the_failure_cap() -> None:
    budget = _MatchBudget()
    for _ in range(bank_rule_service.MAX_MATCH_FAILURES):
        assert budget.spend() is True
        budget.refuse()
    assert budget.spend() is False


# ===========================================================================
# Finding 239129bb — bank-rule routes use the shared resolved scope
# ===========================================================================


def test_list_rules_has_no_raw_entity_authority_parameter() -> None:
    import inspect

    for handler in (list_rules, bank_rules_routes.create_rule):
        params = inspect.signature(handler).parameters
        assert "scope" in params
        assert "entity_id" not in params


@pytest.mark.asyncio
async def test_list_rules_passes_the_resolved_scope_to_the_service(
    monkeypatch,
) -> None:
    captured: dict = {}

    async def fake_list(db, include_inactive=False, *, entity_id=None):
        captured["entity_id"] = entity_id
        return []

    monkeypatch.setattr(BankRuleService, "list_rules", fake_list)

    assert await list_rules(scope=ENTITY_A, db=AsyncMock()) == []
    assert captured["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_create_rule_passes_the_resolved_scope_to_the_service(
    monkeypatch,
) -> None:
    captured: dict = {}

    async def fake_create(db, data, *, entity_id=None):
        captured["entity_id"] = entity_id
        return SimpleNamespace(name=data.name)

    monkeypatch.setattr(BankRuleService, "create_rule", fake_create)
    body = SimpleNamespace(name="Rule")

    await bank_rules_routes.create_rule(
        body, scope=ENTITY_B, db=AsyncMock()
    )

    assert captured["entity_id"] == ENTITY_B


@pytest.mark.asyncio
async def test_resolve_scope_validates_an_explicit_company() -> None:
    """The local helper delegates to the shared resolver (404 on unknown)."""
    db = AsyncMock()
    db.execute.return_value = _result(None)

    with pytest.raises(HTTPException) as exc:
        await _resolve_scope(db, ENTITY_A)

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_apply_rules_refuses_a_foreign_bank_account() -> None:
    db = AsyncMock()
    foreign = _account(ENTITY_B)
    db.get.return_value = foreign

    with pytest.raises(HTTPException) as exc:
        await apply_rules_to_pending(
            ApplyRulesRequest(bank_account_id=foreign.id),
            scope=ENTITY_A,
            db=db,
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_account_scope_accepts_the_legacy_null_book() -> None:
    db = AsyncMock()
    legacy = _account(None)
    db.get.return_value = legacy

    await _require_account_in_scope(db, legacy.id, None)
