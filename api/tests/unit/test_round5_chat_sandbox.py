"""Round 5 — chat, document and sandbox findings.

Covers the eight medium findings assigned to this workstream:

* 254e4b1f — the WebSocket ``?token=`` door is gone, not merely disabled;
* 50212717 — document OCR extract/confirm carry a bounded per-caller limit;
* 4e40e425 — a public provider URL must be https (the key is not sent in
  cleartext), while loopback/private http stays available;
* 4d9bfb21 — the sandbox seed bypass is scoped to the seed's own writes and
  fails closed for an unset/sample secret.

Findings ec8b4a99 (sandbox email hashing), eba492a5 (document magic bytes)
and e64cbd48 (trusted-proxy login bucket) were already remediated at HEAD;
the pinning tests at the end keep the mechanisms from regressing.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect
from starlette.requests import Request

from src.index import app
from src.middleware import sandbox as sandbox_middleware
from src.routes import chat as chat_routes
from src.routes import documents as document_routes
from src.services import llm_vault, login_throttle, sandbox_service
from src.services.document_service import (
    DocumentContentMismatchError,
    DocumentService,
)

ws_client = TestClient(app)

PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"


# ---------------------------------------------------------------------------
# Finding 254e4b1f — no WebSocket query-parameter token
# ---------------------------------------------------------------------------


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


def _patch_user(monkeypatch: pytest.MonkeyPatch, user: object) -> None:
    class _FakeDb:
        async def get(self, model: object, pk: object) -> object:
            return user

    async def _fake_get_db():
        yield _FakeDb()

    monkeypatch.setattr("src.config.database.get_db", _fake_get_db)


def _token(user_id: uuid.UUID) -> str:
    from src.services.auth_service import create_access_token

    return create_access_token(user_id, "owner")


def test_query_string_token_is_refused_even_when_the_env_asks(
    monkeypatch: pytest.MonkeyPatch, jwt_keys: str
) -> None:
    """``WS_ALLOW_QUERY_TOKEN=1`` is now a no-op.

    A bearer token in a URL reaches proxy access logs, browser history and
    ``Referer`` headers, so the ceiling is a close, not a configurable door.
    """
    monkeypatch.setenv("WS_ALLOW_QUERY_TOKEN", "1")
    user_id = uuid.uuid4()
    _patch_user(monkeypatch, SimpleNamespace(id=user_id, is_active=True))

    with pytest.raises(WebSocketDisconnect) as excinfo:
        with ws_client.websocket_connect(
            f"/api/v1/ws/chat/round5-query?token={_token(user_id)}"
        ):
            pass

    assert excinfo.value.code == 4401


def test_the_authenticator_no_longer_reads_query_parameters() -> None:
    """A structural pin: no code path may consult ``query_params`` again."""
    source = inspect.getsource(chat_routes._authenticate_websocket)
    assert "query_params" not in source
    assert "WS_ALLOW_QUERY_TOKEN" not in inspect.getsource(chat_routes)


# ---------------------------------------------------------------------------
# Finding 50212717 — bounded rate limit on OCR extract/confirm
# ---------------------------------------------------------------------------


def _http_request(
    *,
    path: str,
    token: str | None = "caller-token",
    peer: str = "203.0.113.9",
    forwarded: str | None = None,
) -> Request:
    raw = [(b"host", b"testserver")]
    if token is not None:
        raw.append((b"authorization", f"Bearer {token}".encode("utf-8")))
    if forwarded is not None:
        raw.append((b"x-forwarded-for", forwarded.encode("utf-8")))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": raw,
            "client": (peer, 12345),
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )


@pytest.fixture
def ocr_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCUMENT_OCR_RATE_LIMIT", "2")
    monkeypatch.setenv("DOCUMENT_OCR_RATE_LIMIT_WINDOW_SECONDS", "60")
    document_routes._ocr_windows.clear()
    try:
        yield
    finally:
        document_routes._ocr_windows.clear()


def test_ocr_extract_is_rate_limited_per_caller(ocr_limit: None) -> None:
    request = _http_request(path="/api/v1/documents/x/extract")

    document_routes._enforce_ocr_rate_limit(request)
    document_routes._enforce_ocr_rate_limit(request)

    with pytest.raises(HTTPException) as excinfo:
        document_routes._enforce_ocr_rate_limit(request)

    assert excinfo.value.status_code == 429
    assert "Retry-After" in excinfo.value.headers
    assert int(excinfo.value.headers["Retry-After"]) >= 1


def test_one_ocr_caller_cannot_consume_anothers_budget(ocr_limit: None) -> None:
    first = _http_request(path="/api/v1/documents/x/extract", token="token-a")
    second = _http_request(path="/api/v1/documents/y/extract", token="token-b")

    document_routes._enforce_ocr_rate_limit(first)
    document_routes._enforce_ocr_rate_limit(first)
    # A different bearer token has its own window and is not refused.
    document_routes._enforce_ocr_rate_limit(second)


def test_the_ocr_confirm_route_enforces_the_limit(ocr_limit: None) -> None:
    """Confirm shares the same budget, and the route calls the guard."""
    source = inspect.getsource(document_routes.confirm_extraction)
    assert "_enforce_ocr_rate_limit(request)" in source


def test_the_ocr_bucket_map_is_bounded(ocr_limit: None, monkeypatch) -> None:
    monkeypatch.setattr(document_routes, "OCR_RATE_LIMIT_MAX_BUCKETS", 3)
    for index in range(10):
        document_routes._enforce_ocr_rate_limit(
            _http_request(
                path="/api/v1/documents/x/extract", token=f"token-{index}"
            )
        )
    assert len(document_routes._ocr_windows) <= 3


# ---------------------------------------------------------------------------
# Finding 4e40e425 — no provider key over cleartext HTTP to a public host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://8.8.8.8/v1/chat/completions",
        "http://provider.example/v1/chat/completions",
        "http://[2001:4860:4860::8888]/v1",
    ],
)
def test_a_public_http_provider_url_is_refused(url: str) -> None:
    with pytest.raises(llm_vault.LLMTransportError, match="https"):
        llm_vault.validate_public_destination(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://8.8.8.8/v1",
        "https://provider.example/v1",
        "http://127.0.0.1:11434/v1",
        "http://localhost:11434/v1",
        "http://llm:8000/v1",
    ],
)
def test_https_public_and_explicitly_local_http_are_allowed(
    url: str, monkeypatch
) -> None:
    """Public https and operator-local http both remain usable."""
    monkeypatch.setattr(
        llm_vault, "resolve_addresses", lambda host, port: ("8.8.8.8",)
    )
    llm_vault.validate_public_destination(url)


@pytest.mark.asyncio
async def test_direct_mode_refuses_before_sending_the_key(monkeypatch) -> None:
    monkeypatch.delenv("LLM_VAULT_URL", raising=False)
    monkeypatch.delenv("DISABLE_EXTERNAL_EGRESS", raising=False)
    sent: list[httpx.Request] = []
    before = llm_vault._transport
    llm_vault._transport = httpx.MockTransport(
        lambda request: sent.append(request) or httpx.Response(200, text="{}")
    )
    try:
        with pytest.raises(llm_vault.LLMTransportError, match="https"):
            await llm_vault.post_chat(
                "http://8.8.8.8/v1/chat/completions",
                {"model": "x"},
                timeout=1,
                api_key="sk-must-not-leak",
            )
    finally:
        llm_vault._transport = before

    assert sent == []


@pytest.mark.asyncio
async def test_the_pinned_transport_also_refuses_public_http(monkeypatch) -> None:
    reached: list[httpx.Request] = []
    transport = llm_vault._PinnedAsyncTransport()
    transport._inner = httpx.MockTransport(
        lambda request: reached.append(request) or httpx.Response(200)
    )
    try:
        with pytest.raises(llm_vault.LLMTransportError, match="https"):
            async with httpx.AsyncClient(transport=transport) as client:
                await client.post("http://8.8.8.8/v1", json={})
    finally:
        await transport.aclose()

    assert reached == []


# ---------------------------------------------------------------------------
# Finding 4d9bfb21 — the sandbox seed bypass is scoped and fails closed
# ---------------------------------------------------------------------------


def _seed_request(method: str, path: str, secret: str | None) -> Request:
    raw = [(b"host", b"testserver")]
    if secret is not None:
        raw.append((b"x-sandbox-seed-secret", secret.encode("utf-8")))
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": raw,
            "client": ("203.0.113.9", 12345),
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )


@pytest.fixture
def seed_secret_env(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("SANDBOX_SEED_SECRET", raising=False)
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", "round5-strong-seed-secret")
    return "round5-strong-seed-secret"


def test_the_bypass_covers_only_the_seed_operations(seed_secret_env: str) -> None:
    entity_id = uuid.uuid4()
    for path in (
        "/api/v1/auth/register",
        "/api/v1/entities",
        "/api/v1/entities/",
        f"/api/v1/entities/{entity_id}/setup",
        f"/api/v1/entities/{entity_id}/setup/",
    ):
        request = _seed_request("POST", path, seed_secret_env)
        assert sandbox_middleware._seed_bypass(request) is True

    for method, path in (
        ("DELETE", f"/api/v1/entities/{entity_id}"),
        ("POST", "/api/v1/mtd/submit"),
        ("POST", "/api/v1/invoices/x/send"),
        ("PUT", "/api/v1/approval-settings"),
        ("POST", "/api/v1/skills/reload"),
    ):
        request = _seed_request(method, path, seed_secret_env)
        assert sandbox_middleware._seed_bypass(request) is False


def test_a_non_seed_write_is_still_403_through_the_middleware(
    seed_secret_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")
    response = TestClient(app).put(
        "/api/v1/approval-settings",
        json={},
        headers={"X-Sandbox-Seed-Secret": seed_secret_env},
    )
    assert response.status_code == 403


def test_an_unset_secret_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_SEED_SECRET", raising=False)
    monkeypatch.delenv("SANDBOX_REDEEM_SECRET", raising=False)
    request = _seed_request("POST", "/api/v1/entities/", "anything")
    assert sandbox_middleware.seed_secret() == ""
    assert sandbox_middleware._seed_bypass(request) is False


def test_a_sample_or_weak_secret_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SANDBOX_SEED_SECRET", raising=False)
    for sample in (
        "REPLACE_ME_sandbox_redeem_secret",
        "replace_me",
        "changeme",
        "secret",
    ):
        monkeypatch.setenv("SANDBOX_REDEEM_SECRET", sample)
        request = _seed_request("POST", "/api/v1/entities/", sample)
        assert sandbox_middleware.seed_secret() == ""
        assert sandbox_middleware._seed_bypass(request) is False


def test_the_dedicated_seed_secret_wins_over_the_redeem_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", "redeem-secret-value")
    monkeypatch.setenv("SANDBOX_SEED_SECRET", "dedicated-seed-secret")
    request = _seed_request("POST", "/api/v1/entities/", "dedicated-seed-secret")
    assert sandbox_middleware._seed_bypass(request) is True
    wrong = _seed_request("POST", "/api/v1/entities/", "redeem-secret-value")
    assert sandbox_middleware._seed_bypass(wrong) is False


# ---------------------------------------------------------------------------
# Already-remediated findings: regression pins
# ---------------------------------------------------------------------------


def test_sandbox_email_hash_is_a_versioned_hmac(monkeypatch) -> None:
    """Finding ec8b4a99 — no unsalted sha256 is produced when a key exists."""
    monkeypatch.setenv("SANDBOX_EMAIL_HASH_KEY", "unit-test-key")
    digest = sandbox_service.email_hash(" Visitor@Example.com ")

    assert digest.startswith("v2:")
    assert len(digest) <= 64
    assert digest == sandbox_service.email_hash("visitor@example.com")
    assert digest != sandbox_service.legacy_email_hash("visitor@example.com")

    monkeypatch.setenv("SANDBOX_EMAIL_HASH_KEY", "a-different-deployment-key")
    assert sandbox_service.email_hash("visitor@example.com") != digest


def test_document_bytes_must_match_the_declared_type() -> None:
    """Finding eba492a5 — the bytes decide, not the client's label."""
    DocumentService._verify_content(PDF, "application/pdf")
    with pytest.raises(DocumentContentMismatchError) as excinfo:
        DocumentService._verify_content(b"<script>alert(1)</script>", "application/pdf")
    assert excinfo.value.status_code == 422
    assert "text/html" not in DocumentService.SUPPORTED_TYPES


def test_login_bucket_ignores_xff_from_an_untrusted_peer(monkeypatch) -> None:
    """Finding e64cbd48 — a spoofed header cannot choose the throttle key."""
    monkeypatch.delenv("LOGIN_TRUSTED_PROXY_IPS", raising=False)
    request = _http_request(
        path="/api/v1/auth/login",
        token=None,
        peer="203.0.113.9",
        forwarded="198.51.100.7",
    )
    assert login_throttle.client_bucket(request) == "203.0.113.9"

    monkeypatch.setenv("LOGIN_TRUSTED_PROXY_IPS", "10.0.0.0/8")
    proxied = _http_request(
        path="/api/v1/auth/login",
        token=None,
        peer="10.1.2.3",
        forwarded="203.0.113.50, 198.51.100.7",
    )
    assert login_throttle.client_bucket(proxied) == "198.51.100.7"
