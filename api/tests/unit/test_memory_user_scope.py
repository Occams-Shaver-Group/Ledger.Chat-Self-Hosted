"""M18/M24/M27 — chat memory is scoped by user, not by session id alone.

The session id is caller-supplied, so it cannot be the only read key.  These
tests pin the three backends' behaviour: Katra receives the ledger user as its
identity, Postgres scopes an absent user to ownerless rows, and AGMT refuses to
read or write the collection without an identity filter.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.services.katra_client import KatraClient, KatraIdentityRequired
from src.services.memory.agmt import AgmtMemory
from src.services.memory.katra import KatraMemory
from src.services.memory.postgres import PostgresMemory

USER = uuid.uuid4()


# ---------------------------------------------------------------------------
# Katra: the ledger uuid is the identity on store and recall
# ---------------------------------------------------------------------------


class _FakeKatraHttp:
    def __init__(self, response: dict) -> None:
        self.post = AsyncMock(return_value=self._response(response))

    @staticmethod
    def _response(payload: dict) -> MagicMock:
        response = MagicMock()
        response.status_code = 200
        response.raise_for_status = MagicMock()
        response.json.return_value = payload
        return response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def stream(self, *args, **kwargs):
        class _Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            def raise_for_status(self):
                return None

            def aiter_text(self):
                async def _gen():
                    yield 'event: endpoint\ndata: {"uri": "/message"}\n\n'

                return _gen()

        return _Stream()


def _rpc(payload: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": payload}


async def test_katra_store_sends_the_ledger_user_as_the_identity() -> None:
    fake = _FakeKatraHttp(_rpc({"content": [{"text": '{"event_id":"e1"}'}]}))
    client = KatraClient(base_url="http://katra:3113/mcp")

    with patch("src.services.katra_client.httpx.AsyncClient", return_value=fake):
        await client.store_conversation_event(
            "sess-1", "user", "hello", user_id=USER
        )

    arguments = fake.post.call_args.kwargs["json"]["params"]["arguments"]
    assert arguments["user_id"] == str(USER)


async def test_katra_recall_sends_the_ledger_user_as_the_identity() -> None:
    fake = _FakeKatraHttp(_rpc({"content": [{"text": "[]"}]}))
    client = KatraClient(base_url="http://katra:3113/mcp")

    with patch("src.services.katra_client.httpx.AsyncClient", return_value=fake):
        await client.get_recent_events("sess-1", user_id=USER)

    arguments = fake.post.call_args.kwargs["json"]["params"]["arguments"]
    assert arguments["user_id"] == str(USER)


@pytest.mark.parametrize("call", ["store", "recall"])
async def test_katra_refuses_an_explicitly_missing_identity(call: str) -> None:
    fake = _FakeKatraHttp(_rpc({"content": [{"text": "{}"}]}))
    client = KatraClient(base_url="http://katra:3113/mcp")

    with patch("src.services.katra_client.httpx.AsyncClient", return_value=fake):
        with pytest.raises(KatraIdentityRequired):
            if call == "store":
                await client.store_conversation_event(
                    "sess-1", "user", "hello", user_id=None
                )
            else:
                await client.get_recent_events("sess-1", user_id=None)

    fake.post.assert_not_called()


async def test_the_katra_backend_passes_the_user_id_through() -> None:
    client = SimpleNamespace(
        enabled=True,
        store_conversation_event=AsyncMock(return_value="e1"),
        get_recent_events=AsyncMock(return_value=[]),
    )
    backend = KatraMemory()
    backend._client = client

    await backend.store_conversation_event("sess-1", "user", "hi", user_id=USER)
    await backend.get_recent_events("sess-1", user_id=USER)

    assert client.store_conversation_event.await_args.kwargs["user_id"] == USER
    assert client.get_recent_events.await_args.kwargs["user_id"] == USER


# ---------------------------------------------------------------------------
# Postgres: no user_id must not mean "every user"
# ---------------------------------------------------------------------------


def _capture_session() -> tuple[AsyncMock, list]:
    session = AsyncMock()
    statements: list = []
    result = MagicMock()
    result.scalars.return_value.all.return_value = []

    async def _execute(stmt):
        statements.append(stmt)
        return result

    session.execute = _execute
    return session, statements


async def test_postgres_scopes_a_read_without_a_user_to_ownerless_rows() -> None:
    session, statements = _capture_session()

    async def _yield(s):
        yield s

    with patch("src.services.memory.postgres._open_session", lambda: _yield(session)):
        events = await PostgresMemory().get_recent_events("default", limit=10)

    assert events == []
    sql = str(statements[0])
    assert "user_id IS NULL" in sql
    # It must not be a bare session-id query.
    assert "user_id" in sql


async def test_postgres_scopes_a_read_with_a_user_to_that_user() -> None:
    session, statements = _capture_session()

    async def _yield(s):
        yield s

    with patch("src.services.memory.postgres._open_session", lambda: _yield(session)):
        await PostgresMemory().get_recent_events("default", user_id=USER)

    sql = str(statements[0])
    assert "user_id" in sql
    assert "IS NULL" not in sql


# ---------------------------------------------------------------------------
# AGMT: the identity filter is the user boundary
# ---------------------------------------------------------------------------


def _agmt(monkeypatch, handler) -> AgmtMemory:
    monkeypatch.setenv("AGMT_URL", "http://agmt.example:9113")
    monkeypatch.setenv("AGMT_SHARED_ID", "")
    import src.services.memory.agmt as agmt

    monkeypatch.setattr(agmt, "_transport", httpx.MockTransport(handler))
    return AgmtMemory()


async def test_agmt_read_without_a_user_returns_nothing_and_does_not_list(
    monkeypatch,
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"items": [{"id": "1", "text": "x"}]})

    backend = _agmt(monkeypatch, handler)

    assert await backend.get_recent_events("sess-1") == []
    assert calls == []


async def test_agmt_write_without_a_user_writes_nothing(monkeypatch) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"id": "1"})

    backend = _agmt(monkeypatch, handler)

    assert await backend.store_conversation_event("sess-1", "user", "hi") == ""
    assert calls == []


async def test_agmt_read_with_a_user_filters_by_identity(monkeypatch) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["identity"] = request.url.params["identity"]
        return httpx.Response(200, json={"items": [{"id": "1", "text": "[user] hi"}]})

    backend = _agmt(monkeypatch, handler)

    events = await backend.get_recent_events("sess-1", user_id=USER)

    assert seen["identity"].startswith(str(USER))
    assert events[0]["content"] == "hi"


# ---------------------------------------------------------------------------
# memory.search: the tool's query is honoured and its results are per-user
# ---------------------------------------------------------------------------
class _RecordingMemoryHttp:
    """Records the URLs the memory tool asks Katra for."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.headers: list[dict | None] = []

    async def __aenter__(self) -> "_RecordingMemoryHttp":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, url: str, headers: dict | None = None, **kwargs):
        self.urls.append(url)
        self.headers.append(headers)
        scope = "nobody"
        for part in url.split("?", 1)[-1].split("&"):
            if part.startswith("user_id="):
                scope = part.split("=", 1)[1]
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {
            "success": True,
            "results": [
                {"content": f"remembered event for {scope}", "timestamp": "2026-01-01"}
            ],
        }
        return response


