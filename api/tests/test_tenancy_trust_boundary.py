"""T7 trust boundary: login throttling, CORS, and the socket's declared access.

Three separate holes with one shape: a control that was *declared* or *assumed*
and never enforced. The tests are written against the real route and the real
app wherever that is possible, so the claim is about what ships and not about a
helper.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.middleware.cors import CORS_ORIGINS_ENV, CorsSettings, cors_settings
from src.middleware.permissions import clear_would_be_denials, denials
from src.middleware.throttle import (
    DEFAULT_WINDOW_SECONDS,
    LoginThrottle,
    client_address,
    login_keys,
    login_throttle,
)

ACME_PAIR = "pair:10.0.0.1|acme@example.com"
ACME_IP = "ip:10.0.0.1"


@pytest.fixture(autouse=True)
def _clean_limits(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("LOGIN_THROTTLE_ENABLED", raising=False)
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    login_throttle.reset()
    clear_would_be_denials()
    yield
    login_throttle.reset()
    clear_would_be_denials()


# ---------------------------------------------------------------------------
# Login throttle -- the counter
# ---------------------------------------------------------------------------


def test_allows_under_the_limit_and_refuses_at_it() -> None:
    throttle = LoginThrottle(max_failures=3, window_seconds=60, clock=lambda: 1_000.0)
    keys = login_keys(address="10.0.0.1", email="acme@example.com")

    for _ in range(3):
        assert throttle.check(keys).allowed
        throttle.record_failure(keys)

    decision = throttle.check(keys)
    assert not decision.allowed
    assert 0 < decision.retry_after <= 60
    assert decision.detail


def test_a_success_does_not_count_against_its_own_limit() -> None:
    """A pair key counts failures only; the success itself is not an attempt."""
    throttle = LoginThrottle(max_failures=2, window_seconds=60, clock=lambda: 1_000.0)
    pair = (ACME_PAIR,)

    throttle.record_failure(pair)
    throttle.record_success(pair)
    throttle.record_failure(pair)

    # One live failure, limit is two.
    assert throttle.check(pair).allowed


def test_success_clears_the_pair_but_not_the_client() -> None:
    """Proving you know one password says nothing about the other accounts
    the same client is trying -- that is the credential-stuffing signature."""
    throttle = LoginThrottle(max_failures=2, window_seconds=60, clock=lambda: 1_000.0)
    first = login_keys(address="10.0.0.1", email="acme@example.com")
    second = login_keys(address="10.0.0.1", email="beta@example.com")

    throttle.record_failure(first)
    throttle.record_failure(second)  # the client now has two failures
    throttle.record_success(first)

    assert throttle.check((first[0],)).allowed          # pair cleared
    assert not throttle.check((second[1],)).allowed     # client still at the limit


def test_one_client_cannot_stuff_many_accounts() -> None:
    """The per-pair key never notices this attack; the per-client key must."""
    throttle = LoginThrottle(max_failures=3, window_seconds=60, clock=lambda: 1_000.0)

    for index in range(3):
        keys = login_keys(address="10.0.0.1", email=f"user{index}@example.com")
        assert throttle.check(keys).allowed
        throttle.record_failure(keys)

    fresh_email = login_keys(address="10.0.0.1", email="new@example.com")
    assert not throttle.check(fresh_email).allowed


def test_the_window_expires() -> None:
    now = [1_000.0]
    throttle = LoginThrottle(max_failures=1, window_seconds=60, clock=lambda: now[0])
    keys = login_keys(address="10.0.0.1", email="acme@example.com")

    throttle.record_failure(keys)
    assert not throttle.check(keys).allowed

    now[0] += 61.0
    assert throttle.check(keys).allowed


def test_the_table_is_bounded() -> None:
    """An attacker chooses the email, so they choose the key: it must not grow."""
    throttle = LoginThrottle(
        max_failures=1, window_seconds=60, max_keys=10, clock=lambda: 1_000.0
    )
    for index in range(50):
        throttle.record_failure(login_keys(address="10.0.0.1", email=f"u{index}@x.com"))

    assert throttle.tracked_keys() <= 10


def test_a_failure_against_an_unknown_address_is_indistinguishable() -> None:
    """No account-existence oracle: same counters, same refusal."""
    throttle = LoginThrottle(max_failures=1, window_seconds=60, clock=lambda: 1_000.0)
    known = login_keys(address="10.0.0.1", email="real@example.com")
    unknown = login_keys(address="10.0.0.1", email="nobody@example.com")

    throttle.record_failure(known)
    throttle.record_failure(unknown)

    assert not throttle.check(known).allowed
    # The client-wide key is what refuses the second address, so the refusal is
    # the same shape regardless of whether the address exists.
    assert not throttle.check(unknown).allowed


def test_the_key_is_case_insensitive_on_the_email() -> None:
    a = login_keys(address="10.0.0.1", email="Acme@Example.com")
    b = login_keys(address="10.0.0.1", email=" acme@example.com ")
    assert a == b


def test_throttling_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOGIN_THROTTLE_ENABLED", "0")
    throttle = LoginThrottle(max_failures=1, window_seconds=60, clock=lambda: 1_000.0)
    keys = login_keys(address="10.0.0.1", email="acme@example.com")

    for _ in range(20):
        throttle.record_failure(keys)
    assert throttle.check(keys).allowed


def test_an_invalid_limit_is_an_error_not_a_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.middleware.throttle import login_throttle_from_env

    monkeypatch.setenv("LOGIN_THROTTLE_MAX_FAILURES", "lots")
    with pytest.raises(ValueError, match="LOGIN_THROTTLE_MAX_FAILURES"):
        login_throttle_from_env()


def test_the_default_window_is_fifteen_minutes() -> None:
    assert DEFAULT_WINDOW_SECONDS == 15 * 60


# ---------------------------------------------------------------------------
# Which key the client gets
# ---------------------------------------------------------------------------


def test_forwarded_for_is_ignored_by_default() -> None:
    """It is client-supplied: honouring it lets an attacker rotate the key."""
    assert client_address({"x-forwarded-for": "1.2.3.4"}, "10.0.0.1") == "10.0.0.1"


def test_forwarded_for_is_honoured_only_when_a_proxy_is_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    assert client_address({"x-forwarded-for": "1.2.3.4, 10.0.0.9"}, "10.0.0.1") == "1.2.3.4"


# ---------------------------------------------------------------------------
# The real login route answers 429
# ---------------------------------------------------------------------------


def _login_app() -> FastAPI:
    from src.config.database import get_db
    from src.middleware.permissions import PermissionRoute
    from src.routes.auth import router as auth_router

    async def _no_db() -> Any:
        yield None

    app = FastAPI()
    app.router.route_class = PermissionRoute
    app.include_router(auth_router)
    app.dependency_overrides[get_db] = _no_db
    return app


def test_the_real_login_route_refuses_after_repeated_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Against the shipping route, not a helper: the counter must be wired in."""
    from src.services.auth_service import AuthService, InvalidCredentialsError

    async def always_reject(*args: Any, **kwargs: Any) -> Any:
        raise InvalidCredentialsError()

    monkeypatch.setattr(AuthService, "authenticate", always_reject)
    monkeypatch.setattr(login_throttle, "_max_failures", 3)

    client = TestClient(_login_app())
    body = {"email": "acme@example.com", "password": "wrong"}

    for _ in range(3):
        assert client.post("/api/v1/auth/login", json=body).status_code == 401

    refused = client.post("/api/v1/auth/login", json=body)
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    assert "Too many" in refused.json()["detail"]


