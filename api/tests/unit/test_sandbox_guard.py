"""Contract F2 — the API sandbox guard.

Two questions are answered here, one per layer:

* ``is_blocked`` is the whole decision table — every method/path the contract
  refuses, and every adjacent one it must let through (reads, invoices,
  journals, contacts, bank imports, reconciliation, approvals, chat, the bug
  reporter). Patterns are anchored, so a prefix cannot swallow a neighbour.
* the middleware refuses *before* authentication, with the one fixed sentence,
  and is inert unless ``SANDBOX_MODE=1``.

The last group drives the real application: registration, the 403s, and an
allowed GET that still answers 200 — the contract's own examples.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.middleware.sandbox import (
    SANDBOX_DISABLED_DETAIL,
    SandboxGuardMiddleware,
    is_blocked,
)

ENTITY_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
INVOICE_ID = uuid.uuid4()

FORBIDDEN = {"detail": SANDBOX_DISABLED_DETAIL}


# ---------------------------------------------------------------------------
# The decision table — refused
# ---------------------------------------------------------------------------

BLOCKED = [
    # Company creation and administration.
    ("POST", "/api/v1/entities/"),
    ("POST", "/api/v1/entities"),
    ("PATCH", f"/api/v1/entities/{ENTITY_ID}"),
    ("DELETE", f"/api/v1/entities/{ENTITY_ID}"),
    ("POST", f"/api/v1/entities/{ENTITY_ID}/setup"),
    # Auth writes.
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/signup"),
    ("POST", "/api/v1/auth/users/"),
    ("POST", "/api/v1/auth/users"),
    ("PATCH", f"/api/v1/auth/users/{USER_ID}"),
    ("DELETE", f"/api/v1/auth/users/{USER_ID}"),
    # Global approval policy.
    ("PUT", "/api/v1/approval-settings/"),
    # MTD reaches HMRC.
    ("POST", "/api/v1/mtd/submit/1234567890"),
    ("PUT", "/api/v1/mtd/obligations/abc"),
    # Open banking, under the contract's name and the mounted one.
    ("POST", "/api/v1/open-banking/connect"),
    ("POST", "/api/v1/open-banking/accounts/1/sync"),
    ("POST", "/api/v1/bank/feeds/connect"),
    ("POST", f"/api/v1/bank/feeds/{uuid.uuid4()}/sync"),
    # Recurring schedules (writes only; GET is a read).
    ("POST", "/api/v1/recurring/"),
    ("POST", "/api/v1/recurring/invoices"),
    ("PATCH", "/api/v1/recurring/invoices/1"),
    ("DELETE", "/api/v1/recurring/invoices/1"),
    # Outbound invoice email.
    ("POST", f"/api/v1/invoices/{INVOICE_ID}/send"),
    # Global LLM config and the tool surface.
    ("POST", "/api/v1/chat/llm-config"),
    ("POST", "/api/v1/skills/reload"),
]


@pytest.mark.parametrize("method,path", BLOCKED)
def test_the_contract_writes_are_blocked(method: str, path: str) -> None:
    assert is_blocked(method, path) is True


def test_trailing_slashes_do_not_escape_the_guard() -> None:
    """The router declares ``/`` but chat-ui forwards the bare form."""
    for path in ("/api/v1/entities", "/api/v1/entities/"):
        assert is_blocked("POST", path) is True
    assert is_blocked("POST", "/api/v1/chat/llm-config/") is True
    assert is_blocked("POST", "/api/v1/skills/reload/") is True


# ---------------------------------------------------------------------------
# The decision table — allowed
# ---------------------------------------------------------------------------

ALLOWED = [
    # Reads are never refused — including the two the contract calls out.
    ("GET", "/api/v1/entities/"),
    ("GET", f"/api/v1/entities/{ENTITY_ID}"),
    ("GET", "/api/v1/entities/setup-options"),
    ("GET", f"/api/v1/entities/{ENTITY_ID}/tax-registrations"),
    ("GET", "/api/v1/mtd/obligations"),
    ("GET", "/api/v1/mtd/returns/1"),
    ("GET", "/api/v1/open-banking/providers"),
    ("GET", "/api/v1/bank/feeds/providers"),
    ("GET", f"/api/v1/bank/feeds/{uuid.uuid4()}/status"),
    ("GET", "/api/v1/recurring/invoices"),
    ("GET", "/api/v1/approval-settings/"),
    # Operational writes the demo exists to show.
    ("POST", "/api/v1/invoices/"),
    ("PATCH", f"/api/v1/invoices/{INVOICE_ID}"),
    ("POST", f"/api/v1/invoices/{INVOICE_ID}/approve"),
    ("POST", f"/api/v1/invoices/{INVOICE_ID}/reject"),
    ("POST", "/api/v1/bills/"),
    ("POST", "/api/v1/transactions/"),
    ("POST", "/api/v1/journals/"),
    ("POST", "/api/v1/contacts/"),
    ("PATCH", "/api/v1/contacts/1"),
    ("POST", "/api/v1/bank/import"),
    ("POST", "/api/v1/reconciliation/sessions"),
    ("POST", "/api/v1/approvals/"),
    ("POST", "/api/v1/approvals/1/approve"),
    ("POST", "/api/v1/documents/"),
    ("POST", "/api/v1/chat/"),
    ("POST", "/api/v1/orchestrator/message"),
    ("POST", "/api/v1/bug-reports/"),
    ("POST", "/api/v1/sandbox/redeem"),
    # Login is closed by chat-ui, not here: the contract lists register/users.
    ("POST", "/api/v1/auth/login"),
    # Anchoring: a prefix must not swallow a neighbour that merely starts
    # with the same characters.
    ("POST", "/api/v1/mtdx/filing"),
    ("POST", "/api/v1/entitiesx/"),
    ("POST", "/api/v1/recurringx"),
    ("POST", "/api/v1/open-bankingx/connect"),
    ("POST", "/api/v1/bank/feedsx/connect"),
    ("POST", "/api/v1/invoices/send"),
    # HEAD/OPTIONS are not writes.
    ("HEAD", "/api/v1/entities/"),
    ("OPTIONS", "/api/v1/entities/"),
]


@pytest.mark.parametrize("method,path", ALLOWED)
def test_everything_else_is_allowed(method: str, path: str) -> None:
    assert is_blocked(method, path) is False


def test_the_query_string_is_never_part_of_the_match() -> None:
    """The caller decides the path; a query cannot disguise a write."""
    assert is_blocked("POST", "/api/v1/entities/") is True
    assert is_blocked("GET", "/api/v1/entities/?name=x") is False


# ---------------------------------------------------------------------------
# The middleware itself
# ---------------------------------------------------------------------------


@pytest.fixture
def guard_app() -> TestClient:
    """A minimal app behind the guard: every method reaches one echo route."""
    test_app = FastAPI()
    test_app.add_middleware(SandboxGuardMiddleware)

    @test_app.api_route(
        "/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    )
    async def echo(rest: str) -> dict[str, str]:
        return {"status": "reached", "path": rest}

    return TestClient(test_app)


@pytest.fixture
def sandbox_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")


@pytest.fixture
def sandbox_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_MODE", raising=False)


def test_a_blocked_write_gets_the_contracts_sentence(
    guard_app: TestClient, sandbox_on: None
) -> None:
    resp = guard_app.post("/api/v1/entities/")

    assert resp.status_code == 403
    assert resp.json() == FORBIDDEN


def test_a_blocked_write_is_refused_for_every_listed_method(
    guard_app: TestClient, sandbox_on: None
) -> None:
    for method in ("post", "put", "patch", "delete"):
        resp = getattr(guard_app, method)(f"/api/v1/entities/{ENTITY_ID}")
        expected = 403 if method in ("patch", "delete") else 200
        assert resp.status_code == expected, method


def test_reads_pass_through_in_sandbox_mode(
    guard_app: TestClient, sandbox_on: None
) -> None:
    for path in (
        "/api/v1/entities/setup-options",
        f"/api/v1/entities/{ENTITY_ID}/tax-registrations",
        "/api/v1/bank/feeds/providers",
        "/api/v1/mtd/obligations",
        "/api/v1/recurring/invoices",
    ):
        resp = guard_app.get(path)
        assert resp.status_code == 200, path


def test_an_allowed_write_passes_through(
    guard_app: TestClient, sandbox_on: None
) -> None:
    assert guard_app.post("/api/v1/invoices/").status_code == 200
    assert guard_app.post("/api/v1/transactions/").status_code == 200
    assert guard_app.post("/api/v1/bug-reports/").status_code == 200


def test_nothing_is_blocked_outside_sandbox_mode(
    guard_app: TestClient, sandbox_off: None
) -> None:
    for method, path in BLOCKED:
        resp = guard_app.request(method, path)
        assert resp.status_code == 200, (method, path)


def test_only_the_exact_value_one_enables_the_guard(
    guard_app: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for value in ("0", "true", "yes", "", " 0 "):
        monkeypatch.setenv("SANDBOX_MODE", value)
        assert guard_app.post("/api/v1/entities/").status_code == 200, value
    monkeypatch.setenv("SANDBOX_MODE", " 1 ")
    assert guard_app.post("/api/v1/entities/").status_code == 403


# ---------------------------------------------------------------------------
# The real application — registration and end-to-end refusal
# ---------------------------------------------------------------------------


def test_the_guard_is_registered_on_the_application() -> None:
    assert SandboxGuardMiddleware in [m.cls for m in app.user_middleware]


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/v1/entities/"),
        ("PATCH", f"/api/v1/entities/{ENTITY_ID}"),
        ("DELETE", f"/api/v1/entities/{ENTITY_ID}"),
        ("POST", f"/api/v1/entities/{ENTITY_ID}/setup"),
        ("PUT", "/api/v1/approval-settings/"),
        ("POST", "/api/v1/auth/register"),
        ("POST", "/api/v1/auth/signup"),
        ("PATCH", f"/api/v1/auth/users/{USER_ID}"),
        ("POST", "/api/v1/mtd/submit/123"),
        ("POST", "/api/v1/bank/feeds/connect"),
        ("POST", "/api/v1/recurring/invoices"),
        ("POST", f"/api/v1/invoices/{INVOICE_ID}/send"),
        ("POST", "/api/v1/chat/llm-config"),
        ("POST", "/api/v1/skills/reload"),
    ],
)
def test_the_real_app_refuses_before_authentication(
    method: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No token, no database, no route validation — the guard answers first."""
    monkeypatch.setenv("SANDBOX_MODE", "1")
    app.dependency_overrides.clear()
    resp = TestClient(app).request(method, path, json={})
    assert resp.status_code == 403
    assert resp.json() == FORBIDDEN


