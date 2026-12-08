"""WebSocket chat authentication — M19 (no token in URLs) and M34 (inactive users).

The socket used to read ``?token=`` before anything else, so the bearer token
still travelled in URLs (proxy logs, browser history, Referer). The fix
authenticates from the ``Authorization`` header or the HttpOnly session
cookie chat-ui sets, and the query-string door is gone with no setting that
reopens it (round-5 finding 254e4b1f).

The second defect: ``_authenticate_websocket`` returned any user row, while
the HTTP dependency rejects an inactive account. A deactivated user with an
unexpired JWT could still open a socket and run tools.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from src.index import app
from src.routes import chat as chat_routes
from src.services.chat_gate_service import ChatGateError, MAX_MESSAGE_CHARS
from src.services.chat_service import ChatSessionOwnershipError

client = TestClient(app)


@pytest.fixture
def jwt_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    """Install a throwaway RSA keypair so signed tokens can be minted."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    except Exception as exc:  # noqa: BLE001 — an unusable crypto stack skips
        pytest.skip(f"RS256 unavailable: {exc}")

    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()

    import src.services.auth_service as auth_service

    monkeypatch.setattr(auth_service, "JWT_PRIVATE_KEY", private_pem)
    monkeypatch.setattr(auth_service, "JWT_PUBLIC_KEY", public_pem)
    return private_pem


def _token(user_id: uuid.UUID) -> str:
    from src.services.auth_service import create_access_token

    return create_access_token(user_id, "owner")


def _patch_user(monkeypatch: pytest.MonkeyPatch, user: object) -> None:
    """Answer ``db.get(User, ...)`` in ``_authenticate_websocket`` with a stub."""

    class _FakeDb:
        async def get(self, model: object, pk: object) -> object:
            return user

    async def _fake_get_db():
        yield _FakeDb()

    monkeypatch.setattr("src.config.database.get_db", _fake_get_db)


def _connect(url: str, **kwargs):
    """Open a socket, letting WebSocketDisconnect surface to the test."""
    return client.websocket_connect(url, **kwargs)


# ---------------------------------------------------------------------------
# M19 — where the token may come from
# ---------------------------------------------------------------------------


def test_query_string_token_is_not_accepted(monkeypatch, jwt_keys) -> None:
    """At HEAD this token in the URL was accepted; the token still reached
    logs, history and referrers."""
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    token = _token(user_id)

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect(f"/api/v1/ws/chat/m19-query?token={token}"):
            pass

    assert excinfo.value.code == 4401


def test_query_string_token_cannot_be_reopened_by_configuration(
    monkeypatch, jwt_keys
) -> None:
    """Round-5 finding 254e4b1f: there is no switch that reopens the door.

    The old ``WS_ALLOW_QUERY_TOKEN=1`` development exception is gone; a
    deployment that still exports it must not turn a URL into a credential.
    """
    monkeypatch.setenv("WS_ALLOW_QUERY_TOKEN", "1")
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    token = _token(user_id)

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect(f"/api/v1/ws/chat/dev-only?token={token}"):
            pass

    assert excinfo.value.code == 4401


def test_the_session_cookie_authenticates_the_socket(monkeypatch, jwt_keys) -> None:
    """chat-ui's HttpOnly ``aa_session`` cookie authenticates a handshake
    without putting the token anywhere a URL can leak it."""
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    monkeypatch.setattr(
        chat_routes._chat_service, "claim_session", AsyncMock()
    )
    token = _token(user_id)

    with _connect("/api/v1/ws/chat/cookie", cookies={"aa_session": token}):
        pass


def test_the_authorization_header_authenticates_the_socket(monkeypatch, jwt_keys) -> None:
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    monkeypatch.setattr(
        chat_routes._chat_service, "claim_session", AsyncMock()
    )
    token = _token(user_id)

    with _connect(
        "/api/v1/ws/chat/header",
        headers={"Authorization": f"Bearer {token}"},
    ):
        pass


def test_a_deactivated_user_is_refused_with_4401(monkeypatch, jwt_keys) -> None:
    """M34 — the HTTP dependency refuses an inactive user; the socket must too."""
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=False))
    token = _token(user_id)

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect(
            "/api/v1/ws/chat/inactive",
            headers={"Authorization": f"Bearer {token}"},
        ):
            pass

    assert excinfo.value.code == 4401


def test_a_missing_user_is_refused_with_4401(monkeypatch, jwt_keys) -> None:
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, None)
    token = _token(user_id)

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect(
            "/api/v1/ws/chat/deleted",
            headers={"Authorization": f"Bearer {token}"},
        ):
            pass

    assert excinfo.value.code == 4401


# ---------------------------------------------------------------------------
# H1 — a session id owned by another user
# ---------------------------------------------------------------------------


def test_a_session_owned_by_another_user_closes_with_4403(monkeypatch) -> None:
    user = SimpleNamespace(id=uuid.uuid4(), role="owner", is_active=True)
    monkeypatch.setattr(
        chat_routes, "_authenticate_websocket", AsyncMock(return_value=user)
    )
    monkeypatch.setattr(
        chat_routes._chat_service,
        "claim_session",
        AsyncMock(side_effect=ChatSessionOwnershipError("taken")),
    )

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect("/api/v1/ws/chat/taken"):
            pass

    assert excinfo.value.code == 4403


