"""F63-4 F — MTD is a UK fact.

The defect: ``routes/mtd.py`` had no entity scope at all, so a US company was
served the UK 9-box return and HMRC routes as if they applied. A non-GB
active entity is now a 409 BEFORE any HMRC call or obligation read; no entity
(legacy global mode) is untouched, because that book is a UK one.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.validators.mtd import ObligationResponse, SubmitResponse

RETURN_ID = uuid.uuid4()

SAMPLE_SUBMIT = {
    "vat_return_id": str(RETURN_ID),
    "submission_id": "BANK",
    "correlation_id": "corr-test-123",
    "status": "accepted",
    "processing_date": "2026-06-27T12:00:00Z",
    "form_bundle_number": "123456789012",
    "payment_indicator": "BANK",
    "charge_ref_number": "XDVAT1234567",
}


class _Result:
    def __init__(self, entities: list) -> None:
        self._entities = entities

    def scalars(self) -> "_Result":
        return self

    def all(self) -> list:
        return self._entities


def _client(entity) -> TestClient:
    """A client whose session resolves the given active entity (or none)."""

    class _Db:
        async def execute(self, *args, **kwargs) -> _Result:
            return _Result([entity] if entity is not None else [])

    async def fake_db():
        yield _Db()

    app.dependency_overrides[get_db] = fake_db
    return TestClient(app)


def _entity(jurisdiction: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        jurisdiction=jurisdiction,
        is_active=True,
    )


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)


# ---------------------------------------------------------------------------
# A US entity is refused, and HMRC is never touched
# ---------------------------------------------------------------------------


def test_obligations_for_a_us_entity_is_a_409() -> None:
    client = _client(_entity("US", "Acme Inc"))
    with patch(
        "src.routes.mtd.MtdService.get_obligations", new_callable=AsyncMock
    ) as mock_obligations:
        response = client.get("/api/v1/mtd/obligations")

    assert response.status_code == 409
    assert (
        response.json()["detail"]
        == "MTD is a UK service; entity Acme Inc is US"
    )
    mock_obligations.assert_not_called()


def test_submit_for_a_us_entity_is_a_409_and_calls_no_hmrc_service() -> None:
    client = _client(_entity("US", "Acme Inc"))
    with patch(
        "src.routes.mtd.MtdService.submit_vat_return", new_callable=AsyncMock
    ) as mock_submit:
        response = client.post(f"/api/v1/mtd/submit/{RETURN_ID}")

    assert response.status_code == 409
    assert "MTD is a UK service" in response.json()["detail"]
    mock_submit.assert_not_called()


def test_test_connection_for_a_us_entity_is_a_409() -> None:
    client = _client(_entity("US", "Acme Inc"))
    with patch(
        "src.routes.mtd.MtdService.test_connection", new_callable=AsyncMock
    ) as mock_connection:
        response = client.get("/api/v1/mtd/test-connection")

    assert response.status_code == 409
    mock_connection.assert_not_called()


def test_submission_status_for_a_us_entity_is_a_409() -> None:
    client = _client(_entity("US", "Acme Inc"))
    with patch(
        "src.routes.mtd.MtdService.get_submission_status",
        new_callable=AsyncMock,
    ) as mock_status:
        response = client.get("/api/v1/mtd/submissions/BANK")

    assert response.status_code == 409
    mock_status.assert_not_called()


# ---------------------------------------------------------------------------
# A GB entity still reaches the service
# ---------------------------------------------------------------------------


def test_obligations_for_a_gb_entity_reaches_the_service() -> None:
    client = _client(_entity("GB", "Acme Ltd"))
    expected = ObligationResponse.model_validate(
        {
            "obligations": [
                {
                    "period_key": "#001",
                    "start": "2026-01-01",
                    "end": "2026-03-31",
                    "due": "2026-05-07",
                    "status": "O",
                }
            ]
        }
    )
    with patch(
        "src.routes.mtd.MtdService.get_obligations",
        new_callable=AsyncMock,
        return_value=expected,
    ) as mock_obligations:
        response = client.get("/api/v1/mtd/obligations")

    assert response.status_code == 200
    mock_obligations.assert_awaited_once()


def test_submit_for_a_gb_entity_reaches_the_service() -> None:
    client = _client(_entity("GB", "Acme Ltd"))
    expected = SubmitResponse(**SAMPLE_SUBMIT)
    with patch(
        "src.routes.mtd.MtdService.submit_vat_return",
        new_callable=AsyncMock,
        return_value=expected,
    ) as mock_submit:
        response = client.post(f"/api/v1/mtd/submit/{RETURN_ID}")

    assert response.status_code == 200
    mock_submit.assert_awaited_once()


# ---------------------------------------------------------------------------
# No entity is the legacy global book — a UK one — and stays permitted
# ---------------------------------------------------------------------------


def test_no_entity_keeps_the_legacy_behaviour() -> None:
    client = _client(None)
    expected = ObligationResponse.model_validate({"obligations": []})
    with patch(
        "src.routes.mtd.MtdService.get_obligations",
        new_callable=AsyncMock,
        return_value=expected,
    ) as mock_obligations:
        response = client.get("/api/v1/mtd/obligations")

    assert response.status_code == 200
    mock_obligations.assert_awaited_once()


def test_the_detail_names_the_entity_and_its_jurisdiction() -> None:
    client = _client(_entity("DE", "Muster GmbH"))
    response = client.get("/api/v1/mtd/obligations")
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "MTD is a UK service; entity Muster GmbH is DE"
    )
