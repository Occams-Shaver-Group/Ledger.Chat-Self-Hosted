"""Round-5 finding 30 — cutover four-eyes approval is a recorded decision.

The commit body used to name its own approver.  These tests drive the real
service: approval is written by an authenticated call on the batch row, and
commit reads that row (not the payload) before it posts.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.models.migration import MigrationBatch
from src.models.user import User
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
    _load_independent_approver,
)
from src.validators.migration import MigrationApprovalRequest

ENTITY_A = uuid.uuid4()
APPROVER = uuid.uuid4()
COMMITTER = uuid.uuid4()


class _Result:
    def __init__(self, value) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _Session:
    def __init__(self, batch, *, user=None) -> None:
        self.batch = batch
        self.user = user or SimpleNamespace(
            id=APPROVER, is_active=True, display_name="A. Approver",
            email="approver@example.com",
        )
        self.commits = 0

    async def execute(self, statement):
        return _Result(self.batch)

    async def get(self, model, pk, **kwargs):
        if model is User:
            return self.user if pk == getattr(self.user, "id", None) else None
        return None

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, row) -> None:
        return None


def _batch(approver_id=None) -> MigrationBatch:
    return MigrationBatch(
        id=uuid.uuid4(),
        entity_id=ENTITY_A,
        status="staged",
        cutover_date=date(2026, 6, 30),
        currency="GBP",
        approval_approver_id=approver_id,
        clearing_account_id=uuid.uuid4(),
    )


@pytest.mark.asyncio
async def test_an_authenticated_approval_is_recorded_on_the_batch() -> None:
    batch = _batch()
    db = _Session(batch)

    result = await MigrationBatchService.approve_batch(
        db,
        batch.id,
        MigrationApprovalRequest(scope="staged batch + cutover date", payload_hash="a" * 64),
        APPROVER,
        entity_id=ENTITY_A,
    )

    assert batch.approval_approver_id == APPROVER
    assert batch.approval_name == "A. Approver"
    assert batch.approval_scope == "staged batch + cutover date"
    assert batch.approval_at is not None
    assert result.approver_user_id == APPROVER
    assert db.commits == 1


@pytest.mark.asyncio
async def test_a_second_user_cannot_overwrite_the_recording() -> None:
    batch = _batch(APPROVER)
    db = _Session(
        batch,
        user=SimpleNamespace(
            id=COMMITTER, is_active=True, display_name="B. Committer"
        ),
    )

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.approve_batch(
            db,
            batch.id,
            MigrationApprovalRequest(scope="replacement", payload_hash="a" * 64),
            COMMITTER,
            entity_id=ENTITY_A,
        )

    assert raised.value.error_type == "already_approved"
    assert batch.approval_approver_id == APPROVER
    assert db.commits == 0


@pytest.mark.asyncio
async def test_commit_requires_a_recorded_approval() -> None:
    batch = _batch()
    db = _Session(batch)

    with pytest.raises(MigrationBatchError) as raised:
        await _load_independent_approver(db, batch, COMMITTER)

    assert raised.value.error_type == "approval_required"


@pytest.mark.asyncio
async def test_the_committer_cannot_be_the_recorded_approver() -> None:
    batch = _batch(COMMITTER)
    db = _Session(batch, user=SimpleNamespace(id=COMMITTER, is_active=True))

    with pytest.raises(MigrationBatchError) as raised:
        await _load_independent_approver(db, batch, COMMITTER)

    assert raised.value.error_type == "approval_separation_required"


@pytest.mark.asyncio
async def test_an_inactive_approver_is_refused() -> None:
    batch = _batch(APPROVER)
    db = _Session(batch, user=SimpleNamespace(id=APPROVER, is_active=False))

    with pytest.raises(MigrationBatchError) as raised:
        await _load_independent_approver(db, batch, COMMITTER)

    assert raised.value.error_type == "approval_required"


@pytest.mark.asyncio
async def test_a_different_active_approver_releases_the_commit() -> None:
    batch = _batch(APPROVER)
    db = _Session(batch)

    assert (
        await _load_independent_approver(db, batch, COMMITTER) == APPROVER
    )


@pytest.mark.asyncio
async def test_an_unknown_user_cannot_record_an_approval() -> None:
    batch = _batch()
    db = _Session(batch)
    db.user = None

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.approve_batch(
            db,
            batch.id,
            MigrationApprovalRequest(scope="unknown caller", payload_hash="a" * 64),
            uuid.uuid4(),
            entity_id=ENTITY_A,
        )

    assert raised.value.error_type == "approval_required"
    assert batch.approval_approver_id is None
    assert db.commits == 0


@pytest.mark.asyncio
async def test_an_inactive_user_cannot_record_an_approval() -> None:
    batch = _batch()
    db = _Session(batch)
    db.user = SimpleNamespace(id=APPROVER, is_active=False)

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.approve_batch(
            db,
            batch.id,
            MigrationApprovalRequest(scope="inactive caller", payload_hash="a" * 64),
            APPROVER,
            entity_id=ENTITY_A,
        )

    assert raised.value.error_type == "approval_required"
    assert batch.approval_approver_id is None
    assert db.commits == 0