@pytest.fixture
def memory_http(monkeypatch: pytest.MonkeyPatch) -> _RecordingMemoryHttp:
    recorder = _RecordingMemoryHttp()
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: recorder)
    monkeypatch.setenv("KATRA_ADMIN_KEY", "admin-key")
    return recorder


async def test_memory_search_cannot_read_two_users_into_each_other(
    memory_http: _RecordingMemoryHttp,
) -> None:
    from src.services.tool_executor import _memory_search

    alice = await _memory_search(None, {"query": "holiday plans"}, user_id=USER)
    bob_id = uuid.uuid4()
    bob = await _memory_search(None, {"query": "holiday plans"}, user_id=bob_id)

    assert f"user_id={USER}" in memory_http.urls[0]
    assert f"user_id={bob_id}" in memory_http.urls[1]
    assert memory_http.urls[0] != memory_http.urls[1]
    assert alice["events"] != bob["events"]
    assert str(USER) in alice["events"][0]["content"]
    assert str(USER) not in bob["events"][0]["content"]


async def test_memory_search_sends_the_query_it_was_asked_for(
    memory_http: _RecordingMemoryHttp,
) -> None:
    from src.services.tool_executor import _memory_search

    await _memory_search(None, {"query": "holiday plans", "limit": 3}, user_id=USER)

    url = memory_http.urls[0]
    assert "memory-search" in url
    assert "query=holiday+plans" in url
    assert "collection=episodic" in url
    assert "?limit=3" in url


async def test_a_direct_memory_search_without_identity_is_not_unscoped(
    memory_http: _RecordingMemoryHttp,
) -> None:
    """No identity must not mean "every user": it means an empty namespace."""
    from src.services.tool_executor import _memory_search

    await _memory_search(None, {"query": "anything"})

    assert "user_id=anonymous" in memory_http.urls[0]


async def test_the_dispatcher_refuses_an_unauthenticated_memory_search() -> None:
    from src.services.tool_executor import ToolExecutor

    result = await ToolExecutor.execute(
        AsyncMock(), "memory.search", {"query": "anything"}, user_id=None
    )

    assert result["success"] is False
    assert result["type"] == "unauthenticated_tool"


async def test_the_dispatcher_threads_the_user_into_memory_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.services import tool_executor as te
    from src.services.tool_executor import ToolExecutor

    seen: dict = {}

    async def _handler(db, params, user_id):
        seen["user_id"] = user_id
        return {"found": 0, "events": []}

    monkeypatch.setitem(te._HANDLERS, "memory.search", _handler)
    monkeypatch.setattr(te, "_request_display", AsyncMock(return_value=("GBP", {})))
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(role="owner")

    result = await ToolExecutor.execute(
        db, "memory.search", {"query": "anything"}, user_id=USER
    )

    assert result["success"] is True
    assert seen["user_id"] == USER