def test_the_seed_secret_bypasses_the_guard_for_the_seed_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The nightly seed must create the three companies inside sandbox mode.

    A request without the secret still gets the guard's 403; one with the
    secret reaches the route (and then the normal 401 without a user token).
    """
    monkeypatch.setenv("SANDBOX_MODE", "1")
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", "seed-secret")
    app.dependency_overrides.clear()

    refused = TestClient(app).post("/api/v1/entities/", json={})
    allowed = TestClient(app).post(
        "/api/v1/entities/",
        json={},
        headers={"X-Sandbox-Seed-Secret": "seed-secret"},
    )

    assert refused.status_code == 403
    assert allowed.status_code == 401


def test_the_real_app_still_serves_an_allowed_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")
    db = AsyncMock()
    db.execute = AsyncMock(return_value=type("_Rows", (), {"all": lambda self: []})())
    app.dependency_overrides[get_db] = lambda: db
    try:
        resp = TestClient(app).get("/api/v1/entities/setup-options")
    finally:
        app.dependency_overrides.clear()
    assert resp.status_code == 200


def test_the_real_app_passes_login_outside_sandbox_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SANDBOX_MODE unset: the guard adds nothing to a normal install."""
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    app.dependency_overrides.clear()
    resp = TestClient(app).post("/api/v1/entities/", json={})
    # Reaches the route (401 unauthenticated), never the guard's 403.
    assert resp.status_code == 401
