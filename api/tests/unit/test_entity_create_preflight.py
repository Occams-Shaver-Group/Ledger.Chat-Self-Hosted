"""F63-3 — POST /entities resolves and checks the setup BEFORE writing a row.

The defect this iteration removes: the entity was committed first and the COA
template resolved second, so a missing template (or a bad US state) was an
error *after* a company existed with no books. Every refusal below therefore
asserts ``create_entity`` was never called.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.entity import Entity
from src.models.user import User
from src.services.setup_service import SetupError
from src.services.tax_registration_service import TaxRegistrationError, register
from src.validators.entity import SetupResult

ENTITY_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

CREATE = "/api/v1/entities/"


def make_entity(**overrides) -> Entity:
    defaults = {
        "id": ENTITY_ID,
        "name": "Buckeye Widgets LLC",
        "legal_type": "llc",
        "framework": "us-gaap",
        "fiscal_year_start": "01-01",
        "vat_registered": False,
        "vat_number": None,
        "vat_scheme": None,
        "currency": "USD",
        "jurisdiction": "US",
        "tax_system": "sales_tax",
        "accounting_basis": "accrual",
        "ledger_name": "entity-buckeye",
        "created_by": USER_ID,
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(overrides)
    return Entity(**defaults)


def make_user(role: str = "owner") -> User:
    return User(
        id=USER_ID,
        email="owner@acme.test",
        hashed_password="h",
        display_name="Owner",
        role=role,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def make_setup_result(**overrides) -> SetupResult:
    defaults = {
        "entity_id": ENTITY_ID,
        "coa_count": 55,
        "bank_account_ids": [],
        "ledger_name": "entity-buckeye",
        "opening_transaction_ids": [],
        "opening_draft_total_pence": 0,
    }
    defaults.update(overrides)
    return SetupResult(**defaults)


US_BODY = {
    "name": "Buckeye Widgets LLC",
    "jurisdiction": "US",
    "legal_type": "llc",
    "framework": "us-gaap",
    "currency": "USD",
    "setup": {},
}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def overrides():
    from src.middleware.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: make_user()
    yield
    app.dependency_overrides.clear()


def _post(client: TestClient, body: dict):
    return client.post(CREATE, json=body)


# ---------------------------------------------------------------------------
# F2 — company creation is administration
# ---------------------------------------------------------------------------


def test_an_accountant_cannot_create_a_company(client: TestClient) -> None:
    """Product correctness, every mode: Accountant is the operational role.

    It may create invoices, bills, journals and contacts; it may not create a
    company. Before F2 this route accepted any authenticated user, which made
    the sandbox's accountant session able to administer the deployment.
    """
    from src.middleware.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: make_user("accountant")
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create:
        resp = _post(client, US_BODY)

    assert resp.status_code == 403
    # T4's module gate answers before the route's own require_role("owner"),
    # which stays in place: the detail now names the module, not the role.
    assert "entities" in resp.json()["detail"]
    assert mock_create.await_count == 0


def test_a_bookkeeper_cannot_create_a_company(client: TestClient) -> None:
    from src.middleware.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: make_user("bookkeeper")
    resp = _post(client, US_BODY)

    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Refusals — and the entity is never created
# ---------------------------------------------------------------------------


def test_a_resolved_template_that_does_not_exist_is_422_and_writes_nothing(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.entities.CoaService.list_available_templates",
        return_value=["uk_limited_company_vat"],
    ), patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create:
        resp = _post(client, US_BODY)

    assert resp.status_code == 422
    body = resp.json()
    assert body["type"] == "coa_error"
    assert "us_llc_accrual" in body["message"]
    assert mock_create.await_count == 0


def test_an_unknown_jurisdiction_is_a_422_and_writes_nothing(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create:
        resp = _post(client, {**US_BODY, "jurisdiction": "ZZ"})

    assert resp.status_code == 422
    message = str(resp.json())
    for code in ("GB", "US", "DE", "FR", "IE", "NL"):
        assert code in message
    assert mock_create.await_count == 0


def test_a_us_entity_in_gbp_is_a_422(client: TestClient) -> None:
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create:
        resp = _post(client, {**US_BODY, "currency": "GBP"})

    assert resp.status_code == 422
    assert "currency" in str(resp.json())
    assert mock_create.await_count == 0


def test_a_gb_entity_with_a_us_legal_type_is_a_422(client: TestClient) -> None:
    body = {
        "name": "Widgets Ltd",
        "jurisdiction": "GB",
        "legal_type": "llc",
        "setup": {},
    }
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create:
        resp = _post(client, body)

    assert resp.status_code == 422
    assert "legal_type" in str(resp.json())
    assert mock_create.await_count == 0


def test_an_unknown_us_state_is_422_and_writes_nothing(client: TestClient) -> None:
    body = {**US_BODY, "setup": {"tax_registrations": ["ZZ"]}}
    with patch(
        "src.routes.entities.resolve_state_jurisdictions",
        new_callable=AsyncMock,
        side_effect=TaxRegistrationError("No tax jurisdiction for US-ZZ", ["ZZ"]),
    ), patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create:
        resp = _post(client, body)

    assert resp.status_code == 422
    assert resp.json()["type"] == "tax_registration_error"
    assert "US-ZZ" in resp.json()["message"]
    assert mock_create.await_count == 0


def test_a_failed_setup_after_creation_still_maps_its_status(
    client: TestClient,
) -> None:
    """The pre-flight is the fix; a mid-setup failure keeps the F12 mapping."""
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
        return_value=make_entity(),
    ) as mock_create, patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
        side_effect=SetupError("boom"),
    ), patch(
        "src.routes.entities.register_tax",
        new_callable=AsyncMock,
    ) as mock_register:
        resp = _post(client, US_BODY)

    assert resp.status_code == 409
    assert mock_create.await_count == 1
    assert mock_register.await_count == 0  # never registered without books


# ---------------------------------------------------------------------------
# Success — the server's decision is visible and used
# ---------------------------------------------------------------------------


def test_a_us_create_resolves_the_llc_chart_and_reports_it(
    client: TestClient,
) -> None:
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
    ) as mock_create, patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
        return_value=make_setup_result(),
    ) as mock_setup, patch(
        "src.routes.entities.register_tax",
        new_callable=AsyncMock,
    ) as mock_register:
        mock_create.return_value = make_entity()
        resp = _post(client, US_BODY)

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["resolved_template"] == "us_llc_accrual"
    assert body["setup"]["coa_count"] == 55

    # The resolved name is what setup received.
    assert mock_setup.await_args.args[2] == "us_llc_accrual"
    # Server-side defaults were applied by the validator before the service.
    data = mock_create.await_args.args[1]
    assert data.tax_system == "sales_tax"
    assert data.fiscal_year_start == "01-01"
    assert data.currency == "USD"
    # Registration runs only after a successful setup.
    assert mock_register.await_count == 1
    assert mock_register.await_args.args[2] == "US"
    assert mock_register.await_args.args[3] is None


def test_us_states_are_forwarded_to_the_registration_write(
    client: TestClient,
) -> None:
    body = {**US_BODY, "setup": {"tax_registrations": ["OH"]}}
    with patch(
        "src.routes.entities.resolve_state_jurisdictions",
        new_callable=AsyncMock,
        return_value=[],
    ), patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
        return_value=make_entity(),
    ), patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
        return_value=make_setup_result(),
    ), patch(
        "src.routes.entities.register_tax",
        new_callable=AsyncMock,
    ) as mock_register:
        resp = _post(client, body)

    assert resp.status_code == 201
    assert mock_register.await_args.args[3] == ["OH"]


def test_an_explicit_template_name_is_an_override_and_is_reported(
    client: TestClient,
) -> None:
    body = {
        "name": "Widgets Ltd",
        "jurisdiction": "GB",
        "legal_type": "limited_company",
        "setup": {"template_name": "micro_entity_simplified"},
    }
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
        return_value=make_entity(
            name="Widgets Ltd",
            legal_type="limited_company",
            framework="uk-gaap",
            fiscal_year_start="04-06",
            currency="GBP",
            jurisdiction="GB",
            tax_system="vat",
        ),
    ), patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
        return_value=make_setup_result(),
    ) as mock_setup, patch(
        "src.routes.entities.register_tax",
        new_callable=AsyncMock,
    ):
        resp = _post(client, body)

    assert resp.status_code == 201
    assert resp.json()["resolved_template"] == "micro_entity_simplified"
    assert mock_setup.await_args.args[2] == "micro_entity_simplified"


def test_a_gb_create_ignores_state_registrations_and_writes_no_rows(
    client: TestClient,
) -> None:
    """C.6: ``tax_registrations`` are ignored for a vat_number profile.

    The old code forwarded ``["OH"]`` to the GB registrar after the entity
    was committed, so ``TaxRegistrationError`` escaped as a 500. Now the
    list never reaches the registrar; the VAT path sees a company with no
    VAT number and writes nothing.
    """
    body = {
        "name": "Widgets Ltd",
        "jurisdiction": "GB",
        "legal_type": "limited_company",
        "setup": {"tax_registrations": ["OH"]},
    }
    received: list = []
    written: list = []

    async def _register(db, entity, country, state_codes=None):
        received.append(state_codes)
        created = await register(db, entity, country, state_codes)
        written.extend(created)
        return created

    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
        return_value=make_entity(
            name="Widgets Ltd",
            legal_type="limited_company",
            framework="uk-gaap",
            fiscal_year_start="04-06",
            currency="GBP",
            jurisdiction="GB",
            tax_system="vat",
        ),
    ), patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
        return_value=make_setup_result(),
    ), patch("src.routes.entities.register_tax", side_effect=_register):
        resp = _post(client, body)

    assert resp.status_code == 201, resp.text
    assert received == [None]  # the state codes were NOT forwarded
    assert written == []  # exactly zero registration rows


def test_a_registration_error_after_creation_is_422_not_500(
    client: TestClient,
) -> None:
    """Belt and braces: it must never 500 once the entity is committed."""
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
        return_value=make_entity(),
    ), patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
        return_value=make_setup_result(),
    ), patch(
        "src.routes.entities.register_tax",
        new_callable=AsyncMock,
        side_effect=TaxRegistrationError("No tax jurisdiction for GB-OH", ["OH"]),
    ):
        resp = _post(
            client,
            {
                "name": "Widgets Ltd",
                "jurisdiction": "GB",
                "legal_type": "limited_company",
                "setup": {},
            },
        )

    assert resp.status_code == 422
    assert resp.json()["type"] == "tax_registration_error"


def test_a_create_without_setup_reports_no_template(client: TestClient) -> None:
    with patch(
        "src.routes.entities.EntityService.create_entity",
        new_callable=AsyncMock,
        return_value=make_entity(),
    ), patch(
        "src.routes.entities.setup_entity",
        new_callable=AsyncMock,
    ) as mock_setup:
        resp = _post(client, {"name": "Buckeye Widgets LLC"})

    assert resp.status_code == 201
    assert resp.json()["resolved_template"] is None
    assert mock_setup.await_count == 0
