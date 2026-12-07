"""H1 — a chat session id is scoped to the user who claimed it.

The live defect: Redis conversation state was keyed by the client-supplied
``session_id`` alone, and both the read and the write ignored ``user_id``.
The Postgres memory backend filters by user, but the Redis hit was returned
first, so an authenticated second user who reused (or guessed) a session id
read and overwrote the first user's history.

The fix has two layers, both tested here: the Redis key carries the owner,
and a session id is bound to its first user so a second one is refused.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.middleware.auth import get_current_user
from src.routes import chat as chat_routes
from src.services import chat_gate_service
from src.services.chat_service import ChatService, ChatSessionOwnershipError


class _FakeMemory:
    """Stand-in for a memory backend with persistence disabled."""

    backend = "none"
    enabled = False

    async def store_conversation_event(self, *a, **k) -> str:  # noqa: ANN002, ANN003
        return ""

    async def get_recent_events(self, *a, **k) -> list:  # noqa: ANN002, ANN003
        return []


class _FakeRedis:
    """The small Redis surface ChatService uses, with real NX semantics.

    A real client is not needed: the property under test is which key is
    read/written and which owner is refused, not Redis itself.
    """

    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(
        self, key: str, value: str, *, ex: int | None = None, nx: bool = False,
    ) -> bool | None:
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def expire(self, key: str, ttl: int) -> bool:
        return key in self.data


@pytest.fixture
def service() -> ChatService:
    svc = ChatService()
    svc._redis = _FakeRedis()
    svc._memory = _FakeMemory()
    return svc


ALICE = uuid.uuid4()
BOB = uuid.uuid4()


def _state(content: str) -> dict:
    return {
        "session_id": "shared",
        "persona": "professional",
        "history": [{"role": "user", "content": content}],
        "context": {},
    }


# ---------------------------------------------------------------------------
# The key itself
# ---------------------------------------------------------------------------


def test_state_key_carries_the_owner() -> None:
    """The old key was ``chat:state:{session_id}`` — the whole key was the
    client's choice. Two users now cannot name the same Redis entry."""
    alice_key = ChatService._state_key("shared", ALICE)
    bob_key = ChatService._state_key("shared", BOB)

    assert alice_key != bob_key
    assert str(ALICE) in alice_key
    assert str(BOB) in bob_key
    assert f"chat:state:{ALICE}:shared" == alice_key


def test_anonymous_callers_get_their_own_namespace() -> None:
    """A caller with no identity must not land on a real user's key."""
    assert ChatService._state_key("shared") != ChatService._state_key("shared", ALICE)
    assert "anonymous" in ChatService._state_key("shared")


# ---------------------------------------------------------------------------
# Reading another user's history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_user_cannot_read_first_users_history(
    service: ChatService,
) -> None:
    await service.save_conversation_state("shared", _state("alice secret"), user_id=ALICE)

    with pytest.raises(ChatSessionOwnershipError):
        await service.get_conversation_state("shared", user_id=BOB)


@pytest.mark.asyncio
async def test_second_user_cannot_overwrite_first_users_history(
    service: ChatService,
) -> None:
    await service.save_conversation_state("shared", _state("alice secret"), user_id=ALICE)

    with pytest.raises(ChatSessionOwnershipError):
        await service.save_conversation_state(
            "shared", _state("bob was here"), user_id=BOB
        )

    # Alice's own view is intact.
    state = await service.get_conversation_state("shared", user_id=ALICE)
    assert state["history"][0]["content"] == "alice secret"


@pytest.mark.asyncio
async def test_anonymous_read_does_not_see_a_users_history(
    service: ChatService,
) -> None:
    await service.save_conversation_state("shared", _state("alice secret"), user_id=ALICE)

    state = await service.get_conversation_state("shared")

    assert state["history"] == []


@pytest.mark.asyncio
async def test_owner_round_trips_through_their_own_key(
    service: ChatService,
) -> None:
    await service.save_conversation_state("mine", _state("hello"), user_id=ALICE)

    state = await service.get_conversation_state("mine", user_id=ALICE)

    assert state["history"][0]["content"] == "hello"
    # The state itself also records its owner, so a mismatch is detectable
    # even if the key scheme changes again.
    assert state["owner_id"] == str(ALICE)


@pytest.mark.asyncio
async def test_a_state_stamped_with_another_owner_is_refused(
    service: ChatService,
) -> None:
    """Defence in depth: verify the owner stored INSIDE the state too."""
    r = await service._get_redis()
    await r.set(
        ChatService._state_key("shared", BOB),
        json.dumps({"session_id": "shared", "history": [], "owner_id": str(ALICE)}),
    )

    with pytest.raises(ChatSessionOwnershipError):
        await service.get_conversation_state("shared", user_id=BOB)


# ---------------------------------------------------------------------------
# The REST door maps the refusal to 403
# ---------------------------------------------------------------------------


def test_rest_rejects_a_session_owned_by_another_user(monkeypatch) -> None:
    # The gate runs first now; this test is about the ownership refusal, so
    # it answers the gate benignly rather than reaching JEV.
    monkeypatch.setattr(
        chat_gate_service,
        "screen_message",
        AsyncMock(
            return_value=chat_gate_service.ChatScreening(
                chat_gate_service.REQUEST_TX, 0.0
            )
        ),
    )
    monkeypatch.setattr(
        chat_routes._chat_service,
        "get_conversation_state",
        AsyncMock(side_effect=ChatSessionOwnershipError("taken")),
    )
    owner = SimpleNamespace(id=uuid.uuid4(), role="owner", is_active=True)
    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = lambda: owner
    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/chat/message",
            json={"session_id": "taken", "message": "what did we discuss?"},
        )
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous

    assert resp.status_code == 403
    assert "another user" in resp.json()["detail"]
