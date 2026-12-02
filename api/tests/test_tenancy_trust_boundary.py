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
# The one deliberate scope mismatch, pinned
# ---------------------------------------------------------------------------


def test_documents_are_tenant_scoped_and_that_blocks_enforce() -> None:
    """A mismatch that is a decision, recorded where it cannot drift.

    ``Document`` is ``EntityScoped``, but the document routes declare
    ``scope="tenant"`` so no entity is bound, and ``list_documents`` issues
    ``select(Document)`` with no entity predicate.  Under
    ``ENTITY_SCOPE_MODE=enforce`` those statements raise.

    The decision (``T7-trust-boundary.md`` §5) is that documents stay
    tenant-wide: a document is uploaded before it is assigned to a company, and
    filtering the list by entity would hide the unattributed uploads the reviewer
    needs to see.  This test exists so the mismatch is visible in the suite
    rather than only in prose, and so that reclassifying the routes without
    revisiting the contract fails here.
    """
    import json
    from pathlib import Path

    from src.models.document import Document
    from src.tenancy.scope_enforcement import EntityScoped

    assert issubclass(Document, EntityScoped), "the model is entity-scoped"

    manifest = json.loads(
        (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "route_manifest.json")
        .read_text()
    )
    routes = manifest["routes"] if isinstance(manifest, dict) else manifest
    document_scopes = {
        route["scope"] for route in routes if "/documents" in route["path"]
    }

    assert document_scopes == {"tenant"}, document_scopes