def test_a_successful_login_clears_the_pair_counter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from src.models.user import User
    from src.services.auth_service import AuthService, InvalidCredentialsError

    now = datetime.now(UTC)
    user = User(
        id="2a1c1f70-0000-4000-8000-000000000000",
        email="acme@example.com",
        hashed_password="x",
        display_name="A",
        role="owner",
        is_active=True,
        created_at=now,
        updated_at=now,
    )

    state = {"fail": True}

    async def sometimes(*args: Any, **kwargs: Any) -> Any:
        if state["fail"]:
            raise InvalidCredentialsError()
        return user

    monkeypatch.setattr(AuthService, "authenticate", sometimes)
    monkeypatch.setattr(login_throttle, "_max_failures", 2)
    # No JWT keypair in the test environment; the token itself is not under test.
    monkeypatch.setattr("src.routes.auth.create_access_token", lambda *a, **k: "token")

    client = TestClient(_login_app())
    body = {"email": "acme@example.com", "password": "x"}

    client.post("/api/v1/auth/login", json=body)
    state["fail"] = False
    assert client.post("/api/v1/auth/login", json=body).status_code == 200

    # The pair counter is clear; the client-wide one is not, by design.
    state["fail"] = True
    assert client.post("/api/v1/auth/login", json=body).status_code == 401


# ---------------------------------------------------------------------------
# CORS -- `*` must not carry credentials
# ---------------------------------------------------------------------------


