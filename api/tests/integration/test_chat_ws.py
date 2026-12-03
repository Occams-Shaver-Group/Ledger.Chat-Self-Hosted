"""Integration tests for WebSocket chat endpoint and REST skill endpoints."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from src.index import app
from src.routes import chat as chat_routes
from src.services import llm_config
from src.services.chat_service import ChatService
from src.services.llm_router import LLMRouter
from src.services.skill_registry import SkillRegistry
from src.services.tool_executor import ToolExecutor

client = TestClient(app)

#: The real context manager, captured before the autouse stub replaces it, so
#: one test can prove the DB-session lifecycle without a database.
_REAL_WS_LLM_CONTEXT = chat_routes._ws_llm_context

#: Request-scoped key installed by the credential proof test.  Fake by
#: construction: no real credential is used or printed.
WS_TEST_KEY = "sk-ws-test"
DEPLOYMENT_KEY = "sk-ws-deployment-config"


@asynccontextmanager
async def _noop_ws_llm_context(user, websocket):  # noqa: ANN001, ANN202
    """Stand-in for the DB-backed credential context.

    The WS suite has no Postgres, and its subject is routing, not credential
    resolution.  The credential tests override this patch with a fake context.
    """
    yield


@pytest.fixture(autouse=True)
def _stub_ws_llm_context():
    """Keep the no-Postgres WS suite from opening a database session."""
    with patch("src.routes.chat._ws_llm_context", _noop_ws_llm_context):
        yield


class _FakeMemory:
    """Stand-in for a memory backend with persistence disabled."""

    backend = "none"
    enabled = False

    async def store_conversation_event(self, *a, **k) -> str:  # noqa: ANN002, ANN003
        return ""

    async def get_recent_events(self, *a, **k) -> list:  # noqa: ANN002, ANN003
        return []


@contextmanager
def _mock_chat_pipeline(route_results: list[dict]) -> Iterator[None]:
    """Mock Redis, Katra, LLM routing and tool execution so the WebSocket
    pipeline runs without live infrastructure.

    The intent of the WS tests is routing behaviour through the WebSocket
    layer (which skill_id is selected for a given message), so the network
    dependencies are mocked rather than skipped.
    """
    fake_redis = AsyncMock()
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.set = AsyncMock()
    with (
        patch.object(ChatService, "_get_redis", AsyncMock(return_value=fake_redis)),
        patch.object(ChatService, "_get_memory", return_value=_FakeMemory()),
        patch.object(ChatService, "_get_account_count", AsyncMock(return_value=1)),
        patch.object(LLMRouter, "route", AsyncMock(side_effect=list(route_results))),
        patch.object(
            ToolExecutor,
            "execute",
            AsyncMock(return_value={"success": True, "result": {"formatted": "**Done** — recorded."}}),
        ),
    ):
        yield


# ---------------------------------------------------------------------------
# REST skill endpoints
# ---------------------------------------------------------------------------
class TestSkillEndpoints:
    """Tests for GET/POST /api/v1/skills endpoints."""

    def test_list_skills(self) -> None:
        resp = client.get("/api/v1/skills")
        assert resp.status_code == 200
        data = resp.json()
        assert "skills" in data
        assert data["total"] >= 25

    def test_list_skills_by_category(self) -> None:
        resp = client.get("/api/v1/skills?category=GL")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 4
        for s in data["skills"]:
            assert s["category"] == "GL"

    def test_list_skills_invalid_category(self) -> None:
        resp = client.get("/api/v1/skills?category=nonexistent")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0

    def test_get_skill_found(self) -> None:
        resp = client.get("/api/v1/skills/gl.record_expense")
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == "gl.record_expense"
        assert data["category"] == "GL"

    def test_get_skill_not_found(self) -> None:
        resp = client.get("/api/v1/skills/nonexistent.skill")
        assert resp.status_code == 404

    def test_reload_skills(self) -> None:
        resp = client.post("/api/v1/skills/reload")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 25
        assert "Reloaded" in data["message"]


# ---------------------------------------------------------------------------
# WebSocket tests (using TestClient WebSocket support)
# ---------------------------------------------------------------------------
class TestWebSocketChat:
    """Pipeline behaviour through the socket. The socket authenticates before
    it accepts (finding 20); identity is stubbed here because these tests are
    about routing, and TestWebSocketAuth covers the gate itself."""

    @pytest.fixture(autouse=True)
    def _ws_identity(self):
        from types import SimpleNamespace

        with patch(
            "src.routes.chat._authenticate_websocket",
            AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), role="owner")),
        ):
            yield

    """Tests for the WebSocket /ws/chat/{session_id} endpoint."""

    def test_websocket_connect_and_message(self) -> None:
        """Basic WebSocket connection and message exchange."""
        route_results = [
            {"tool": "gl.record_expense", "params": {"description": "Office supplies", "amount": 5000}},
            {"response": "Recorded."},
        ]
        with _mock_chat_pipeline(route_results):
            with client.websocket_connect("/api/v1/ws/chat/test-session-1") as ws:
                # Send a user message
                ws.send_json({
                    "type": "user_message",
                    "content": "Paid £50 for office supplies",
                    "session_id": "test-session-1",
                })

                # Progress notification precedes the tool call
                progress = ws.receive_json()
                assert progress["type"] == "tool_calls"

                # Expect tool_call response
                data1 = ws.receive_json()
                assert data1["type"] == "tool_call"
                assert data1["skill_id"] == "gl.record_expense"

                # Expect tool_result response
                data2 = ws.receive_json()
                assert data2["type"] == "tool_result"
                assert data2["success"] is True
                assert "response" in data2["result"]

    def test_websocket_invalid_json(self) -> None:
        """Invalid JSON should return an error."""
        with client.websocket_connect("/api/v1/ws/chat/test-session-2") as ws:
            ws.send_text("not json at all")
            data = ws.receive_json()
            assert data["type"] == "error"
            assert data["code"] == "INVALID_JSON"

    def test_websocket_missing_content(self) -> None:
        """Message without content should return error."""
        with client.websocket_connect("/api/v1/ws/chat/test-session-3") as ws:
            ws.send_json({"type": "user_message", "session_id": "s3"})
            data = ws.receive_json()
            assert data["type"] == "error"
            assert data["code"] == "BAD_REQUEST"

    def test_websocket_wrong_type(self) -> None:
        """Non-user_message type should return error."""
        with client.websocket_connect("/api/v1/ws/chat/test-session-4") as ws:
            ws.send_json({"type": "wrong_type", "content": "hello"})
            data = ws.receive_json()
            assert data["type"] == "error"

    def test_websocket_multi_turn(self) -> None:
        """Multi-turn conversation should preserve context."""
        route_results = [
            {"tool": "gl.record_expense", "params": {"description": "Software", "amount": 10000}},
            {"response": "Recorded."},
            {"tool": "vat.preview_return", "params": {}},
            {"response": "Here is your VAT return."},
        ]
        with _mock_chat_pipeline(route_results):
            with client.websocket_connect("/api/v1/ws/chat/test-session-5") as ws:
                # Turn 1: record expense
                ws.send_json({
                    "type": "user_message",
                    "content": "Paid £100 for software",
                    "session_id": "test-session-5",
                })
                _ = ws.receive_json()  # progress
                _ = ws.receive_json()  # tool_call
                res1 = ws.receive_json()  # tool_result
                assert res1["type"] == "tool_result"
                assert res1["success"] is True

                # Turn 2: ask for VAT return
                ws.send_json({
                    "type": "user_message",
                    "content": "Show my VAT return",
                    "session_id": "test-session-5",
                })
                _ = ws.receive_json()  # progress
                tc = ws.receive_json()  # tool_call
                assert tc["skill_id"] == "vat.preview_return"

    def test_websocket_invoice_keyword(self) -> None:
        """'invoice' keyword should route to invoice.create."""
        route_results = [
            {"tool": "invoice.create", "params": {"contact_name": "Acme Ltd"}},
            {"response": "Invoice created."},
        ]
        with _mock_chat_pipeline(route_results):
            with client.websocket_connect("/api/v1/ws/chat/test-session-6") as ws:
                ws.send_json({
                    "type": "user_message",
                    "content": "Create an invoice for Acme Ltd",
                    "session_id": "test-session-6",
                })
                _ = ws.receive_json()  # progress
                data = ws.receive_json()  # tool_call
                assert data["skill_id"] == "invoice.create"

    def test_websocket_report_keyword(self) -> None:
        """'P&L' keyword should route to report.run."""
        route_results = [
            {"tool": "report.run", "params": {"report_type": "profit_and_loss"}},
            {"response": "Report ready."},
        ]
        with _mock_chat_pipeline(route_results):
            with client.websocket_connect("/api/v1/ws/chat/test-session-7") as ws:
                ws.send_json({
                    "type": "user_message",
                    "content": "Run a P&L report",
                    "session_id": "test-session-7",
                })
                _ = ws.receive_json()  # progress
                data = ws.receive_json()  # tool_call
                assert data["skill_id"] == "report.run"
                assert data["params"].get("report_type") == "profit_and_loss"

    def test_websocket_multiple_turns(self) -> None:
        """Multiple turns across different intents."""
        route_results = [
            {"tool": "contact.list", "params": {}},
            {"response": "Customers listed."},
            {"tool": "recon.start", "params": {}},
            {"response": "Reconciliation started."},
        ]
        with _mock_chat_pipeline(route_results):
            with client.websocket_connect("/api/v1/ws/chat/test-session-8") as ws:
                # Turn 1
                ws.send_json({
                    "type": "user_message",
                    "content": "Show all customers",
                    "session_id": "test-session-8",
                })
                _ = ws.receive_json()  # progress
                tc1 = ws.receive_json()  # tool_call
                assert tc1["skill_id"] == "contact.list"
                ws.receive_json()  # consume tool_result

                # Turn 2
                ws.send_json({
                    "type": "user_message",
                    "content": "Start reconciliation",
                    "session_id": "test-session-8",
                })
                _ = ws.receive_json()  # progress
                tc2 = ws.receive_json()  # tool_call
                assert tc2["skill_id"] == "recon.start"


# ---------------------------------------------------------------------------
# WebSocket credential resolution (CONTRACT-KEYS-6)
# ---------------------------------------------------------------------------
class TestWebSocketCredential:
    """The socket installs the acting user's stored key for one message.

    The context manager is faked here on purpose: the credential resolution
    itself is covered against SQLite by the F3 tests, and this suite has no
    Postgres.  What is proven is the property the socket owes the resolver --
    the key is visible while the message is processed, and gone afterwards.
    """

    @pytest.fixture(autouse=True)
    def _ws_identity(self):
        from types import SimpleNamespace

        with patch(
            "src.routes.chat._authenticate_websocket",
            AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), role="owner")),
        ):
            yield

    def test_the_socket_uses_and_resets_the_request_scoped_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("LLM_VAULT_URL", raising=False)
        monkeypatch.setitem(llm_config._config, "api_key", DEPLOYMENT_KEY)

        captured: list[tuple[str, str]] = []
        after_context_exit: list[str] = []

        @asynccontextmanager
        async def _key_context(user, websocket):
            tokens = llm_config.set_request_api_key(WS_TEST_KEY, "user")
            try:
                yield
            finally:
                llm_config.reset_request_api_key(tokens)
                after_context_exit.append(llm_config.get_api_key())

        async def fake_process_message(session_id, message, user_id=None, **kwargs):
            captured.append(
                (llm_config.get_api_key(), llm_config.request_key_source())
            )
            return {
                "message": {"text": "ok"},
                "tool_call": None,
                "session_id": session_id,
            }

        with (
            patch("src.routes.chat._ws_llm_context", _key_context),
            patch.object(
                chat_routes._chat_service, "process_message", fake_process_message
            ),
            client.websocket_connect("/api/v1/ws/chat/test-session-key") as ws,
        ):
            ws.send_json({
                "type": "user_message",
                "content": "hello",
                "session_id": "test-session-key",
            })
            data = ws.receive_json()

        assert data["type"] == "assistant_message"
        assert data["content"] == "ok"
        # The key the LLM layer would have sent was the request-scoped one.
        assert captured == [(WS_TEST_KEY, "user")]
        # Resetting happened when the message context exited, not later.
        assert after_context_exit == [DEPLOYMENT_KEY]
        assert llm_config.get_api_key() == DEPLOYMENT_KEY
        assert llm_config.request_key_source() == "config"
        # No secret crosses the socket payload.
        assert WS_TEST_KEY not in json.dumps(data)

    async def test_the_real_context_opens_one_session_and_closes_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The wiring around ``use_llm_credential``: one session, always closed.

        ``get_db`` and the credential context are faked (no Postgres); what is
        real is the lifecycle the socket depends on -- the session is opened
        for the message, the credential gets the acting user and the resolved
        entity, and the generator is closed even when the credential fails.
        """
        from types import SimpleNamespace

        opened: list[object] = []
        closed: list[bool] = []
        seen: list[tuple] = []
        fake_db = SimpleNamespace()

        async def _fake_get_db():
            opened.append(fake_db)
            try:
                yield fake_db
            finally:
                closed.append(True)

        @asynccontextmanager
        async def _fake_credential(db, *, user_id, entity_id):
            seen.append((db, user_id, entity_id))
            yield

        user = SimpleNamespace(id=uuid.uuid4())
        # No entity signal anywhere: the context resolves ``None`` and the
        # user-level key still gets its chance.
        websocket = SimpleNamespace(headers={}, query_params={}, path_params={})

        monkeypatch.setattr(chat_routes, "get_db", _fake_get_db)
        monkeypatch.setattr(chat_routes, "use_llm_credential", _fake_credential)

        async with _REAL_WS_LLM_CONTEXT(user, websocket):
            assert opened == [fake_db]
            assert seen == [(fake_db, user.id, None)]

        assert closed == [True]

        @asynccontextmanager
        async def _broken_credential(db, *, user_id, entity_id):
            raise HTTPException(status_code=503, detail={"type": "vault_unavailable"})
            yield

        monkeypatch.setattr(chat_routes, "use_llm_credential", _broken_credential)
        with pytest.raises(HTTPException):
            async with _REAL_WS_LLM_CONTEXT(user, websocket):
                pass

        assert closed == [True, True]

    def test_a_503_credential_context_is_a_typed_error_and_the_socket_survives(
        self,
    ) -> None:
        @asynccontextmanager
        async def _unavailable_context(user, websocket):
            # Exactly what ``use_llm_credential`` raises for a row that exists
            # but cannot be opened: fail closed, before the pipeline runs.
            raise HTTPException(
                status_code=503,
                detail={
                    "type": "vault_unavailable",
                    "message": "The stored credential could not be opened.",
                },
            )
            yield

        async def _must_not_run(*args, **kwargs):
            raise AssertionError("process_message must not run without a credential")

        with (
            patch("src.routes.chat._ws_llm_context", _unavailable_context),
            patch.object(
                chat_routes._chat_service, "process_message", _must_not_run
            ),
            client.websocket_connect("/api/v1/ws/chat/test-session-503") as ws,
        ):
            ws.send_json({
                "type": "user_message",
                "content": "hello",
                "session_id": "test-session-503",
            })
            data = ws.receive_json()
            assert data["type"] == "error"
            assert data["code"] == "VAULT_UNAVAILABLE"
            assert "vault" in data["content"].lower()
            assert "LLM processing failed" not in data["content"]

            # The failure is per message: the loop keeps serving.
            ws.send_json({"type": "wrong_type", "content": "hello"})
            again = ws.receive_json()
            assert again["type"] == "error"
            assert again["code"] == "BAD_REQUEST"


