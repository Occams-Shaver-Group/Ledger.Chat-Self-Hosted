"""The chat-memory seam: one interface, several stores (MEMORY_BACKEND).

The point of these tests is not that Postgres works — it is that the *choice*
is a deployment decision. `chat_service` knows two operations; which product
answers them must not leak into it.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.memory import (
    NullMemory,
    UnknownMemoryBackend,
    get_memory_backend,
    reset_memory_backends,
)
from src.services.memory.katra import KatraMemory
from src.services.memory.postgres import PostgresMemory

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_memory_backends()
    yield
    reset_memory_backends()


# ---------------------------------------------------------------------------
# selection
# ---------------------------------------------------------------------------

def test_postgres_is_the_default(monkeypatch) -> None:
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    assert isinstance(get_memory_backend(), PostgresMemory)


def test_each_name_builds_its_backend(monkeypatch) -> None:
    assert get_memory_backend("none").backend == "none"
    assert get_memory_backend("postgres").backend == "postgres"
    assert get_memory_backend("katra").backend == "katra"


def test_instances_are_cached_per_name() -> None:
    assert get_memory_backend("none") is get_memory_backend("none")


def test_unknown_backend_is_refused_by_name() -> None:
    with pytest.raises(UnknownMemoryBackend, match="redis"):
        get_memory_backend("redis")


def test_agmt_is_selectable() -> None:
    assert get_memory_backend("agmt").backend == "agmt"


# ---------------------------------------------------------------------------
# postgres backend
# ---------------------------------------------------------------------------

def _fake_session(rows=None):
    session = AsyncMock()

    def _add(obj):
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    session.add = MagicMock(side_effect=_add)
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(rows or [])
    session.execute = AsyncMock(return_value=result)
    return session


async def _yield(session):
    yield session


@pytest.mark.asyncio
async def test_postgres_write_commits_and_returns_an_id() -> None:
    session = _fake_session()
    user_id = uuid.uuid4()
    with patch(
        "src.services.memory.postgres._open_session",
        lambda: _yield(session),
    ):
        turn_id = await PostgresMemory().store_conversation_event(
            "s-1", "user", "hello", user_id=user_id
        )

    turn = session.add.call_args.args[0]
    assert turn.session_id == "s-1"
    assert turn.role == "user"
    assert turn.user_id == user_id
    session.commit.assert_awaited_once()
    session.refresh.assert_awaited_once()
    assert len(turn_id) == 36  # a uuid string, not "None"


@pytest.mark.asyncio
async def test_postgres_reads_oldest_first() -> None:
    rows = [
        SimpleNamespace(
            id=uuid.uuid4(), role="assistant", content="second", created_at=NOW
        ),
        SimpleNamespace(
            id=uuid.uuid4(), role="user", content="first", created_at=NOW
        ),
    ]
    session = _fake_session(rows)
    with patch(
        "src.services.memory.postgres._open_session",
        lambda: _yield(session),
    ):
        events = await PostgresMemory().get_recent_events("s-1", limit=10)

    assert [e["content"] for e in events] == ["first", "second"]
    assert [e["role"] for e in events] == ["user", "assistant"]
    assert events[0]["tags"] == ["user"]


@pytest.mark.asyncio
async def test_postgres_scopes_the_read_by_user_when_known() -> None:
    """A session id alone is not an authorisation."""
    session = _fake_session()
    with patch(
        "src.services.memory.postgres._open_session",
        lambda: _yield(session),
    ):
        await PostgresMemory().get_recent_events(
            "default", user_id=uuid.uuid4()
        )

    stmt = session.execute.await_args.args[0]
    assert "user_id" in str(stmt)


# ---------------------------------------------------------------------------
# katra backend (legacy) and none
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_katra_delegates_when_enabled() -> None:
    client = SimpleNamespace(
        enabled=True,
        store_conversation_event=AsyncMock(return_value="evt-1"),
        get_recent_events=AsyncMock(return_value=[{"content": "hi"}]),
    )
    backend = KatraMemory()
    backend._client = client

    assert await backend.store_conversation_event("s", "user", "hi") == "evt-1"
    assert await backend.get_recent_events("s") == [{"content": "hi"}]


@pytest.mark.asyncio
async def test_katra_is_silent_when_disabled() -> None:
    backend = KatraMemory()
    backend._client = SimpleNamespace(enabled=False)

    assert await backend.store_conversation_event("s", "user", "hi") == ""
    assert await backend.get_recent_events("s") == []


@pytest.mark.asyncio
async def test_none_stores_nothing() -> None:
    backend = NullMemory()
    assert backend.enabled is False
    assert await backend.store_conversation_event("s", "user", "hi") == ""
    assert await backend.get_recent_events("s") == []


# ---------------------------------------------------------------------------
# chat_service uses the seam, not a product
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_chat_service_prefers_the_role_field_over_tags() -> None:
    from src.services.chat_service import ChatService

    memory = SimpleNamespace(
        enabled=True,
        get_recent_events=AsyncMock(
            return_value=[
                {"content": "hi", "role": "assistant", "created_at": NOW.isoformat()}
            ]
        ),
        store_conversation_event=AsyncMock(return_value=""),
    )
    svc = ChatService()
    # `_redis = None` would build a real client (and read a live Redis on the
    # test host); stub the getter so the test sees only the memory backend.
    svc._get_redis = AsyncMock(return_value=None)
    svc._memory = memory

    state = await svc.get_conversation_state("s-1", user_id=uuid.uuid4())

    assert state["history"][0]["role"] == "assistant"
    memory.get_recent_events.assert_awaited_once()
    assert memory.get_recent_events.await_args.kwargs["user_id"] is not None


@pytest.mark.asyncio
async def test_chat_service_survives_a_failing_backend() -> None:
    """Memory is an enhancement; a chat turn must not fail because of it."""
    from src.services.chat_service import ChatService

    memory = SimpleNamespace(
        enabled=True,
        get_recent_events=AsyncMock(side_effect=RuntimeError("store on fire")),
        store_conversation_event=AsyncMock(return_value=""),
    )
    svc = ChatService()
    # `_redis = None` would build a real client (and read a live Redis on the
    # test host); stub the getter so the test sees only the memory backend.
    svc._get_redis = AsyncMock(return_value=None)
    svc._memory = memory

    state = await svc.get_conversation_state("s-1")

    assert state["history"] == []


# ---------------------------------------------------------------------------
# agmt backend: one store per account, REST transport
# ---------------------------------------------------------------------------

def _agmt_client(monkeypatch, handler):
    import httpx

    from src.services.memory import agmt

    monkeypatch.setenv("AGMT_URL", "http://agmt.example:9113")
    monkeypatch.setenv("AGMT_SHARED_ID", "ledger")
    monkeypatch.setattr(agmt, "_transport", httpx.MockTransport(handler))
    return agmt.AgmtMemory()


@pytest.mark.asyncio
async def test_agmt_write_posts_a_scoped_turn(monkeypatch) -> None:
    seen = {}

    def handler(request):
        import json as _json

        seen["path"] = request.url.path
        seen["body"] = _json.loads(request.content)
        from httpx import Response

        return Response(200, json={"ok": True, "id": "abc"})

    backend = _agmt_client(monkeypatch, handler)
    user_id = uuid.uuid4()
    event_id = await backend.store_conversation_event(
        "s-1", "user", "What is my trial balance?", user_id=user_id
    )

    assert seen["path"] == "/api/write"
    assert seen["body"]["collection"] == "ledger-chat:s-1"
    assert seen["body"]["user_id"] == str(user_id)
    assert seen["body"]["text"] == "[user] What is my trial balance?"
    assert seen["body"]["category"] == "user"
    assert event_id == "abc"


@pytest.mark.asyncio
async def test_agmt_read_reverses_order_and_restores_the_role(monkeypatch) -> None:
    def handler(request):
        from httpx import Response

        assert request.url.params["collection"] == "ledger-chat:s-1"
        assert request.url.params["identity"].endswith("|ledger+ledger")
        return Response(
            200,
            json={
                "items": [
                    {"id": "2", "text": "[assistant] second", "ts": 1795650200},
                    {"id": "1", "text": "[user] first", "ts": 1795650100},
                ]
            },
        )

    backend = _agmt_client(monkeypatch, handler)
    events = await backend.get_recent_events(
        "s-1", limit=10, user_id=uuid.uuid4()
    )

    assert [e["role"] for e in events] == ["user", "assistant"]
    assert [e["content"] for e in events] == ["first", "second"]
    assert events[0]["created_at"].startswith("2026-")


@pytest.mark.asyncio
async def test_agmt_without_a_url_is_disabled_and_silent(monkeypatch) -> None:
    from src.services.memory.agmt import AgmtMemory

    monkeypatch.delenv("AGMT_URL", raising=False)
    backend = AgmtMemory()

    assert backend.enabled is False
    assert await backend.store_conversation_event("s", "user", "hi") == ""
    assert await backend.get_recent_events("s") == []
