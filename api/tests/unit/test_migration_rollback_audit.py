"""Rollback is an audited act: who reversed it, and in which period.

A cutover rollback reverses every journal a batch posted. Until this slice
the batch recorded *when* and *why*, not *who*, and the reversing journals
were dated ``date.today()`` — restating a later period instead of the one the
cutover belongs to. These tests pin the service-level guarantees without a
database; the real rows are proved in
``tests/integration/test_migration_commit_pg.py``.
"""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.models.migration import MigrationBatch
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
)
from src.services.transaction_service import TransactionService
from src.validators.migration import MigrationRollbackRequest

ENTITY_A = uuid.uuid4()
REVERSER = uuid.uuid4()
CUTOVER = date(2026, 6, 30)
CLEARING_ID = uuid.uuid4()


class _Result:
    def __init__(self, value, scalars=None) -> None:
        self.value = value
        self._scalars = scalars if scalars is not None else []

    def scalar_one_or_none(self):
        return self.value

    def scalars(self):
        return self

    def all(self):
        return list(self._scalars)


class _RollbackSession:
    """Answers the batch load, the transaction-id query and the items query."""

    def __init__(self, batch, *, user=None, transaction_ids=None, items=None):
        self.batch = batch
        self.user = user
        self.transaction_ids = transaction_ids or []
        self.items = items or []
        self.commits = 0
        self.rollbacks = 0
        self._results = [
            _Result(batch),
            _Result(None, self.transaction_ids),
            _Result(None, self.items),
        ]

    async def execute(self, statement):
        return self._results.pop(0)

    async def get(self, model, pk, **kwargs):
        if getattr(model, "__name__", "") == "User":
            if self.user is None:
                return None
            return self.user if pk == getattr(self.user, "id", None) else None
        return SimpleNamespace(
            id=CLEARING_ID,
            code="3200",
            category="Equity",
            is_active=False,
        )

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


def _batch(status: str = "posted") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        entity_id=ENTITY_A,
        status=status,
        cutover_date=CUTOVER,
        clearing_account_id=CLEARING_ID,
        reversed_at=None,
        reversed_by=None,
        rollback_reason=None,
    )


def _user(active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=REVERSER, is_active=active, role="owner")


@pytest.mark.asyncio
async def test_an_anonymous_rollback_is_refused_before_any_commit() -> None:
    batch = _batch()
    db = _RollbackSession(batch)

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.rollback_batch(
            db,
            batch.id,
            MigrationRollbackRequest(reason="anonymous attempt"),
            user_id=None,
        )

    assert raised.value.error_type == "authentication_required"
    assert raised.value.status_code == 401
    assert db.commits == 0
    assert batch.status == "posted"


@pytest.mark.asyncio
async def test_an_unknown_or_inactive_reverser_is_refused() -> None:
    for user in (None, _user(active=False)):
        batch = _batch()
        db = _RollbackSession(batch, user=user)

        with pytest.raises(MigrationBatchError) as raised:
            await MigrationBatchService.rollback_batch(
                db,
                batch.id,
                MigrationRollbackRequest(reason="not attributable"),
                user_id=REVERSER,
            )

        assert raised.value.error_type == "authentication_required"
        assert db.commits == 0
        assert batch.reversed_by is None


@pytest.mark.asyncio
async def test_rollback_records_the_caller_and_dates_reversals_at_cutover() -> None:
    batch = _batch()
    transaction_id = uuid.uuid4()
    db = _RollbackSession(
        batch, user=_user(), transaction_ids=[transaction_id]
    )
    reversing = SimpleNamespace(id=uuid.uuid4())

    with patch.object(
        TransactionService,
        "reverse_transaction",
        AsyncMock(return_value=reversing),
    ) as reverse, patch.object(
        MigrationBatchService,
        "_mirror_transactions",
        AsyncMock(),
    ), patch.object(
        MigrationBatchService,
        "_result",
        AsyncMock(return_value=SimpleNamespace(status="reversed")),
    ):
        result = await MigrationBatchService.rollback_batch(
            db,
            batch.id,
            MigrationRollbackRequest(reason="read-back mismatch"),
            user_id=REVERSER,
        )

    assert result.status == "reversed"
    assert batch.status == "reversed"
    assert batch.reversed_by == REVERSER
    assert batch.reversed_at is not None
    assert batch.rollback_reason == "read-back mismatch"
    assert db.commits == 1

    kwargs = reverse.await_args.kwargs
    assert kwargs["effective_date"] == CUTOVER
    assert kwargs["migration_batch_id"] == batch.id
    assert kwargs["commit"] is False


def test_the_model_declares_reversed_by_as_a_nullable_user_fk() -> None:
    column = MigrationBatch.__table__.c.reversed_by

    assert column.nullable is True
    assert {fk.target_fullname for fk in column.foreign_keys} == {"users.id"}


def test_the_migration_head_is_066_and_follows_the_caveat_migration() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    api_root = Path(__file__).resolve().parents[2]
    config = Config(str(api_root / "alembic.ini"))
    config.set_main_option("script_location", str(api_root / "alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["066"]
    head = scripts.get_revision("066")
    assert head.down_revision == "065"
    revision = scripts.get_revision("065")
    assert revision.down_revision == "064"
    revision = scripts.get_revision("064")
    assert revision.down_revision == "063"
    revision = scripts.get_revision("063")
    assert revision.down_revision == "062"
    # The year-end close foundation and approval-payload migrations remain
    # in the chain.
    revision = scripts.get_revision("062")
    assert revision.down_revision == "061"
    revision = scripts.get_revision("061")
    assert revision.down_revision == "060"
    # The settlement migration remains in the chain.
    revision = scripts.get_revision("060")
    assert revision.down_revision == "059"
