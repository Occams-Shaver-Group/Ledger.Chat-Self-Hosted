"""F63-4b sections B/D — the tax return routes.

The shapes, the 409 in both directions (a US entity on the VAT summary, a GB
entity on the sales-tax return), the 422 for a reversed period, and the
remittance refusals. Entity resolution itself is the F19 rule every scoped
route uses; these tests hand the route its entity.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.services.bank_service import BankService
from src.services.tax_return_service import TaxReturnService
from src.validators.bank import BankAccountResponse
from src.validators.tax_return import (
    SalesTaxReturnResponse,
    SalesTaxReturnRow,
    VatSummaryResponse,
    VatSummaryRow,
)

ENTITY_ID = uuid.uuid4()
PERIOD_START = "2026-10-01"
PERIOD_END = "2026-12-31"


def _us_entity() -> SimpleNamespace:
    return SimpleNamespace(
        id=ENTITY_ID,
        name="Widgets Inc",
        tax_system="sales_tax",
        jurisdiction="US",
        currency="USD",
    )


def _gb_entity() -> SimpleNamespace:
    return SimpleNamespace(
        id=ENTITY_ID,
        name="Widgets Ltd",
        tax_system="vat",
        jurisdiction="GB",
        currency="GBP",
    )


def _return(tax_collected: int = 7250) -> SalesTaxReturnResponse:
    return SalesTaxReturnResponse(
        entity_id=ENTITY_ID,
        period_start=date(2026, 10, 1),
        period_end=date(2026, 12, 31),
        rows=[
            SalesTaxReturnRow(
                tax_jurisdiction_id=uuid.uuid4(),
                country="US",
                state="OH",
                label="Ohio (state + local, blended)",
                rate_bp=725,
                taxable_net=100000,
                tax_collected=tax_collected,
                invoice_count=3,
                credit_note_count=1,
            )
        ],
        total_tax_collected=tax_collected,
        total_taxable_net=100000,
    )


def _bank_account(
    account_id: uuid.UUID, name: str, *, is_active: bool = True
) -> BankAccountResponse:
    """The REAL response type ``BankService`` answers with."""
    return BankAccountResponse(
        id=account_id,
        name=name,
        currency="USD",
        opening_balance=0,
        current_balance=0,
        is_active=is_active,
        created_at=datetime(2026, 6, 27, 12, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 6, 27, 12, 0, tzinfo=timezone.utc),
    )


@pytest.fixture
def client() -> TestClient:    return TestClient(app)


@pytest.fixture(autouse=True)
def _clean_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)


def _wire(monkeypatch, entity, db=None):
    """Give the route a session and the single active entity it resolves."""
    app.dependency_overrides[get_db] = lambda: db or AsyncMock()
    monkeypatch.setattr(
        "src.routes.tax.get_active_entity", AsyncMock(return_value=entity)
    )


# ---------------------------------------------------------------------------
# B — the US return shape
# ---------------------------------------------------------------------------


def test_sales_tax_return_shape(client: TestClient, monkeypatch) -> None:
    _wire(monkeypatch, _us_entity())
    monkeypatch.setattr(
        TaxReturnService, "sales_tax_return", AsyncMock(return_value=_return())
    )

    response = client.get(
        "/api/v1/tax/sales-tax-return",
        params={"period_start": PERIOD_START, "period_end": PERIOD_END},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["entity_id"] == str(ENTITY_ID)
    assert body["period_start"] == PERIOD_START
    assert body["period_end"] == PERIOD_END
    assert body["total_tax_collected"] == 7250
    assert body["total_taxable_net"] == 100000
    row = body["rows"][0]
    assert row["tax_jurisdiction_id"]
    assert row["country"] == "US"
    assert row["state"] == "OH"
    assert row["label"] == "Ohio (state + local, blended)"
    assert row["rate_bp"] == 725
    assert row["taxable_net"] == 100000
    assert row["tax_collected"] == 7250
    assert row["invoice_count"] == 3
    assert row["credit_note_count"] == 1


# ---------------------------------------------------------------------------
# D — the VAT summary shape
# ---------------------------------------------------------------------------


def test_vat_summary_shape(client: TestClient, monkeypatch) -> None:
    _wire(monkeypatch, _gb_entity())
    monkeypatch.setattr(
        TaxReturnService,
        "vat_summary",
        AsyncMock(
            return_value=VatSummaryResponse(
                entity_id=ENTITY_ID,
                period_start=date(2026, 10, 1),
                period_end=date(2026, 12, 31),
                output_rows=[
                    VatSummaryRow(rate_bp=2000, net=100000, tax=20000, invoice_count=2)
                ],
                total_output_tax=20000,
                total_input_tax=3500,
                net_payable=16500,
            )
        ),
    )

    response = client.get(
        "/api/v1/tax/vat-summary",
        params={"period_start": PERIOD_START, "period_end": PERIOD_END},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["output_rows"] == [
        {"rate_bp": 2000, "net": 100000, "tax": 20000, "invoice_count": 2}
    ]
    assert body["total_output_tax"] == 20000
    assert body["total_input_tax"] == 3500
    assert body["net_payable"] == 16500


# ---------------------------------------------------------------------------
# 409 — the wrong tax system, in both directions
# ---------------------------------------------------------------------------


def test_a_us_entity_is_refused_on_the_vat_summary(
    client: TestClient, monkeypatch
) -> None:
    _wire(monkeypatch, _us_entity())

    response = client.get(
        "/api/v1/tax/vat-summary",
        params={"period_start": PERIOD_START, "period_end": PERIOD_END},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "VAT summaries are for a vat entity; Widgets Inc is sales_tax"
    )


def test_a_gb_entity_is_refused_on_the_sales_tax_return(
    client: TestClient, monkeypatch
) -> None:
    _wire(monkeypatch, _gb_entity())

    response = client.get(
        "/api/v1/tax/sales-tax-return",
        params={"period_start": PERIOD_START, "period_end": PERIOD_END},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Sales-tax returns are for a sales_tax entity; Widgets Ltd is vat"
    )


# ---------------------------------------------------------------------------
# 409 — no entity, or more than one
# ---------------------------------------------------------------------------


def test_no_active_entity_is_409(client: TestClient, monkeypatch) -> None:
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    monkeypatch.setattr("src.routes.tax.get_active_entity", AsyncMock(return_value=None))

    response = client.get(
        "/api/v1/tax/sales-tax-return",
        params={"period_start": PERIOD_START, "period_end": PERIOD_END},
    )

    assert response.status_code == 409
    assert "entity_id" in response.json()["detail"]


def test_an_ambiguous_entity_is_409(client: TestClient, monkeypatch) -> None:
    from src.services.entity_service import AmbiguousEntityError

    app.dependency_overrides[get_db] = lambda: AsyncMock()
    monkeypatch.setattr(
        "src.routes.tax.get_active_entity",
        AsyncMock(side_effect=AmbiguousEntityError([])),
    )

    response = client.get(
        "/api/v1/tax/sales-tax-return",
        params={"period_start": PERIOD_START, "period_end": PERIOD_END},
    )

    assert response.status_code == 409
    assert "explicit entity_id" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 422 — a reversed period
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/api/v1/tax/sales-tax-return", "/api/v1/tax/vat-summary"],
)
def test_a_reversed_period_is_422(client: TestClient, monkeypatch, path: str) -> None:
    _wire(monkeypatch, _us_entity())

    response = client.get(
        path,
        params={"period_start": PERIOD_END, "period_end": PERIOD_START},
    )

    assert response.status_code == 422
    assert "period_start" in response.json()["detail"]


# ---------------------------------------------------------------------------
# C — the remittance refusals
# ---------------------------------------------------------------------------


def _remit(client: TestClient, body: dict | None = None):
    return client.post(
        "/api/v1/tax/sales-tax-return/remit",
        json={
            "period_start": PERIOD_START,
            "period_end": PERIOD_END,
            **(body or {}),
        },
    )


def test_remit_refuses_a_return_with_nothing_collected(
    client: TestClient, monkeypatch
) -> None:
    _wire(monkeypatch, _us_entity())
    monkeypatch.setattr(
        TaxReturnService,
        "sales_tax_return",
        AsyncMock(return_value=_return(tax_collected=0)),
    )

    response = _remit(client)

    assert response.status_code == 422
    assert "Nothing to remit" in response.json()["detail"]


def test_remit_refuses_a_bank_account_of_another_entity(
    client: TestClient, monkeypatch
) -> None:
    """F1: the named path receives a ``BankAccountResponse`` — no entity_id.

    The old code read ``account.entity_id`` off exactly this object, which
    raised AttributeError and answered 500 for EVERY named account, valid or
    foreign. The fixture is the real response model so that can never pass
    again; ownership is now proven by the entity's own listing, which does
    not contain another entity's row.
    """
    _wire(monkeypatch, _us_entity())
    monkeypatch.setattr(
        TaxReturnService, "sales_tax_return", AsyncMock(return_value=_return())
    )
    foreign_id = uuid.uuid4()
    foreign = _bank_account(foreign_id, "Not ours")
    assert "entity_id" not in BankAccountResponse.model_fields
    monkeypatch.setattr(BankService, "get_account", AsyncMock(return_value=foreign))
    monkeypatch.setattr(BankService, "list_accounts", AsyncMock(return_value=[]))

    response = _remit(client, {"bank_account_id": str(foreign_id)})

    assert response.status_code == 422
    assert str(foreign_id) in response.json()["detail"]


def test_remit_with_two_bank_accounts_and_none_named_is_422(
    client: TestClient, monkeypatch
) -> None:
    _wire(monkeypatch, _us_entity())
    monkeypatch.setattr(
        TaxReturnService, "sales_tax_return", AsyncMock(return_value=_return())
    )
    monkeypatch.setattr(
        BankService,
        "list_accounts",
        AsyncMock(
            return_value=[
                _bank_account(uuid.uuid4(), "A"),
                _bank_account(uuid.uuid4(), "B"),
            ]
        ),
    )

    response = _remit(client)

    assert response.status_code == 422
    assert "bank_account_id" in response.json()["detail"]
