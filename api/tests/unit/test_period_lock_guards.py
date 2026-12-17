"""Unit tests for the period-lock guards in TransactionService and index.py."""

from __future__ import annotations

import ast
import json
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.transaction import Posting, Transaction
from src.services.period_lock_service import PeriodClosedError, PeriodLockService
from src.services.transaction_service import TransactionService


def _mock_result(return_value):
    m = MagicMock()
    m.scalar_one_or_none.return_value = return_value
    m.scalars.return_value.all.return_value = (
        return_value if isinstance(return_value, list) else [return_value]
    )
    m.scalar_one.return_value = (
        1 if return_value is None
        else (len(return_value) if isinstance(return_value, list) else 1)
    )
    return m


def _draft(*, entity_id: uuid.UUID | None, effective_date: date | None) -> Transaction:
    tx_id = uuid.uuid4()
    tx = Transaction(
        id=tx_id,
        entity_id=entity_id,
        status="draft",
        effective_date=effective_date,
        currency="GBP",
        total_amount=10_000,
    )
    tx.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=10_000,
            credit_amount=0,
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=10_000,
        ),
    ]
    return tx


def _posted(*, entity_id: uuid.UUID, effective_date: date) -> Transaction:
    tx_id = uuid.uuid4()
    tx = Transaction(
        id=tx_id,
        entity_id=entity_id,
        reference="JE-2026-0001",
        status="posted",
        effective_date=effective_date,
        currency="GBP",
        total_amount=10_000,
    )
    tx.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=10_000,
            credit_amount=0,
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=10_000,
        ),
    ]
    return tx


def _mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


# ---------------------------------------------------------------------------
# 409 JSON contract handler
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_period_closed_handler_returns_409_contract() -> None:
    from src.index import app

    handler = app.exception_handlers[PeriodClosedError]
    exc = PeriodClosedError(date(2026, 3, 31))
    response = await handler(None, exc)

    assert response.status_code == 409
    assert json.loads(response.body) == {
        "detail": {
            "type": "period_closed",
            "message": exc.message,
            "locked_through": "2026-03-31",
        }
    }


# ---------------------------------------------------------------------------
# Guard helper and effective-date fallbacks (mocked session)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_guard_skips_null_entity_scope() -> None:
    db = _mock_db()
    with patch.object(
        PeriodLockService, "assert_open", new_callable=AsyncMock
    ) as assert_open:
        await TransactionService._assert_period_open(
            db,
            entity_id=None,
            transaction_id=uuid.uuid4(),
            effective_date=date(2026, 2, 15),
            close_id=None,
            action="post",
        )
    assert_open.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_allows_authorised_close_posting() -> None:
    db = _mock_db()
    entity_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    close_id = uuid.uuid4()
    with (
        patch.object(
            PeriodLockService,
            "is_close_posting_authorised",
            new_callable=AsyncMock,
            return_value=True,
        ) as auth,
        patch.object(
            PeriodLockService, "assert_open", new_callable=AsyncMock
        ) as assert_open,
    ):
        await TransactionService._assert_period_open(
            db,
            entity_id=entity_id,
            transaction_id=transaction_id,
            effective_date=date(2026, 3, 31),
            close_id=close_id,
            action="post",
        )

    auth.assert_awaited_once_with(
        db,
        entity_id=entity_id,
        transaction_id=transaction_id,
        effective_date=date(2026, 3, 31),
        close_id=close_id,
    )
    assert_open.assert_not_awaited()


