"""Durable outbox for the Formance mirror (review finding 17).

The transaction is committed to Postgres first; the mirror is best-effort.
Before this service existed a failed mirror was logged and dropped, so the
ledger silently diverged and the transaction could never be re-posted
(it is no longer a draft).

Now a failed mirror is *recorded*: the exact ``create_transaction``
payload is written to ``ledger_outbox`` (one row per transaction, so a
second failure updates rather than duplicates), and a replay drains the
pending rows with exponential backoff. Replay is idempotent on the
Formance side for our purposes because the payload carries the journal
reference and the ``transaction_id`` metadata — a duplicate delivery
would be visible, not silent, and the row is marked ``sent`` on the first
accepted delivery.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.ledger_outbox import LedgerOutbox
from src.models.transaction import Transaction
from src.services.formance_client import formance_client

logger = logging.getLogger(__name__)

__all__ = ["LedgerOutboxService"]


class LedgerOutboxService:
    """Enqueue failed mirrors and replay them with backoff."""

    #: Give up after this many delivery attempts (status becomes 'failed').
    MAX_ATTEMPTS = 10
    #: First backoff step; doubles per attempt, capped at one hour.
    BASE_BACKOFF_SECONDS = 60
    MAX_BACKOFF_SECONDS = 3600
    #: How much of an error string is kept on the row.
    MAX_ERROR_CHARS = 2000

    @staticmethod
    def backoff_seconds(attempts: int) -> int:
        """Seconds to wait after ``attempts`` failed deliveries."""
        step = LedgerOutboxService.BASE_BACKOFF_SECONDS * (
            2 ** max(attempts - 1, 0)
        )
        return min(step, LedgerOutboxService.MAX_BACKOFF_SECONDS)

    @staticmethod
    def is_retryable(error: BaseException) -> bool:
        """Whether another delivery attempt could ever succeed.

        A 4xx (other than 429) is terminal: Formance has judged the
        request itself — a duplicate reference, an unbalanced transaction,
        a malformed payload. Retrying it ten times only hides a mirror
        that needs a human. Server errors, rate limits and transport
        failures are transient and are retried with backoff.
        """
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            return status == 429 or status >= 500
        return True

    @staticmethod
    async def enqueue(
        db: AsyncSession,
        *,
        transaction: Transaction,
        ledger: str,
        payload: dict[str, Any],
        error: BaseException | str,
    ) -> LedgerOutbox:
        """Record (or refresh) the mirror request for ``transaction``.

        Idempotent per transaction: a second failure rewrites the payload
        and returns the same row rather than appending a duplicate.
        """
        message = str(error)[: LedgerOutboxService.MAX_ERROR_CHARS]
        result = await db.execute(
            select(LedgerOutbox).where(
                LedgerOutbox.transaction_id == transaction.id
            )
        )
        row = result.scalar_one_or_none()
        if row is None:
            row = LedgerOutbox(
                transaction_id=transaction.id,
                ledger=ledger,
                reference=payload.get("reference"),
                payload=payload,
                status="pending",
                attempts=0,
                last_error=message,
            )
            db.add(row)
        else:
            row.ledger = ledger
            row.reference = payload.get("reference")
            row.payload = payload
            row.status = "pending"
            row.next_attempt_at = None
            row.last_error = message
        await db.commit()
        await db.refresh(row)
        return row

    @staticmethod
    async def replay_pending(
        db: AsyncSession,
        *,
        limit: int = 50,
        now: Optional[datetime] = None,
    ) -> dict[str, int]:
        """Try to deliver every due ``pending`` row.

        Returns counts of ``sent``, ``retried`` (still pending, backed
        off) and ``failed`` (attempts exhausted). A row is only retried
        once its ``next_attempt_at`` has passed, so a tight loop cannot
        hammer a down ledger.
        """
        moment = now or datetime.now(timezone.utc)
        result = await db.execute(
            select(LedgerOutbox)
            .where(LedgerOutbox.status == "pending")
            .where(
                or_(
                    LedgerOutbox.next_attempt_at.is_(None),
                    LedgerOutbox.next_attempt_at <= moment,
                )
            )
            .order_by(LedgerOutbox.created_at)
            .limit(limit)
        )
        rows = list(result.scalars().all())

        sent = retried = failed = 0
        for row in rows:
            row.attempts = (row.attempts or 0) + 1
            try:
                await formance_client.create_transaction(**row.payload)
            except Exception as exc:  # noqa: BLE001 — recorded on the row
                row.last_error = str(exc)[: LedgerOutboxService.MAX_ERROR_CHARS]
                if not LedgerOutboxService.is_retryable(exc):
                    row.status = "failed"
                    failed += 1
                elif row.attempts >= LedgerOutboxService.MAX_ATTEMPTS:
                    row.status = "failed"
                    failed += 1
                else:
                    row.next_attempt_at = moment + timedelta(
                        seconds=LedgerOutboxService.backoff_seconds(row.attempts)
                    )
                    retried += 1
            else:
                row.status = "sent"
                row.sent_at = moment
                row.next_attempt_at = None
                row.last_error = None
                sent += 1
        if rows:
            await db.commit()
        return {"sent": sent, "retried": retried, "failed": failed}

    @staticmethod
    async def list_entries(
        db: AsyncSession,
        *,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[LedgerOutbox], int]:
        """List outbox rows (newest first) for the admin view."""
        from sqlalchemy import func

        stmt = select(LedgerOutbox)
        count_stmt = select(func.count()).select_from(LedgerOutbox)
        if status:
            stmt = stmt.where(LedgerOutbox.status == status)
            count_stmt = count_stmt.where(LedgerOutbox.status == status)
        stmt = stmt.order_by(LedgerOutbox.created_at.desc()).limit(limit).offset(
            offset
        )
        rows = list((await db.execute(stmt)).scalars().all())
        total = (await db.execute(count_stmt)).scalar_one()
        return rows, int(total)

    @staticmethod
    async def replay_pending_safely(limit: int = 50) -> dict[str, int]:
        """Best-effort replay in a fresh session; never raises.

        Used on startup: a down ledger or a missing database must not stop
        the API from booting, it just leaves the rows pending.
        """
        from src.config.database import get_session_factory

        empty = {"sent": 0, "retried": 0, "failed": 0}
        try:
            factory = get_session_factory()
            async with factory() as db:
                result = await LedgerOutboxService.replay_pending(db, limit=limit)
        except Exception as exc:  # noqa: BLE001 — startup must not fail
            logger.warning("Ledger outbox replay skipped: %s", exc)
            return empty
        if result["sent"] or result["failed"]:
            logger.info("Ledger outbox replay: %s", result)
        return result
