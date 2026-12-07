"""Third-round reconciliation controls: SoD, VAT domain, compare-and-swap."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.index import app
from src.middleware.auth import get_current_user
from src.services.reconciliation_service import (
    BankTransactionAlreadyMatchedError,
    ReconciliationService,
)
from src.validators.reconciliation import CreateAndMatchRequest

def _payload(**overrides) -> dict:
    values = {
        "bank_transaction_id": str(uuid.uuid4()),
        "description": "Office supplies",
        "debit_account_id": str(uuid.uuid4()),
        "credit_account_id": str(uuid.uuid4()),
        "amount": 5_000,
    }
    values.update(overrides)
    return values


def test_create_and_match_rejects_a_free_text_vat_rate() -> None:
    with pytest.raises(ValidationError):
        CreateAndMatchRequest(**_payload(vat_rate="twenty percent"))


def test_create_and_match_accepts_the_supported_vat_rates() -> None:
    for rate in ("20%", "5%", "0%", "exempt"):
        assert CreateAndMatchRequest(**_payload(vat_rate=rate)).vat_rate == rate


@pytest.mark.asyncio
async def test_a_bookkeeper_cannot_mint_a_reconciliation_entry() -> None:
    """Matching an existing draft stays bookkeeper; creating one is a posting."""
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="bookkeeper", is_active=True
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                f"/api/v1/reconciliation/{uuid.uuid4()}/create-and-match",
                json=_payload(),
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_a_second_match_loses_the_conditional_update() -> None:
    """rowcount 0 means another request already claimed the bank line."""
    db = AsyncMock()
    lost = MagicMock()
    lost.rowcount = 0
    db.execute.return_value = lost
    line = SimpleNamespace(id=uuid.uuid4(), status="imported")

    with pytest.raises(BankTransactionAlreadyMatchedError):
        await ReconciliationService._mark_reconciled(db, line, uuid.uuid4())