@pytest.mark.asyncio
async def test_guard_refuses_wrong_close_id_via_assert_open() -> None:
    db = _mock_db()
    locked = date(2026, 3, 31)
    with (
        patch.object(
            PeriodLockService,
            "is_close_posting_authorised",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch.object(
            PeriodLockService,
            "assert_open",
            new_callable=AsyncMock,
            side_effect=PeriodClosedError(locked),
        ) as assert_open,
    ):
        with pytest.raises(PeriodClosedError) as excinfo:
            await TransactionService._assert_period_open(
                db,
                entity_id=uuid.uuid4(),
                transaction_id=uuid.uuid4(),
                effective_date=date(2026, 2, 15),
                close_id=uuid.uuid4(),
                action="post",
            )
    assert excinfo.value.locked_through == locked
    assert_open.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_transaction_guard_uses_today_when_effective_date_none() -> None:
    entity_id = uuid.uuid4()
    tx = _draft(entity_id=entity_id, effective_date=None)
    db = _mock_db()
    db.execute.side_effect = [
        _mock_result(tx),  # load transaction
        _mock_result(None),  # JE reference lookup
    ]

    with patch.object(
        PeriodLockService, "assert_open", new_callable=AsyncMock
    ) as assert_open:
        result = await TransactionService.post_transaction(
            db, tx.id, commit=False, mirror=False
        )

    assert result.status == "posted"
    assert_open.assert_awaited_once_with(db, entity_id, date.today())


@pytest.mark.asyncio
async def test_post_transaction_refused_by_lock_leaves_draft() -> None:
    locked = date(2026, 3, 31)
    tx = _draft(entity_id=uuid.uuid4(), effective_date=date(2026, 2, 15))
    db = _mock_db()
    db.execute.return_value = _mock_result(tx)

    with patch.object(
        PeriodLockService,
        "assert_open",
        new_callable=AsyncMock,
        side_effect=PeriodClosedError(locked),
    ):
        with pytest.raises(PeriodClosedError) as excinfo:
            await TransactionService.post_transaction(
                db, tx.id, commit=False, mirror=False
            )

    assert excinfo.value.locked_through == locked
    assert tx.status == "draft"
    assert tx.reference is None
    db.commit.assert_not_awaited()
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_reverse_transaction_guard_uses_reversal_effective_date() -> None:
    entity_id = uuid.uuid4()
    original = _posted(entity_id=entity_id, effective_date=date(2026, 1, 10))
    db = _mock_db()
    db.execute.side_effect = [
        _mock_result(original),  # load original
        _mock_result(None),  # JE reference lookup
    ]
    reversal_date = date(2026, 2, 1)

    with patch.object(
        PeriodLockService, "assert_open", new_callable=AsyncMock
    ) as assert_open:
        reversing = await TransactionService.reverse_transaction(
            db,
            original.id,
            effective_date=reversal_date,
            commit=False,
            mirror=False,
        )

    assert_open.assert_awaited_once_with(db, entity_id, reversal_date)
    assert reversing.effective_date == reversal_date
    assert original.status == "reversed"


@pytest.mark.asyncio
async def test_reverse_transaction_guard_defaults_to_today() -> None:
    entity_id = uuid.uuid4()
    original = _posted(entity_id=entity_id, effective_date=date(2026, 1, 10))
    db = _mock_db()
    db.execute.side_effect = [
        _mock_result(original),
        _mock_result(None),
    ]

    with patch.object(
        PeriodLockService, "assert_open", new_callable=AsyncMock
    ) as assert_open:
        reversing = await TransactionService.reverse_transaction(
            db, original.id, commit=False, mirror=False
        )

    assert_open.assert_awaited_once_with(db, entity_id, date.today())
    assert reversing.effective_date == date.today()


# ---------------------------------------------------------------------------
# Structural check: the only Transaction "posted" writers are the two doors
# ---------------------------------------------------------------------------

def test_only_post_and_reverse_write_transaction_posted_status() -> None:
    """Keep the door list honest: no service sidesteps post/reverse.

    ``MigrationBatch.status = "posted"`` is not a Transaction writer and is
    deliberately excluded; what is checked is every ``Transaction(...,
    status="posted")`` constructor and every ``*.status = "posted"`` write
    to a transaction-named object (or any status write in
    transaction_service.py).
    """
    services_dir = Path(__file__).resolve().parents[2] / "src" / "services"
    writers: set[tuple[str, str]] = set()

    for path in sorted(services_dir.glob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))

        class Visitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.functions: list[str] = []

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self.functions.append(node.name)
                self.generic_visit(node)
                self.functions.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def _record(self) -> None:
                writers.add(
                    (
                        path.name,
                        self.functions[-1] if self.functions else "<module>",
                    )
                )

            def visit_Assign(self, node: ast.Assign) -> None:
                for target in node.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == "status"
                        and isinstance(node.value, ast.Constant)
                        and node.value.value == "posted"
                    ):
                        owner = (
                            target.value.id
                            if isinstance(target.value, ast.Name)
                            else ""
                        )
                        if (
                            path.name == "transaction_service.py"
                            or "tx" in owner.lower()
                            or "transaction" in owner.lower()
                        ):
                            self._record()
                self.generic_visit(node)

            def visit_Call(self, node: ast.Call) -> None:
                if isinstance(node.func, ast.Name):
                    func_name = node.func.id
                else:
                    func_name = getattr(node.func, "attr", "")
                if func_name == "Transaction":
                    for kw in node.keywords:
                        if (
                            kw.arg == "status"
                            and isinstance(kw.value, ast.Constant)
                            and kw.value.value == "posted"
                        ):
                            self._record()
                self.generic_visit(node)

        Visitor().visit(tree)

    assert writers == {
        ("transaction_service.py", "post_transaction"),
        ("transaction_service.py", "reverse_transaction"),
    }
