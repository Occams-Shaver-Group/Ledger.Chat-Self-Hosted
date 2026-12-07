"""Postgres-backed chat memory — the free-tier default.

Why this exists: Katra is four services (Mongo, Redis, MinIO, the server) and
AGMT is a 350 MB process, while the application already runs a database that
is backed up, monitored and tenanted. Conversation memory needs two
operations; the database that holds the ledger can hold them.

Scope: every row carries `user_id`, and reads filter on it when it is known.
A session id alone is not an authorisation — two customers may both have a
session called `default`. A read with no `user_id` is NOT unscoped: it only
sees ownerless rows, so a future caller that forgets the argument cannot read
another user's turns (M24).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, AsyncIterator, Optional

from src.services.memory.base import NullMemory

logger = logging.getLogger(__name__)


async def _open_session() -> AsyncIterator[Any]:
    """Yield one database session from the pool."""
    from src.config.database import get_db

    async for db in get_db():
        yield db
        return


class PostgresMemory:
    """Conversation turns in `chat_memory_turns`."""

    backend = "postgres"
    enabled = True

    async def store_conversation_event(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        user_id: Optional[uuid.UUID] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        from src.models.chat_memory import ChatMemoryTurn

        async for db in _open_session():
            turn = ChatMemoryTurn(
                session_id=session_id,
                role=role,
                content=content,
                user_id=user_id,
            )
            db.add(turn)
            await db.commit()
            await db.refresh(turn)  # the id is a server default
            return str(turn.id)
        return ""

    async def get_recent_events(
        self,
        session_id: str,
        limit: int = 20,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[dict[str, Any]]:
        from sqlalchemy import select

        from src.models.chat_memory import ChatMemoryTurn

        stmt = select(ChatMemoryTurn).where(
            ChatMemoryTurn.session_id == session_id
        )
        if user_id is not None:
            stmt = stmt.where(ChatMemoryTurn.user_id == user_id)
        else:
            # M24 — fail closed.  A missing user_id must never widen the read
            # to every user's rows for that session id; it can only see turns
            # that were themselves stored without an owner.
            logger.warning(
                "Postgres memory read without user_id for session %r; "
                "scoping to ownerless rows",
                session_id,
            )
            stmt = stmt.where(ChatMemoryTurn.user_id.is_(None))
        stmt = stmt.order_by(ChatMemoryTurn.created_at.desc()).limit(limit)

        rows: list[Any] = []
        async for db in _open_session():
            result = await db.execute(stmt)
            rows = list(result.scalars().all())
            break

        # Oldest first: the caller appends them to a prompt.
        return [
            {
                "id": str(row.id),
                "role": row.role,
                "content": row.content,
                "tags": [row.role],
                "created_at": (
                    row.created_at.isoformat()
                    if row.created_at is not None
                    else None
                ),
            }
            for row in reversed(rows)
        ]


class PostgresMemoryUnavailable(NullMemory):
    """A Postgres backend whose database cannot be reached.

    Reads return empty and writes are dropped, exactly like the Katra client
    does when its server is down: memory is an enhancement, never a reason a
    chat turn fails.
    """

    backend = "postgres-unavailable"
    enabled = False
