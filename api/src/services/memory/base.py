"""The chat-memory seam.

`chat_service` needs exactly two things from durable memory: append a turn and
read a session's recent turns. Everything else — which product stores it, where
it lives, how it is sharded — is an implementation choice, and the whole point
of this module is that the choice is reversible.

Backends:

    none      no durable memory (Redis TTL only) — what compose ships by default
    postgres  the application database, scoped by user_id (free-tier default)
    katra     the existing Katra MCP client, kept so the live deployment and
              anyone already running Katra keep working unchanged

`agmt` is deliberately absent: its per-account store work is a separate
tranche, and a backend that silently does nothing would be worse than one that
says it is not there yet. Requesting it raises with a message naming the
alternatives.

The interface is small on purpose. Adding a field to it means every backend
must implement it; the sharding decision (one store per account versus one
shared store) must remain a property of the backend, not of the chat code.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional, Protocol, runtime_checkable


@runtime_checkable
class MemoryBackend(Protocol):
    """What `chat_service` is allowed to assume about memory."""

    backend: str
    enabled: bool

    async def store_conversation_event(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        user_id: Optional[uuid.UUID] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        """Persist one turn. Returns an id, or "" when nothing was stored."""

    async def get_recent_events(
        self,
        session_id: str,
        limit: int = 20,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[dict[str, Any]]:
        """Recent turns, oldest first. Empty when there is nothing to read."""


class NullMemory:
    """No durable memory. The session lives in Redis and nowhere else."""

    backend = "none"
    enabled = False

    async def store_conversation_event(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        user_id: Optional[uuid.UUID] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        return ""

    async def get_recent_events(
        self,
        session_id: str,
        limit: int = 20,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[dict[str, Any]]:
        return []