# ---------------------------------------------------------------------------
# Integration: skill registry loaded
# ---------------------------------------------------------------------------
class TestSkillRegistryIntegration:
    """Verify the skill registry is correctly loaded."""

    def test_all_categories_present(self) -> None:
        reg = SkillRegistry()
        skills = reg.load_registry()
        categories = {s.get("category") for s in skills}
        expected = {"COA", "GL", "Contact", "Bank", "Reconciliation", "Invoice", "VAT", "Report", "Memory", "Business"}
        assert categories == expected

    def test_all_skill_ids_loadable(self) -> None:
        reg = SkillRegistry()
        expected_ids = [
            "coa.list", "coa.add_account", "coa.edit_account", "coa.set_vat_rate",
            "gl.record_expense", "gl.record_income", "gl.record_transfer", "gl.journal_entry",
            "gl.list_transactions", "gl.transaction_detail", "gl.undo_transaction",
            "contact.create", "contact.edit", "contact.list", "contact.detail", "contact.archive",
            "bank.import_csv", "bank.import_ofx", "bank.list_accounts", "bank.add_account",
            "bank.transactions", "bank.categorize",
            "recon.start", "recon.match", "recon.create_and_match", "recon.status", "recon.report",
            "invoice.create", "invoice.send", "invoice.list", "invoice.mark_paid",
            "invoice.credit_note", "invoice.overdue",
            "vat.preview_return", "vat.transaction_detail", "vat.adjustment", "vat.audit_trail",
            "report.run", "report.list", "report.schedule",
        ]
        for sid in expected_ids:
            skill = reg.get_skill(sid)
            assert skill is not None, f"Skill '{sid}' not found in registry"
            assert skill["id"] == sid

    def test_reload_preserves_skills(self) -> None:
        reg = SkillRegistry()
        before = len(reg.load_registry())
        after = len(reg.reload())
        assert before == after


class TestWebSocketAuth:
    """The socket used to accept anyone and run tools for them (finding 20)."""

    def test_websocket_without_a_token_is_refused(self) -> None:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/api/v1/ws/chat/no-token") as ws:
                ws.receive_json()
        assert excinfo.value.code == 4401

    def test_websocket_with_a_bad_token_is_refused(self) -> None:
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/api/v1/ws/chat/bad-token?token=not-a-jwt") as ws:
                ws.receive_json()
        assert excinfo.value.code == 4401
