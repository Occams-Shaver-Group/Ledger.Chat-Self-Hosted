"""Unit tests for the Formance mirror outbox routes (Finding 17)."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

# Ensure DATABASE_URL is set before src.config.database is imported
os.environ["DATABASE_URL"] = "postgresql+asyncpg://test:test@localhost:5432/test_db"

from src.index import app
from src.validators.ledger_outbox import LedgerOutboxEntry

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


def _entry(**overrides) -> LedgerOutboxEntry:
    defaults = {
        "id": uuid.uuid4(),
        "transaction_id": uuid.uuid4(),
        "ledger": "main",
        "reference": "JE-2026-0001",
        "status": "pending",
        "attempts": 2,
        "last_error": "connection refused",
        "next_attempt_at": NOW,
        "sent_at": None,
        "created_at": NOW,
    }
    defaults.update(overrides)
    return LedgerOutboxEntry(**defaults)


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI TestClient (auth is overridden in conftest)."""
    return TestClient(app)


def test_list_outbox_returns_rows_and_total(client: TestClient) -> None:
    with patch(
        "src.routes.ledger_outbox.LedgerOutboxService.list_entries",
        new_callable=AsyncMock,
    ) as mock_list:
        mock_list.return_value = ([_entry()], 1)

        response = client.get("/api/v1/ledger-outbox")

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["items"][0]["status"] == "pending"
    assert data["items"][0]["attempts"] == 2


def test_list_outbox_filters_by_status(client: TestClient) -> None:
    with patch(
        "src.routes.ledger_outbox.LedgerOutboxService.list_entries",
        new_callable=AsyncMock,
    ) as mock_list:
        mock_list.return_value = ([], 0)

        response = client.get("/api/v1/ledger-outbox?status=failed")

    assert response.status_code == 200
    assert mock_list.await_args.kwargs["status"] == "failed"


def test_replay_outbox_reports_counts(client: TestClient) -> None:
    with patch(
        "src.routes.ledger_outbox.LedgerOutboxService.replay_pending",
        new_callable=AsyncMock,
    ) as mock_replay:
        mock_replay.return_value = {"sent": 2, "retried": 1, "failed": 0}

        response = client.post("/api/v1/ledger-outbox/replay")

    assert response.status_code == 200
    assert response.json() == {"sent": 2, "retried": 1, "failed": 0}
    assert mock_replay.await_args.kwargs["limit"] == 50
