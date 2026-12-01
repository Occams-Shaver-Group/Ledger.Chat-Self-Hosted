"""Append-only chat audit for the orchestrator (F71).

The service writes one row per user/assistant turn and keeps a SHA-256 chain
per session, so the conversation behind a draft can be read back and checked
for tampering. Recording is deliberately additive: it never changes the
transaction or the assistant's response, and a failure to record is logged by
the caller rather than allowed to break a capture.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.chat_turn import OrchestratorTurn


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _digest(
    *,
    prev_hash: Optional[str],
    session_id: str,
    role: str,
    content: str,
    payload: Any,
    transaction_id: Optional[uuid.UUID],
    created_at: datetime,
) -> str:
    material = "|".join(
        [
            prev_hash or "",
            session_id,
            role,
            content,
            _canonical(payload),
            str(transaction_id) if transaction_id else "",
            created_at.isoformat(),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


async def record_turn(
    db: AsyncSession,
    *,
    session_id: str,
    user_id: Optional[uuid.UUID],
    entity_id: Optional[uuid.UUID],
    role: str,
    content: str,
    payload: Any = None,
    transaction_id: Optional[uuid.UUID] = None,
) -> OrchestratorTurn:
    """Append one turn, linking it into its session's hash chain."""
    previous = (
        await db.execute(
            select(OrchestratorTurn)
            .where(OrchestratorTurn.session_id == session_id)
            .order_by(OrchestratorTurn.created_at.desc(), OrchestratorTurn.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    created_at = datetime.now(timezone.utc)
    prev_hash = previous.hash if previous is not None else None
    turn = OrchestratorTurn(
        session_id=session_id[:128],
        user_id=user_id,
        entity_id=entity_id,
        role=role,
        content=content,
        payload=payload,
        transaction_id=transaction_id,
        prev_hash=prev_hash,
        hash=_digest(
            prev_hash=prev_hash,
            session_id=session_id[:128],
            role=role,
            content=content,
            payload=payload,
            transaction_id=transaction_id,
            created_at=created_at,
        ),
        created_at=created_at,
    )
    db.add(turn)
    await db.commit()
    await db.refresh(turn)
    return turn


async def record_exchange(
    *,
    session_id: str,
    user_id: Optional[uuid.UUID],
    entity_id: Optional[uuid.UUID],
    message: str,
    response: Any,
    status_code: int,
    transaction_id: Optional[uuid.UUID] = None,
) -> None:
    """Record a request/response pair in its own short-lived session.

    The audit trail must not share the request session: a failed audit write
    (or a request session already in a bad state) would otherwise poison the
    response. A separate session makes the record independent, and any failure
    here is the caller's to log rather than the user's to see.
    """
    from src.config.database import get_session_factory

    async with get_session_factory()() as db:
        await record_turn(
            db,
            session_id=session_id,
            user_id=user_id,
            entity_id=entity_id,
            role="user",
            content=message,
        )
        await record_turn(
            db,
            session_id=session_id,
            user_id=user_id,
            entity_id=entity_id,
            role="assistant",
            content=_summary(response),
            payload={"status_code": status_code, "response": response},
            transaction_id=transaction_id,
        )


def _summary(body: Any) -> str:
    """A short, human-readable line for the assistant turn."""
    if not isinstance(body, dict):
        return str(body)[:2000]
    status = str(body.get("status") or body.get("type") or "response")
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    detail = (
        body.get("markdown")
        or error.get("message")
        or body.get("message")
        or ""
    )
    return f"{status}: {detail}".strip()[:2000]


async def session_turns(
    db: AsyncSession, session_id: str, *, limit: int = 500
) -> list[OrchestratorTurn]:
    """All turns of one session, oldest first."""
    rows = (
        await db.execute(
            select(OrchestratorTurn)
            .where(OrchestratorTurn.session_id == session_id)
            .order_by(OrchestratorTurn.created_at, OrchestratorTurn.id)
            .limit(limit)
        )
    ).scalars().all()
    return list(rows)


def verify_session(turns: list[OrchestratorTurn]) -> bool:
    """True when every row's hash recomputes from the row before it."""
    prev_hash: Optional[str] = None
    for turn in turns:
        expected = _digest(
            prev_hash=prev_hash,
            session_id=turn.session_id,
            role=turn.role,
            content=turn.content,
            payload=turn.payload,
            transaction_id=turn.transaction_id,
            created_at=turn.created_at,
        )
        if turn.prev_hash != prev_hash or turn.hash != expected:
            return False
        prev_hash = turn.hash
    return True