def test_wildcard_without_an_allowlist_carries_no_credentials() -> None:
    settings = cors_settings("")
    assert settings == CorsSettings(allow_origins=["*"], allow_credentials=False)
    assert settings.is_wildcard


def test_an_explicit_allowlist_may_carry_credentials() -> None:
    settings = cors_settings("https://app.example, https://admin.example")
    assert settings.allow_origins == ["https://app.example", "https://admin.example"]
    assert settings.allow_credentials is True
    assert not settings.is_wildcard


def test_the_shipped_app_never_pairs_wildcard_with_credentials() -> None:
    """The regression guard: this is the pairing that made `*` echo the origin.

    Asserted against the middleware the application actually installs, not
    against the helper -- a helper agreeing with itself would prove nothing.
    """
    from starlette.middleware.cors import CORSMiddleware

    from src.index import app

    cors_entries = [entry for entry in app.user_middleware if entry.cls is CORSMiddleware]
    assert len(cors_entries) == 1

    options = cors_entries[0].kwargs
    wildcard = options["allow_origins"] == ["*"]
    assert not (wildcard and options["allow_credentials"]), options


def test_cors_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CORS_ORIGINS_ENV, "https://only.example")
    assert cors_settings().allow_origins == ["https://only.example"]
    monkeypatch.delenv(CORS_ORIGINS_ENV)
    assert cors_settings().allow_origins == ["*"]


# ---------------------------------------------------------------------------
# The chat socket's declared module/access
# ---------------------------------------------------------------------------