# ---------------------------------------------------------------------------
# Bounded input — message size and per-connection rate
# ---------------------------------------------------------------------------
def _stub_chat_pipeline(monkeypatch, *, side_effect=None):
    """Authenticate the socket and answer process_message from a stub."""
    user = SimpleNamespace(id=uuid.uuid4(), role="owner", is_active=True)
    monkeypatch.setattr(
        chat_routes, "_authenticate_websocket", AsyncMock(return_value=user)
    )
    monkeypatch.setattr(chat_routes._chat_service, "claim_session", AsyncMock())
    result = {
        "session_id": "stub",
        "message": {"text": "ok", "persona": "professional"},
        "tool_call": None,
        "tool_calls": [],
        "history": [],
    }
    if side_effect is None:
        process = AsyncMock(return_value=result)
    else:
        process = AsyncMock(side_effect=side_effect)
    monkeypatch.setattr(chat_routes._chat_service, "process_message", process)
    return process


def test_an_oversized_message_is_refused_without_processing(monkeypatch) -> None:
    process = _stub_chat_pipeline(monkeypatch)

    with _connect("/api/v1/ws/chat/oversize") as ws:
        ws.send_json(
            {"type": "user_message", "content": "x" * (MAX_MESSAGE_CHARS + 1)}
        )
        reply = json.loads(ws.receive_text())

    assert reply["type"] == "error"
    assert reply["code"] == "MESSAGE_TOO_LONG"
    process.assert_not_called()


def test_a_connection_is_rate_limited(monkeypatch) -> None:
    monkeypatch.setattr(chat_routes, "WS_RATE_LIMIT_MESSAGES", 2)
    process = _stub_chat_pipeline(monkeypatch)

    with _connect("/api/v1/ws/chat/rate") as ws:
        for _ in range(2):
            ws.send_json({"type": "user_message", "content": "hello"})
            assert json.loads(ws.receive_text())["type"] == "assistant_message"
        ws.send_json({"type": "user_message", "content": "hello"})
        reply = json.loads(ws.receive_text())

    assert reply["type"] == "error"
    assert reply["code"] == "RATE_LIMITED"
    assert process.await_count == 2


# ---------------------------------------------------------------------------
# The gate's verdict and internal failures on the wire
# ---------------------------------------------------------------------------
def test_the_gate_refusal_arrives_as_a_structured_error(monkeypatch) -> None:
    _stub_chat_pipeline(
        monkeypatch,
        side_effect=ChatGateError(
            422, "prompt_injection", "This message looks like an instruction."
        ),
    )

    with _connect("/api/v1/ws/chat/gate") as ws:
        ws.send_json({"type": "user_message", "content": "hello"})
        reply = json.loads(ws.receive_text())

    assert reply["type"] == "error"
    assert reply["code"] == "prompt_injection"
    assert reply["message"] == "This message looks like an instruction."


def test_the_socket_does_not_leak_internal_exception_detail(monkeypatch) -> None:
    _stub_chat_pipeline(
        monkeypatch,
        side_effect=RuntimeError("postgresql://ledger:secret@db.internal/ledger"),
    )

    with _connect("/api/v1/ws/chat/boom") as ws:
        ws.send_json({"type": "user_message", "content": "hello"})
        raw = ws.receive_text()

    reply = json.loads(raw)
    assert reply["type"] == "error"
    assert reply["code"] == "chat_processing_failed"
    assert "secret" not in raw
    assert "db.internal" not in raw


# ---------------------------------------------------------------------------
# CSWSH and frame/connection bounds (third remediation round)
# ---------------------------------------------------------------------------


def test_a_cross_site_origin_is_refused_before_authentication() -> None:
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect(
            "/api/v1/ws/chat/cross-site",
            headers={"Origin": "https://evil.example"},
        ):
            pass

    assert excinfo.value.code == 4403


def test_a_same_origin_browser_handshake_is_allowed(monkeypatch, jwt_keys) -> None:
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    monkeypatch.setattr(
        chat_routes._chat_service, "claim_session", AsyncMock()
    )

    with _connect(
        "/api/v1/ws/chat/same-origin",
        headers={
            "Origin": "http://testserver",
            "Authorization": f"Bearer {_token(user_id)}",
        },
    ):
        pass


def test_an_oversized_frame_closes_the_socket_before_parsing(
    monkeypatch, jwt_keys
) -> None:
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    monkeypatch.setattr(
        chat_routes._chat_service, "claim_session", AsyncMock()
    )
    monkeypatch.setattr(chat_routes, "WS_MAX_FRAME_BYTES", 64)

    with _connect(
        "/api/v1/ws/chat/frame",
        headers={"Authorization": f"Bearer {_token(user_id)}"},
    ) as ws:
        ws.send_text("x" * 65)
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_text()
    assert excinfo.value.code == 1009


def test_one_user_cannot_hold_more_than_the_connection_cap(
    monkeypatch, jwt_keys
) -> None:
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    monkeypatch.setattr(
        chat_routes._chat_service, "claim_session", AsyncMock()
    )
    monkeypatch.setattr(chat_routes, "WS_MAX_CONNECTIONS_PER_USER", 1)
    token = _token(user_id)

    with _connect(
        "/api/v1/ws/chat/cap-one",
        headers={"Authorization": f"Bearer {token}"},
    ):
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with _connect(
                "/api/v1/ws/chat/cap-two",
                headers={"Authorization": f"Bearer {token}"},
            ):
                pass
    assert excinfo.value.code == 4429


def test_a_cors_wildcard_does_not_open_a_websocket_wildcard(monkeypatch) -> None:
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "*")

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with _connect(
            "/api/v1/ws/chat/cors-wildcard",
            headers={"Origin": "https://evil.example"},
        ):
            pass

    assert excinfo.value.code == 4403
