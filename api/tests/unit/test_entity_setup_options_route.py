"""F63-3 — GET /api/v1/entities/setup-options.

What the Add Company form reads before a company exists: the profile table
plus, for a ``states`` tax system, the seeded state rows. The one public
route in the entities module (Contract D.1), served from its own router so the
entity list keeps its guard.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user

URL = "/api/v1/entities/setup-options"

#: (country, state, label, rate_bp) — the columns the route selects.
STATE_ROWS = (
    ("US", "CA", "California (state + local, blended)", 875),
    ("US", "OH", "Ohio (state + local, blended)", 725),
)


class _Rows:
    """The shape SQLAlchemy hands back: ``.all()`` of tuples."""

    def __init__(self, rows: tuple) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


def _db(rows: tuple = STATE_ROWS) -> AsyncMock:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows(rows))
    return db


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_overrides():
    yield
    app.dependency_overrides.clear()


def _get(client: TestClient, db: AsyncMock) -> list[dict]:
    app.dependency_overrides[get_db] = lambda: db
    resp = client.get(URL)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_gb_option_carries_no_states(client: TestClient) -> None:
    body = _get(client, _db())
    gb = next(option for option in body if option["code"] == "GB")
    assert "states" not in gb
    assert gb == {
        "code": "GB",
        "name": "United Kingdom",
        "region": "UK",
        "tax_system": "vat",
        "legal_types": [
            "limited_company",
            "sole_trader",
            "partnership",
            "micro_entity",
            "property_landlord",
            "other",
        ],
        "frameworks": ["uk-gaap", "ifrs"],
        "currency": "GBP",
        "fiscal_year_default": "04-06",
        "tax_registration": "vat_number",
        "tax_labels": {
            "tax": "VAT",
            "rate": "VAT rate",
            "number": "VAT number",
            "scheme": "VAT scheme",
            "registered": "VAT registered",
            "registration": "VAT registration",
        },
    }


def test_the_us_option_labels_its_tax_fields_sales_tax(client: TestClient) -> None:
    """Issue #17 — the Add Company form's tax words follow the chosen region.

    Before an entity exists there is nothing to read the words from, so the
    setup option carries them; the US must not be offered "VAT scheme".
    """
    body = _get(client, _db())
    us = next(option for option in body if option["code"] == "US")
    assert us["tax_labels"]["tax"] == "Sales tax"
    assert us["tax_labels"]["number"] == "Sales tax permit"
    assert us["tax_labels"]["scheme"] == "Sales tax scheme"
    assert "VAT" not in us["tax_labels"]["tax"]


def test_every_option_carries_a_full_tax_vocabulary(client: TestClient) -> None:
    body = _get(client, _db())
    for option in body:
        assert set(option["tax_labels"]) == {
            "tax",
            "rate",
            "number",
            "scheme",
            "registered",
            "registration",
        }, option["code"]


def test_us_option_carries_the_seeded_states_ordered(client: TestClient) -> None:
    body = _get(client, _db())
    us = next(option for option in body if option["code"] == "US")
    assert us["tax_system"] == "sales_tax"
    assert us["legal_types"] == ["llc", "s_corp", "c_corp", "sole_prop"]
    assert us["frameworks"] == ["us-gaap"]
    assert us["currency"] == "USD"
    assert us["fiscal_year_default"] == "01-01"
    assert us["tax_registration"] == "states"
    # The fake returns CA before OH, exactly the SQL ORDER BY the route asks
    # for; the route must not reorder or reshape the rows.
    assert us["states"] == [
        {"state": "CA", "label": "California (state + local, blended)", "rate_bp": 875},
        {"state": "OH", "label": "Ohio (state + local, blended)", "rate_bp": 725},
    ]


def test_de_option_carries_no_states(client: TestClient) -> None:
    body = _get(client, _db())
    de = next(option for option in body if option["code"] == "DE")
    assert "states" not in de
    assert de["tax_registration"] == "vat_id"
    assert de["currency"] == "EUR"


def test_options_are_in_profile_order_with_gb_first(client: TestClient) -> None:
    body = _get(client, _db())
    assert [option["code"] for option in body] == ["GB", "US", "DE", "FR", "IE", "NL"]


def test_route_is_public_and_the_detail_route_is_not(client: TestClient) -> None:
    """Contract D.1/F23 — with NO credentials anywhere.

    ``tests/conftest.py``'s autouse ``_authenticated_by_default`` installs a
    fake owner, which made the old version of this test pass even while the
    router carried ``_AUTH``. It is removed here, so a 200 is only possible
    when the route really has no auth dependency.
    """
    app.dependency_overrides.pop(get_current_user, None)

    # setup-options: the fake exposes .all() of (country, state, label, rate_bp).
    app.dependency_overrides[get_db] = lambda: _db()
    resp = client.get(URL)
    assert resp.status_code == 200, resp.text
    assert isinstance(resp.json(), list)
    assert len(resp.json()) == 6

    # the list stays GUARDED. F23's docstring called it public, but it was
    # 401 in production all along and its payload carries seller identity
    # (address, email, phone, VAT number) — making it public for the sake of
    # one form would be a real widening, so setup-options has its own router.
    list_db = AsyncMock()
    list_result = MagicMock()
    list_result.scalars.return_value.all.return_value = []
    list_db.execute = AsyncMock(return_value=list_result)
    app.dependency_overrides[get_db] = lambda: list_db
    resp = client.get("/api/v1/entities")
    assert resp.status_code == 401, resp.text

    # Removing the router-level guard must not have unguarded the detail route.
    resp = client.get(f"/api/v1/entities/{uuid.uuid4()}")
    assert resp.status_code == 401, resp.text


def test_no_state_rows_still_returns_an_empty_states_list(client: TestClient) -> None:
    body = _get(client, _db(rows=()))
    us = next(option for option in body if option["code"] == "US")
    assert us["states"] == []
