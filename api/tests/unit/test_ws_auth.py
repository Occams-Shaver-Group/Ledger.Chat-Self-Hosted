"""WebSocket chat authentication — M19 (no token in URLs) and M34 (inactive users).

The socket used to read ``?token=`` before anything else, so the bearer token
still travelled in URLs (proxy logs, browser history, Referer). The fix
authenticates from the ``Authorization`` header or the HttpOnly session
cookie chat-ui sets, and closes the query-string door unless
``WS_ALLOW_QUERY_TOKEN=1`` is set explicitly.

The second defect: ``_authenticate_websocket`` returned any user row, while
the HTTP dependency rejects an inactive account. A deactivated user with an
unexpired JWT could still open a socket and run tools.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from src.index import app
from src.routes import chat as chat_routes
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


def test_query_string_token_can_be_enabled_for_development(monkeypatch, jwt_keys) -> None:
    """The closed door has one explicit, documented exception."""
    monkeypatch.setenv("WS_ALLOW_QUERY_TOKEN", "1")
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    token = _token(user_id)

    with _connect(f"/api/v1/ws/chat/dev-only?token={token}"):
        pass


def test_the_session_cookie_authenticates_the_socket(monkeypatch, jwt_keys) -> None:
    """chat-ui's HttpOnly ``aa_session`` cookie authenticates a handshake
    without putting the token anywhere a URL can leak it."""
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
    token = _token(user_id)

    with _connect("/api/v1/ws/chat/cookie", cookies={"aa_session": token}):
        pass


def test_the_authorization_header_authenticates_the_socket(monkeypatch, jwt_keys) -> None:
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))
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
