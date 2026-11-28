"""Unit tests for the Formance mirror outbox (review finding 17).

A failed mirror must be RECORDED, not dropped: the outbox keeps the exact
create payload, retries with backoff, gives up loudly after MAX_ATTEMPTS,
and never turns a booked transaction into an error response.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.models.ledger_outbox import LedgerOutbox
from src.services.ledger_outbox import LedgerOutboxService
from src.services.transaction_service import TransactionService

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


def _row(**overrides) -> LedgerOutbox:
    """A pending outbox row (transient ORM instance, like the DB would load)."""
    defaults = {
        "id": uuid.uuid4(),
        "transaction_id": uuid.uuid4(),
        "ledger": "main",
        "reference": "JE-2026-0001",
        "payload": {
            "ledger": "main",
            "postings": [{"source": "2000", "destination": "4000", "amount": "10.00"}],
            "reference": "JE-2026-0001",
            "timestamp": None,
            "metadata": {"transaction_id": "t-1"},
        },
        "status": "pending",
        "attempts": 0,
        "last_error": None,
        "next_attempt_at": None,
        "sent_at": None,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(overrides)
    return LedgerOutbox(**defaults)


def _result(rows) -> MagicMock:
    m = MagicMock()
    m.scalars.return_value.all.return_value = list(rows)
    m.scalar_one_or_none.return_value = rows[0] if rows else None
    m.scalar_one.return_value = len(rows)
    return m


def _db(rows=None) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    async def refresh(obj) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = NOW

    db.refresh = refresh
    db.execute = AsyncMock(return_value=_result(rows or []))
    return db


def _tx() -> MagicMock:
    tx = MagicMock()
    tx.id = uuid.uuid4()
    tx.reference = "JE-2026-0001"
    return tx


# ---------------------------------------------------------------------------
# Backoff
# ---------------------------------------------------------------------------


def test_backoff_doubles_from_one_minute_and_caps_at_an_hour() -> None:
    assert LedgerOutboxService.backoff_seconds(1) == 60
    assert LedgerOutboxService.backoff_seconds(2) == 120
    assert LedgerOutboxService.backoff_seconds(3) == 240
    assert LedgerOutboxService.backoff_seconds(7) == 3600  # 64 min -> cap
    assert LedgerOutboxService.backoff_seconds(10) == 3600


# ---------------------------------------------------------------------------
# enqueue
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enqueue_creates_a_pending_row_with_the_exact_payload() -> None:
    db = _db(rows=[])
    tx = _tx()
    payload = _row().payload

    row = await LedgerOutboxService.enqueue(
        db, transaction=tx, ledger="main", payload=payload, error="boom"
    )

    created = db.add.call_args[0][0]
    assert created.transaction_id == tx.id
    assert created.ledger == "main"
    assert created.reference == "JE-2026-0001"
    assert created.payload == payload
    assert created.status == "pending"
    assert created.attempts == 0
    assert created.last_error == "boom"
    assert row is created


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_per_transaction() -> None:
    """A second failure rewrites the same row instead of appending."""
    existing = _row(status="failed", attempts=3, last_error="old")
    db = _db(rows=[existing])

    row = await LedgerOutboxService.enqueue(
        db, transaction=_tx(), ledger="main", payload=existing.payload,
        error="new error",
    )

    assert row is existing
    db.add.assert_not_called()
    assert existing.status == "pending"
    assert existing.next_attempt_at is None
    assert existing.last_error == "new error"


@pytest.mark.asyncio
async def test_enqueue_truncates_a_huge_error() -> None:
    db = _db(rows=[])
    await LedgerOutboxService.enqueue(
        db, transaction=_tx(), ledger="main", payload=_row().payload,
        error="x" * 5000,
    )
    created = db.add.call_args[0][0]
    assert len(created.last_error) == LedgerOutboxService.MAX_ERROR_CHARS


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replay_marks_a_delivered_row_sent() -> None:
    row = _row()
    db = _db(rows=[row])

    with patch(
        "src.services.ledger_outbox.formance_client.create_transaction",
        AsyncMock(return_value={"txid": 7}),
    ) as create:
        result = await LedgerOutboxService.replay_pending(db, now=NOW)

    assert result == {"sent": 1, "retried": 0, "failed": 0}
    assert row.status == "sent"
    assert row.attempts == 1
    assert row.sent_at == NOW
    assert row.last_error is None
    assert create.await_args.kwargs["ledger"] == "main"
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_replay_backs_off_a_failed_row() -> None:
    row = _row()
    db = _db(rows=[row])
    error = httpx.ConnectError("ledger down")

    with patch(
        "src.services.ledger_outbox.formance_client.create_transaction",
        AsyncMock(side_effect=error),
    ):
        result = await LedgerOutboxService.replay_pending(db, now=NOW)

    assert result == {"sent": 0, "retried": 1, "failed": 0}
    assert row.status == "pending"
    assert row.attempts == 1
    assert row.next_attempt_at == NOW + timedelta(seconds=60)
    assert "ledger down" in row.last_error


def _status_error(code: int) -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"Server returned {code}",
        request=httpx.Request("POST", "http://formance:3068/main/transactions"),
        response=httpx.Response(code),
    )


def test_is_retryable_classifies_client_and_server_errors() -> None:
    assert LedgerOutboxService.is_retryable(httpx.ConnectError("down")) is True
    assert LedgerOutboxService.is_retryable(_status_error(500)) is True
    assert LedgerOutboxService.is_retryable(_status_error(503)) is True
    assert LedgerOutboxService.is_retryable(_status_error(429)) is True
    # A judged request: duplicate reference, unbalanced, malformed.
    assert LedgerOutboxService.is_retryable(_status_error(409)) is False
    assert LedgerOutboxService.is_retryable(_status_error(400)) is False
    assert LedgerOutboxService.is_retryable(_status_error(422)) is False


@pytest.mark.asyncio
async def test_replay_fails_a_terminal_client_error_immediately() -> None:
    """A 409 is Formance judging the payload — retrying it is pointless."""
    row = _row()
    db = _db(rows=[row])

    with patch(
        "src.services.ledger_outbox.formance_client.create_transaction",
        AsyncMock(side_effect=_status_error(409)),
    ):
        result = await LedgerOutboxService.replay_pending(db, now=NOW)

    assert result == {"sent": 0, "retried": 0, "failed": 1}
    assert row.status == "failed"
    assert row.attempts == 1
    assert row.next_attempt_at is None


@pytest.mark.asyncio
async def test_replay_retries_a_server_error() -> None:
    row = _row()
    db = _db(rows=[row])

    with patch(
        "src.services.ledger_outbox.formance_client.create_transaction",
        AsyncMock(side_effect=_status_error(503)),
    ):
        result = await LedgerOutboxService.replay_pending(db, now=NOW)

    assert result == {"sent": 0, "retried": 1, "failed": 0}
    assert row.status == "pending"
    assert row.next_attempt_at == NOW + timedelta(seconds=60)


@pytest.mark.asyncio
async def test_replay_gives_up_after_max_attempts() -> None:
    row = _row(attempts=LedgerOutboxService.MAX_ATTEMPTS - 1)
    db = _db(rows=[row])

    with patch(
        "src.services.ledger_outbox.formance_client.create_transaction",
        AsyncMock(side_effect=httpx.ConnectError("still down")),
    ):
        result = await LedgerOutboxService.replay_pending(db, now=NOW)

    assert result == {"sent": 0, "retried": 0, "failed": 1}
    assert row.status == "failed"
    assert row.attempts == LedgerOutboxService.MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_replay_does_nothing_when_no_row_is_due() -> None:
    db = _db(rows=[])
    with patch(
        "src.services.ledger_outbox.formance_client.create_transaction",
        AsyncMock(),
    ) as create:
        result = await LedgerOutboxService.replay_pending(db, now=NOW)

    assert result == {"sent": 0, "retried": 0, "failed": 0}
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_replay_pending_safely_swallows_a_broken_database() -> None:
    """Startup must never fail because the outbox cannot be drained."""
    with patch(
        "src.config.database.get_session_factory",
        side_effect=RuntimeError("no DATABASE_URL"),
    ):
        result = await LedgerOutboxService.replay_pending_safely()
    assert result == {"sent": 0, "retried": 0, "failed": 0}


# ---------------------------------------------------------------------------
# _post_to_formance wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_mirror_is_queued_with_the_mirror_payload(monkeypatch) -> None:
    """The exact payload that failed is what the replay will re-send."""
    from tests.unit.test_formance_mirroring import (
        accounts_result,
        make_account,
        make_transaction,
        orm_posting,
    )

    dr = make_account("4000")
    cr = make_account("2000")
    tx = make_transaction(
        [dr, cr], [orm_posting(dr, debit=10000), orm_posting(cr, credit=10000)]
    )

    db = AsyncMock()
    db.execute = AsyncMock(return_value=accounts_result(dr, cr))

    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    with (
        patch(
            "src.services.transaction_service.formance_client.create_transaction",
            AsyncMock(side_effect=httpx.ConnectError("down")),
        ),
        patch(
            "src.services.ledger_outbox.LedgerOutboxService.enqueue",
            new_callable=AsyncMock,
        ) as enqueue,
    ):
        result = await TransactionService._post_to_formance(db, tx, ledger="entity-x")

    assert result is None
    enqueue.assert_awaited_once()
    kwargs = enqueue.await_args.kwargs
    assert kwargs["ledger"] == "entity-x"
    assert kwargs["payload"]["reference"] == "JE-2026-0042"
    assert kwargs["payload"]["metadata"]["transaction_id"] == str(tx.id)
    assert kwargs["payload"]["postings"]


@pytest.mark.asyncio
async def test_a_broken_outbox_does_not_fail_the_posting(monkeypatch) -> None:
    """The transaction is already booked; the mirror stays best-effort."""
    from tests.unit.test_formance_mirroring import (
        accounts_result,
        make_account,
        make_transaction,
        orm_posting,
    )

    dr = make_account("4000")
    cr = make_account("2000")
    tx = make_transaction(
        [dr, cr], [orm_posting(dr, debit=10000), orm_posting(cr, credit=10000)]
    )

    db = AsyncMock()
    db.execute = AsyncMock(return_value=accounts_result(dr, cr))

    monkeypatch.setenv("FORNANCE_LEDGER_URL", "http://formance:3068")
    with (
        patch(
            "src.services.transaction_service.formance_client.create_transaction",
            AsyncMock(side_effect=httpx.ConnectError("down")),
        ),
        patch(
            "src.services.ledger_outbox.LedgerOutboxService.enqueue",
            new_callable=AsyncMock,
            side_effect=RuntimeError("outbox table missing"),
        ),
    ):
        result = await TransactionService._post_to_formance(db, tx)

    assert result is None  # no exception escaped
