"""Contract F1 — the entity-scoped ``migration_mode`` switch.

Covers the model default, the switch service (enable/disable/idempotency/404),
the ``_enforce_approval`` bypass (only when the entity's flag is true and the
transaction is entity-scoped), the auto-disable on a successful migration
batch commit, and the absence of the flag from entity create/update schemas.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa

from src.models.account import Account
from src.models.entity import Entity
from src.models.migration import MigrationBatch
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
)
from src.services.migration_mode_service import (
    MigrationModeError,
    MigrationModeService,
)
from src.services.orchestrator import (
    CounterpartyRequiredError,
    _enforce_approval,
)
from src.validators.entity import (
    EntityCreate,
    EntityResponse,
    EntityUpdate,
)
from src.validators.migration import (
    ApprovalInput,
    CutoverPostingInput,
    MigrationCommitRequest,
    OpeningTBInput,
)

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
ENTITY_ID = uuid.uuid4()
ACTOR_ID = uuid.uuid4()
T0 = date(2026, 6, 30)


class _Result:
    def __init__(self, value=None) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return [self._value] if self._value is not None else []


class _ModeSession:
    """Enough of a session for MigrationModeService and commit_batch."""

    def __init__(self, entity=None, *, batch=None, clearing=None) -> None:
        self.entity = entity
        self.batch = batch
        self.clearing = clearing
        self.gets: list[tuple] = []
        self.commits = 0
        self.rollbacks = 0
        self.flushes = 0
        self.refreshed: list = []
        self.flag_at_commit: list[bool] = []

    async def get(self, model, ident, **kwargs):
        self.gets.append((model, ident))
        if model is Entity:
            if self.entity is not None and getattr(self.entity, "id", ident) == ident:
                return self.entity
            return None
        if model is MigrationBatch:
            return self.batch if self.batch is not None and self.batch.id == ident else None
        if model is Account:
            return self.clearing
        return None

    async def execute(self, statement):
        return _Result(self.batch)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1
        if self.entity is not None:
            self.flag_at_commit.append(bool(self.entity.migration_mode))

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def refresh(self, obj) -> None:
        self.refreshed.append(obj)


def _entity(*, mode=False, active=True):
    return SimpleNamespace(
        id=ENTITY_ID,
        is_active=active,
        migration_mode=mode,
    )


# ---------------------------------------------------------------------------
# Model / schema defaults
# ---------------------------------------------------------------------------


def test_migration_mode_defaults_false_on_the_model_and_response() -> None:
    column = Entity.__table__.c.migration_mode
    assert column.nullable is False
    assert isinstance(column.type, sa.Boolean)
    assert column.default is not None
    assert column.default.arg is False
    assert str(column.server_default.arg) == "false"
    assert "Cutover mode" in (column.comment or "")

    response = EntityResponse(
        id=ENTITY_ID,
        name="Test Co",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency="GBP",
        ledger_name="entity-test",
        created_by=ACTOR_ID,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    assert response.migration_mode is False

    enabled = EntityResponse(
        id=ENTITY_ID,
        name="Test Co",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency="GBP",
        ledger_name="entity-test",
        created_by=ACTOR_ID,
        is_active=True,
        migration_mode=True,
        created_at=NOW,
        updated_at=NOW,
    )
    assert enabled.migration_mode is True


def test_entity_create_and_update_do_not_accept_migration_mode() -> None:
    assert "migration_mode" not in EntityCreate.model_fields
    assert "migration_mode" not in EntityUpdate.model_fields


# ---------------------------------------------------------------------------
# MigrationModeService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_mode_enables_disables_and_is_idempotent(caplog) -> None:
    entity = _entity(mode=False)
    db = _ModeSession(entity)

    with caplog.at_level(logging.INFO):
        returned, changed = await MigrationModeService.set_mode(
            db,
            ENTITY_ID,
            True,
            actor_id=ACTOR_ID,
            reason="cutover week",
        )
    assert returned is entity
    assert changed is True
    assert entity.migration_mode is True
    assert db.commits == 1
    assert db.refreshed == [entity]

    logged = caplog.records[-1].getMessage()
    assert str(ENTITY_ID) in logged
    assert str(ACTOR_ID) in logged
    assert "cutover week" in logged

    # Requesting the current state changes nothing and writes nothing.
    again, changed_again = await MigrationModeService.set_mode(
        db, ENTITY_ID, True, actor_id=ACTOR_ID
    )
    assert again is entity
    assert changed_again is False
    assert db.commits == 1
    assert len(db.refreshed) == 1
    assert entity.migration_mode is True

    disabled, changed_off = await MigrationModeService.set_mode(
        db, ENTITY_ID, False, actor_id=ACTOR_ID, reason="done"
    )
    assert disabled is entity
    assert changed_off is True
    assert entity.migration_mode is False
    assert db.commits == 2

    # Already false from the start: no-op.
    db2 = _ModeSession(_entity(mode=False))
    _, changed_noop = await MigrationModeService.set_mode(db2, ENTITY_ID, False)
    assert changed_noop is False
    assert db2.commits == 0


@pytest.mark.asyncio
async def test_set_mode_404s_for_unknown_and_inactive_entities() -> None:
    missing_db = _ModeSession(None)
    with pytest.raises(MigrationModeError) as exc:
        await MigrationModeService.set_mode(missing_db, ENTITY_ID, True)
    assert exc.value.status_code == 404
    assert exc.value.error_type == "entity_not_found"
    assert missing_db.commits == 0

    inactive_db = _ModeSession(_entity(active=False))
    with pytest.raises(MigrationModeError) as exc:
        await MigrationModeService.set_mode(inactive_db, ENTITY_ID, True)
    assert exc.value.status_code == 404
    assert exc.value.error_type == "entity_not_found"
    assert inactive_db.commits == 0

    with pytest.raises(MigrationModeError) as exc:
        await MigrationModeService.get_mode(missing_db, ENTITY_ID)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_get_mode_reads_the_flag() -> None:
    entity = _entity(mode=True)
    db = _ModeSession(entity)
    returned, enabled = await MigrationModeService.get_mode(db, ENTITY_ID)
    assert returned is entity
    assert enabled is True
    assert db.commits == 0


# ---------------------------------------------------------------------------
# _enforce_approval bypass
# ---------------------------------------------------------------------------


def _account_result():
    result = MagicMock()
    result.all.return_value = [(uuid.uuid4(),)]
    return result


def _gated_transaction(*, entity_id=ENTITY_ID):
    return SimpleNamespace(
        id=uuid.uuid4(),
        entity_id=entity_id,
        counterparty_required=True,
        contact_id=None,
        document_reference=None,
        total_amount=10_000_000,
        exchange_rate_e8=None,
    )


@pytest.mark.asyncio
async def test_enforce_approval_bypasses_when_entity_migration_mode_is_true() -> None:
    entity = SimpleNamespace(id=ENTITY_ID, migration_mode=True)
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)
    tx = _gated_transaction()

    # No patch of the gates: if any gate ran it would query the DB or raise.
    await _enforce_approval(db, tx, uuid.uuid4())
    db.get.assert_awaited_once()
    assert db.get.await_args.args == (Entity, ENTITY_ID)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_enforce_approval_still_gates_when_migration_mode_is_false() -> None:
    entity = SimpleNamespace(id=ENTITY_ID, migration_mode=False)
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)
    db.execute = AsyncMock(return_value=_account_result())
    tx = _gated_transaction()

    with patch(
        "src.services.orchestrator._suggest_counterparty",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(CounterpartyRequiredError):
            await _enforce_approval(db, tx, uuid.uuid4())
    db.get.assert_awaited_once()
    assert db.get.await_args.args == (Entity, ENTITY_ID)
    db.execute.assert_awaited()


@pytest.mark.asyncio
async def test_enforce_approval_never_bypasses_for_unscoped_transactions() -> None:
    entity = SimpleNamespace(id=ENTITY_ID, migration_mode=True)
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)
    db.execute = AsyncMock(return_value=_account_result())
    tx = _gated_transaction(entity_id=None)

    with patch(
        "src.services.orchestrator._suggest_counterparty",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(CounterpartyRequiredError):
            await _enforce_approval(db, tx, uuid.uuid4())
    # No entity lookup happened for an unscoped row.
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_enforce_approval_falls_through_when_entity_lookup_fails() -> None:
    db = AsyncMock()
    db.get = AsyncMock(side_effect=RuntimeError("db blip"))
    db.execute = AsyncMock(return_value=_account_result())
    tx = _gated_transaction()

    with patch(
        "src.services.orchestrator._suggest_counterparty",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(CounterpartyRequiredError):
            await _enforce_approval(db, tx, uuid.uuid4())
    db.execute.assert_awaited()

    db2 = AsyncMock()
    db2.get = AsyncMock(return_value=None)
    db2.execute = AsyncMock(return_value=_account_result())
    with patch(
        "src.services.orchestrator._suggest_counterparty",
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(CounterpartyRequiredError):
            await _enforce_approval(db2, _gated_transaction(), uuid.uuid4())


# ---------------------------------------------------------------------------
# commit_batch auto-disable
# ---------------------------------------------------------------------------


def _batch() -> MigrationBatch:
    return MigrationBatch(
        id=uuid.uuid4(),
        entity_id=ENTITY_ID,
        status="staged",
        source_platform="xero",
        cutover_date=T0,
        currency="GBP",
        freeze_proof_hash="b" * 64,
        clearing_account_id=uuid.uuid4(),
    )


def _signed_payload(batch: MigrationBatch) -> MigrationCommitRequest:
    payload = MigrationCommitRequest(
        opening_tb=OpeningTBInput(
            description="Opening TB",
            effective_date=T0,
            postings=[
                CutoverPostingInput(account_code="1200", debit_amount=100),
                CutoverPostingInput(account_code="3000", credit_amount=100),
            ],
        ),
        opening_items=[],
        schedules=[],
        approval=ApprovalInput(
            name="A. Approver",
            scope="entity + cutover",
            hash="0" * 64,
        ),
        freeze_proof_hash="b" * 64,
    )
    payload.approval.hash = MigrationBatchService.approval_digest(
        batch, payload
    )
    batch.approval_payload_hash = MigrationBatchService.payload_digest(
        batch, payload
    )
    return payload


@pytest.mark.asyncio
async def test_successful_commit_auto_disables_migration_mode_in_the_same_commit() -> None:
    batch = _batch()
    entity = SimpleNamespace(id=ENTITY_ID, migration_mode=True)
    clearing = SimpleNamespace(is_active=True)
    db = _ModeSession(entity, batch=batch, clearing=clearing)
    payload = _signed_payload(batch)

    with (
        patch.object(
            MigrationBatchService, "_preflight", new=AsyncMock()
        ),
        patch.object(
            MigrationBatchService, "_post_opening_tb", new=AsyncMock()
        ),
        patch.object(
            MigrationBatchService, "_mirror_batch", new=AsyncMock()
        ),
        patch.object(
            MigrationBatchService,
            "_result",
            new=AsyncMock(return_value=SimpleNamespace(status="posted")),
        ),
        patch(
            "src.services.migration_batch_service.MigrationVerifyService.verify",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    ok=True,
                    variance=0,
                    ar_parity=0,
                    ap_parity=0,
                    clearing_balance=0,
                    bank_identity=0,
                )
            ),
        ),
    ):
        result = await MigrationBatchService.commit_batch(
            db, batch.id, payload, user_id=None
        )

    assert result.status == "posted"
    assert batch.status == "posted"
    assert entity.migration_mode is False
    # The flag was already false when the single commit was issued.
    assert db.flag_at_commit == [False]
    assert db.commits == 1
    assert clearing.is_active is False


@pytest.mark.asyncio
async def test_failed_commit_leaves_migration_mode_unchanged() -> None:
    batch = _batch()
    entity = SimpleNamespace(id=ENTITY_ID, migration_mode=True)
    clearing = SimpleNamespace(is_active=True)
    db = _ModeSession(entity, batch=batch, clearing=clearing)
    payload = _signed_payload(batch)

    with (
        patch.object(MigrationBatchService, "_preflight", new=AsyncMock()),
        patch.object(
            MigrationBatchService,
            "_post_opening_tb",
            new=AsyncMock(
                side_effect=MigrationBatchError("nope", "posting failed")
            ),
        ),
    ):
        with pytest.raises(MigrationBatchError):
            await MigrationBatchService.commit_batch(
                db, batch.id, payload, user_id=None
            )

    assert entity.migration_mode is True
    assert batch.status == "failed"
    assert db.rollbacks == 1
    assert db.commits == 1  # only the failed-status mark
    assert db.flag_at_commit == [True]
