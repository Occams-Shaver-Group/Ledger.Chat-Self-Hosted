"""AGMT as a memory backend — one store per account.

AGMT (acoustic memory) is a single-process, file-backed document store: no
Mongo, no Redis, no MinIO. Each store is a directory, so "one store per
account" is a directory decision made by whoever runs the service, not by this
client. The client only needs a base URL per account:

    AGMT_URL       e.g. http://127.0.0.1:9113        (per account)
    AGMT_TOKEN     optional; AGMT's own bearer token
    AGMT_SHARED_ID optional; leave EMPTY for per-user privacy. Setting it
                   writes every turn into that shared scope, which makes it
                   readable by every user who declares the same scope — that
                   is the right choice for a team of bookkeepers sharing one
                   business, and the wrong one for customers.

Isolation, measured on 2026-11-28 against a real AGMT: with `shared_id=""`,
`GET /api/list?identity=alice` returns the row and `?identity=bob` returns
nothing; with a shared scope set, both see it. The store directory is the
account boundary and the identity filter is the user boundary inside it.

Transport is AGMT's REST surface, verified against its source:
`POST /api/write` and `GET /api/list?collection=&identity=&limit=`. No MCP
handshake, no session.

Role: `/api/list` returns text and timestamp but not the category, so the role
is carried as a leading `[role]` marker on the text. It is visible to a human
reading the store and to AGMT's own search, and it is stripped on the way back
out. A JSON envelope would have been the other option and would have made
every stored turn start with `{"role":`.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

PREFIX = "AGMT"
#: Test seam, mirroring `llm_vault._transport`.
_transport: Optional[httpx.AsyncBaseTransport] = None

_DEFAULT_ROLE = "assistant"


def base_url() -> str:
    return (os.getenv("AGMT_URL") or "").strip().rstrip("/")


def _headers() -> dict[str, str]:
    token = (os.getenv("AGMT_TOKEN") or "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _identity(user_id: Optional[uuid.UUID]) -> Optional[str]:
    """AGMT's identity string: `user|shared+shared`."""
    if user_id is None:
        return None
    shared = (os.getenv("AGMT_SHARED_ID") or "").strip()
    if not shared:
        return str(user_id)
    return f"{user_id}|{shared}+{shared}"


def _mark(role: str, content: str) -> str:
    return f"[{role}] {content}"


def _unmark(text: str) -> tuple[str, str]:
    if text.startswith("[") and "] " in text[:40]:
        head, _, rest = text.partition("] ")
        role = head[1:].strip().lower()
        if role in {"user", "assistant", "system"}:
            return role, rest
    return _DEFAULT_ROLE, text


class AgmtMemory:
    """Conversation turns in an AGMT store (one store per account)."""

    backend = "agmt"

    @property
    def enabled(self) -> bool:
        return bool(base_url())

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = base_url() + path
        async with httpx.AsyncClient(
            timeout=15.0, transport=_transport, headers=_headers()
        ) as client:
            response = await client.request(method, url, **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(
                f"AGMT {method} {path} failed ({response.status_code}): "
                f"{response.text[:200]}"
            )
        return response.json()

    async def store_conversation_event(
        self,
        session_id: str,
        role: str,
        content: str,
        *,
        user_id: Optional[uuid.UUID] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> str:
        if not self.enabled:
            return ""
        identity = _identity(user_id)
        if identity is None:
            # M27 — a turn with no owner would be written into the collection
            # with no identity filter, which is exactly the shared scope this
            # backend's per-user mode exists to avoid.  Drop it instead.
            logger.warning(
                "AGMT write without user_id for session %r; refusing to "
                "write an unscoped turn",
                session_id,
            )
            return ""
        payload = {
            "text": _mark(role, content),
            "id": f"{session_id}:{uuid.uuid4()}",
            "collection": f"ledger-chat:{session_id}",
            "category": role,
            "user_id": str(user_id),
            "shared_id": (os.getenv("AGMT_SHARED_ID") or "").strip(),
        }
        data = await self._request("POST", "/api/write", json=payload)
        return str(data.get("id") or data.get("document_id") or "")

    async def get_recent_events(
        self,
        session_id: str,
        limit: int = 20,
        *,
        user_id: Optional[uuid.UUID] = None,
    ) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        identity = _identity(user_id)
        if identity is None:
            # M27 — the identity filter is the user boundary inside the store.
            # Without it `/api/list` returns the whole collection, so the read
            # fails closed rather than widening to every user.
            logger.warning(
                "AGMT read without user_id for session %r; returning no "
                "events instead of the whole collection",
                session_id,
            )
            return []
        params: dict[str, Any] = {
            "limit": max(1, min(limit, 200)),
            "collection": f"ledger-chat:{session_id}",
            "identity": identity,
        }
        data = await self._request("GET", "/api/list", params=params)

        items = data.get("items") if isinstance(data, dict) else data
        events: list[dict[str, Any]] = []
        for item in items or []:
            text = item.get("text", "")
            role, content = _unmark(text)
            ts = item.get("ts")
            events.append(
                {
                    "id": item.get("id"),
                    "role": role,
                    "content": content,
                    "tags": [role],
                    "created_at": (
                        datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
                        if isinstance(ts, (int, float))
                        else None
                    ),
                }
            )
        # AGMT lists newest first; callers append oldest first.
        events.reverse()
        return events