def _user(role: str) -> Any:
    from src.models.user import User

    now = datetime.now(UTC)
    return User(
        id="3a1c1f70-0000-4000-8000-000000000000",
        email=f"{role}@example.com",
        hashed_password="x",
        display_name=role,
        role=role,
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def test_the_socket_is_permitted_for_every_real_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """`chat` read is `viewer` -- the lowest role -- so this refuses nobody today.

    That is worth asserting rather than leaving implied: the value of the change
    is that the declaration is no longer a lie, and that raising the required
    level later will actually take effect.
    """
    from src.routes.chat import _websocket_permitted

    monkeypatch.setenv("PERMISSION_MODE", "enforce")
    for role in ("owner", "admin", "accountant", "bookkeeper", "viewer"):
        assert _websocket_permitted(_user(role)) is True


def test_the_socket_refuses_a_role_the_matrix_does_not_know(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown role must fail closed, not pass because the level is low."""
    from src.routes.chat import _websocket_permitted

    monkeypatch.setenv("PERMISSION_MODE", "enforce")
    assert _websocket_permitted(_user("auditor")) is False


def test_the_socket_records_but_allows_in_log_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.routes.chat import _websocket_permitted

    monkeypatch.setenv("PERMISSION_MODE", "log")
    assert _websocket_permitted(_user("auditor")) is True
    assert [d.module for d in denials()] == ["chat"]
    assert denials()[0].role == "auditor"


def test_the_socket_adds_nothing_in_off_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.routes.chat import _websocket_permitted

    monkeypatch.setenv("PERMISSION_MODE", "off")
    assert _websocket_permitted(_user("auditor")) is True
    assert denials() == ()


# ---------------------------------------------------------------------------
# Documents: the reversed decision, and `enforce` actually armed
# ---------------------------------------------------------------------------

#: The documents table as the ORM sees it.  SQLite cannot render the Postgres
#: UUID/JSONB types, so the physical table is spelled out here (the same
#: pattern as the invoice/FX worlds); the columns and their nullability match
#: ``src/models/document.py``.
_DOCUMENTS_DDL = """
CREATE TABLE IF NOT EXISTS documents (
    id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
    entity_id CHAR(36),
    filename VARCHAR(255) NOT NULL,
    content_type VARCHAR(127) NOT NULL,
    file_size INTEGER NOT NULL,
    minio_key VARCHAR(512) NOT NULL,
    content BLOB,
    content_sha256 VARCHAR(64),
    transaction_id CHAR(36),
    invoice_id CHAR(36),
    status VARCHAR(20) NOT NULL DEFAULT 'uploaded',
    extraction_data TEXT,
    confidence_score FLOAT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


async def test_documents_are_entity_scoped_and_enforce_is_armed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T7 §5's tenant-wide decision is reversed; ``enforce`` is provable here.

    ``Document`` was ``EntityScoped`` while all six document routes declared
    ``scope="tenant"``: nothing bound an entity, ``list_documents`` issued
    ``select(Document)`` with no predicate, and ``ENTITY_SCOPE_MODE=enforce``
    would have raised on every document route.  That was the last *known*
    blocker to arming the mode.

    The owner reversed it (2026-12-03): a document belongs to one company.
    This test asserts the new decision the way the old one was asserted --
    against the real manifest, the real routes, the real binding and a real
    (SQLite) database -- so the claim is about what ships:

    * all six routes declare ``entity:required`` (no route keeps tenant scope);
    * with ``enforce`` and a bound scope, upload, list and get succeed, and the
      uploaded row carries that entity;
    * another entity's document is a 404 on every read route and absent from
      the list -- not a 200;
    * a document read with NO scope bound raises ``UnscopedQuery``.  That is
      the tripwire being *armed*, not merely quiet: without it the first three
      claims would hold in ``log`` mode too, where nothing is refused.
    """
    import json
    import uuid
    from pathlib import Path

    import httpx
    from sqlalchemy import event, select, text
    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        async_sessionmaker,
        create_async_engine,
    )
    from sqlalchemy.pool import StaticPool

    from src.config.database import get_db
    from src.index import app
    from src.models.document import Document
    from src.services.document_service import DocumentService
    from src.tenancy.context import ENTITY_HEADER
    from src.tenancy.scope_enforcement import (
        EntityScoped,
        UnscopedQuery,
        current_entity_scope,
        entity_scope,
    )

    assert issubclass(Document, EntityScoped), "the model is entity-scoped"

    manifest = json.loads(
        (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "route_manifest.json")
        .read_text()
    )
    routes = manifest["routes"] if isinstance(manifest, dict) else manifest
    document_routes = [route for route in routes if "/documents" in route["path"]]
    document_scopes = {route["scope"] for route in document_routes}
    assert document_scopes == {"entity:required"}, document_scopes
    assert len(document_routes) == 6, document_routes

    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    entity_a, entity_b = uuid.uuid4(), uuid.uuid4()

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_random_uuid(dbapi_conn: Any, _record: Any) -> None:
        # The model's server default is ``gen_random_uuid()``; SQLite has no
        # such function, and the tests run the real DDL defaults.
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        await conn.execute(text(_DOCUMENTS_DDL))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        # Another company's document, created through the real service.
        with entity_scope(entity_b):
            other = await DocumentService.upload_document(
                db, b"%PDF-1.4 another company's bill", "other.pdf", "application/pdf"
            )
        other_id = str(other.document.id)

        # The tripwire, with nothing bound: a read is not merely unfiltered.
        assert current_entity_scope.get() is None
        with pytest.raises(UnscopedQuery):
            await DocumentService.get_document(db, other.document.id)

        app.dependency_overrides[get_db] = lambda: db
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                headers = {ENTITY_HEADER: str(entity_a)}
                uploaded = await client.post(
                    "/api/v1/documents/upload",
                    files={"file": ("receipt.jpg", b"fake-jpeg-data", "image/jpeg")},
                    headers=headers,
                )
                assert uploaded.status_code == 201, uploaded.text
                own_id = uploaded.json()["document"]["id"]

                own = await client.get(
                    f"/api/v1/documents/{own_id}", headers=headers
                )
                assert own.status_code == 200, own.text

                listed = await client.get("/api/v1/documents/", headers=headers)
                assert listed.status_code == 200, listed.text
                assert listed.json()["total"] == 1, listed.text
                assert {item["id"] for item in listed.json()["items"]} == {own_id}

                # Every read route answers the other entity's id with 404.
                crosses = (
                    ("GET", f"/api/v1/documents/{other_id}"),
                    ("GET", f"/api/v1/documents/{other_id}/download"),
                    ("POST", f"/api/v1/documents/{other_id}/extract"),
                    ("POST", f"/api/v1/documents/{other_id}/confirm"),
                )
                for method, path in crosses:
                    response = await client.request(
                        method, path, headers=headers, json={}
                    )
                    assert response.status_code == 404, (
                        method,
                        path,
                        response.status_code,
                        response.text,
                    )

                # The same routes still work for this entity's own document.
                download = await client.get(
                    f"/api/v1/documents/{own_id}/download", headers=headers
                )
                assert download.status_code == 200
                assert download.content == b"fake-jpeg-data"
        finally:
            app.dependency_overrides.pop(get_db, None)

        with entity_scope(entity_a):
            stored = (
                await db.execute(select(Document).where(Document.id == uuid.UUID(own_id)))
            ).scalar_one()
        assert stored.entity_id == entity_a

    await engine.dispose()

