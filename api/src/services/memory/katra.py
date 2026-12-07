"""Katra as a memory backend.

This is the legacy path, kept honest: it delegates to the existing
`KatraClient` so a deployment that already runs Katra (and the live one does)
behaves exactly as before. The `user_id` argument is the ledger user's uuid and
is passed through as Katra's identity on both store and recall (M18); a
per-user call without one is refused by the client instead of being written
into the shared ``accounting-agent`` identity. Direct callers that omit the
argument keep the legacy shared identity.

When `KATRA_ENABLED` is false or no URL is set, `enabled` is false and the
chat service treats it like `none`.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional


class KatraMemory:
    """Delegates to `src.services.katra_client.KatraClient`."""

    backend = "katra"

    def __init__(self) -> None:
        self._client = None

    def _get(self):
        if self._client is None:
            from src.services.katra_client import get_katra_client

            self._client = get_katra_client()
        return self._client

    @property
    def enabled(self) -> bool:
        return bool(self._get().enabled)

    async def store_conversation_event(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        user_id: Optional[uuid.UUID] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        client = self._get()
        if not client.enabled:
            return ""
        return await client.store_conversation_event(
            session_id=session_id,
            role=role,
            content=content,
            metadata=metadata,
            user_id=user_id,
        )

    async def get_recent_events(
        self,
        session_id: str,
        limit: int = 20,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[dict[str, Any]]:
        client = self._get()
        if not client.enabled:
            return []
        return await client.get_recent_events(
            session_id, limit=limit, user_id=user_id
        )
