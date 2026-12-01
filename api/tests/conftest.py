"""Test configuration and shared fixtures."""

import os
import uuid
from datetime import datetime, timezone

import pytest

# Set DATABASE_URL in environ BEFORE any imports from src.config.database.
# The get_engine() function reads directly from os.environ at call time
# (not at module-import time), so this works for all test files.
os.environ["DATABASE_URL"] = "postgresql+asyncpg://test:test@localhost:5432/test_db"

# Durable chat memory defaults to the database in production; in tests it is
# off unless a test selects a backend, so no test opens a connection just to
# remember a turn.
os.environ.setdefault("MEMORY_BACKEND", "none")

from src.models.account import Account

NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def sample_account() -> Account:
    """Return an Account instance with sample data."""
    return Account(
        id=uuid.uuid4(),
        code="1000",
        name="Bank Current Account",
        category="Asset",
        type="Bank",
        vat_rate=None,
        parent_id=None,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def sample_account_dict() -> dict:
    """Return sample account data as a dict for API requests."""
    return {
        "code": "5210",
        "name": "Marketing Expenses",
        "category": "Expense",
        "type": "Expense",
        "vat_rate": "20%",
    }


@pytest.fixture
def sample_account_response_dict() -> dict:
    """Return sample account response data as a dict."""
    return {
        "id": str(uuid.uuid4()),
        "code": "1000",
        "name": "Bank Current Account",
        "category": "Asset",
        "type": "Bank",
        "vat_rate": None,
        "parent_id": None,
        "is_active": True,
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }

@pytest.fixture(autouse=True)
def _authenticated_by_default():
    """Every API router now requires a user; tests get a fake owner.

    Tests that exercise the real dependency override it themselves — this
    fixture only installs a default and restores whatever was there.
    """
    from types import SimpleNamespace

    from src.index import app
    from src.middleware.auth import get_current_user

    sentinel = object()
    previous = app.dependency_overrides.get(get_current_user, sentinel)
    if previous is sentinel:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            id=uuid.uuid4(),
            email="test-owner@example.com",
            role="owner",
            is_active=True,
        )
    try:
        yield
    finally:
        if previous is sentinel:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous


@pytest.fixture(autouse=True)
def _chat_gate_passes_by_default(monkeypatch):
    """Route unit tests must not call JEV.

    F66 put the chat gate (a JEV decision call) in front of
    ``/orchestrator/message`` and ``/orchestrator/document``.  The route
    suites test the ROUTE's mapping — preview, answer, 422, 409 — never the
    gate, so without this stub they require a configured JEV broker and fail
    ``503 security_check_unavailable`` on a clean machine (the gate's own
    behaviour is tested in ``test_chat_gate_service.py`` and
    ``test_egress_policy.py``, which call the service directly).  A test that
    wants the gate answers can still patch ``screen_message`` itself.
    """
    from src.routes import orchestrator as orchestrator_routes
    from src.services.chat_gate_service import ChatScreening, REQUEST_TX

    async def _screen_as_transaction(_text: str) -> ChatScreening:
        return ChatScreening(request_type=REQUEST_TX, injection_score=None)

    async def _injection_passes(_text: str) -> float:
        return 0.0

    monkeypatch.setattr(
        orchestrator_routes, "screen_message", _screen_as_transaction
    )
    monkeypatch.setattr(
        orchestrator_routes, "screen_injection", _injection_passes
    )
