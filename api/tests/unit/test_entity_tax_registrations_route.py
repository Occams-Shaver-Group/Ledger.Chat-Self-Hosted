"""F63-4 — GET /api/v1/entities/{entity_id}/tax-registrations.

The UI cannot offer a sales-tax jurisdiction it cannot read. This route is
the read side of the registration write the create/setup path performs: the
ACTIVE ``entity_tax_registrations`` rows of one entity, joined to their
jurisdiction, ordered by country then state.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.tax import EntityTaxRegistration, TaxJurisdiction
from src.services.tax_registration_service import register

ENTITY_ID = uuid.uuid4()


def _jurisdiction(state: str, rate_bp: int, label: str) -> TaxJurisdiction:
    return TaxJurisdiction(
        id=uuid.uuid4(),
        country="US",
        state=state,
        locality=None,
        label=label,
        rate_bp=rate_bp,
        recoverable=False,
    )


OHIO = _jurisdiction("OH", 725, "Ohio (state + local, blended)")
CALIFORNIA = _jurisdiction("CA", 875, "California (state + local, blended)")


def _registration(jurisdiction: TaxJurisdiction) -> EntityTaxRegistration:
    return EntityTaxRegistration(
        id=uuid.uuid4(),
        entity_id=ENTITY_ID,
        tax_jurisdiction_id=jurisdiction.id,
        registration_number=None,
        is_active=True,
    )


def _us_entity() -> MagicMock:
    return MagicMock(
        id=ENTITY_ID,
        name="Widgets Inc",
        jurisdiction="US",
        tax_system="sales_tax",
        currency="USD",
    )


class _Rows:
    """The shape SQLAlchemy hands back from the joined select: (reg, jur)."""

    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return list(self._rows)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_overrides():
    yield
    app.dependency_overrides.clear()


_UNSET = object()


def _get(client: TestClient, db, entity=_UNSET) -> tuple[int, object]:
    app.dependency_overrides[get_db] = lambda: db
    with patch(
        "src.routes.entities.EntityService.get_entity",
        new_callable=AsyncMock,
        return_value=_us_entity() if entity is _UNSET else entity,
    ):
        resp = client.get(f"/api/v1/entities/{ENTITY_ID}/tax-registrations")
    return resp.status_code, resp.json()


def test_the_route_returns_the_registration_rows_in_order(client: TestClient) -> None:
    db = AsyncMock()
    db.execute = AsyncMock(
        return_value=_Rows(
            [
                (_registration(CALIFORNIA), CALIFORNIA),
                (_registration(OHIO), OHIO),
            ]
        )
    )

    status_code, body = _get(client, db)

    assert status_code == 200
    # The fake returns the SQL ORDER BY's output untouched; the route must
    # neither reorder nor reshape it.
    assert [row["state"] for row in body] == ["CA", "OH"]
    assert set(body[0]) == {
        "id",
        "tax_jurisdiction_id",
        "country",
        "state",
        "label",
        "rate_bp",
        "registration_number",
        "is_active",
    }
    assert body[1]["tax_jurisdiction_id"] == str(OHIO.id)
    assert body[1]["rate_bp"] == 725
    assert body[1]["label"] == "Ohio (state + local, blended)"
    assert body[1]["is_active"] is True


def test_an_unknown_entity_is_a_404(client: TestClient) -> None:
    status_code, _ = _get(client, AsyncMock(), entity=None)
    # get_entity returning None is the route's not-found signal.
    assert status_code == 404


def test_the_route_is_guarded(client: TestClient) -> None:
    """Without the suite-wide fake owner the guard answers 401."""
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides[get_db] = lambda: AsyncMock()

    resp = client.get(f"/api/v1/entities/{ENTITY_ID}/tax-registrations")

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# The write and the read agree: a US entity created with ["OH"] → one row
# ---------------------------------------------------------------------------


class _RegistrationsDb:
    """A tiny in-memory store for the registration write AND the read.

    ``register`` looks up the seeded state rows, checks what is already
    registered, and adds the missing registration; the route then joins the
    stored rows to their jurisdictions. One fake, so the test proves the two
    halves speak the same tables.
    """

    def __init__(self, jurisdictions: list) -> None:
        self.jurisdictions = jurisdictions
        self.registrations: list = []

    async def execute(self, stmt):
        sql = str(stmt)
        result = MagicMock()
        if "JOIN tax_jurisdictions" in sql:
            rows = [
                (
                    reg,
                    next(
                        j
                        for j in self.jurisdictions
                        if j.id == reg.tax_jurisdiction_id
                    ),
                )
                for reg in self.registrations
            ]
            rows.sort(key=lambda pair: (pair[1].country, pair[1].state or ""))
            result.all.return_value = rows
        elif "FROM tax_jurisdictions" in sql:
            result.scalars.return_value.all.return_value = list(self.jurisdictions)
        else:
            result.scalars.return_value.all.return_value = [
                reg.tax_jurisdiction_id for reg in self.registrations
            ]
        return result

    def add(self, obj) -> None:
        # What the database supplies on insert.
        obj.id = obj.id or uuid.uuid4()
        obj.is_active = True
        self.registrations.append(obj)

    async def commit(self) -> None:
        return None


def test_setup_route_registers_the_requested_tax_jurisdictions(
    client: TestClient,
) -> None:
    """A resumed setup must apply the same registrations as CREATE.

    F63-3: the setup route used to run the ledger only, so a company whose
    first create failed kept its books but never registered its US state.
    """
    from src.middleware.auth import require_role
    from src.models.user import User
    from src.validators.entity import SetupResult

    owner = User(
        id=uuid.uuid4(),
        email="owner@example.com",
        hashed_password="h",
        display_name="Owner",
        role="owner",
        is_active=True,
        created_at=None,
        updated_at=None,
    )
    app.dependency_overrides[require_role] = lambda *roles: (lambda: owner)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    result = SetupResult(
        entity_id=ENTITY_ID,
        coa_count=1,
        bank_account_ids=[uuid.uuid4()],
        ledger_name="entity-test",
        opening_transaction_ids=[],
        opening_draft_total_pence=0,
    )

    with (
        patch(
            "src.routes.entities._run_setup",
            new_callable=AsyncMock,
            return_value=result,
        ),
        patch(
            "src.routes.entities.EntityService.get_entity",
            new_callable=AsyncMock,
            return_value=_us_entity(),
        ),
        patch(
            "src.routes.entities.register_tax",
            new_callable=AsyncMock,
            return_value=[],
        ) as register_mock,
    ):
        resp = client.post(
            f"/api/v1/entities/{ENTITY_ID}/setup",
            json={"tax_registrations": ["CA"]},
        )

    assert resp.status_code == 200
    register_mock.assert_awaited_once()
    assert register_mock.await_args.args[2] == "US"
    assert register_mock.await_args.args[3] == ["CA"]


@pytest.mark.asyncio
async def test_a_us_entity_created_with_ohio_returns_one_row(client: TestClient) -> None:
    db = _RegistrationsDb([OHIO])
    entity = _us_entity()

    created = await register(db, entity, "US", ["OH"])
    assert len(created) == 1

    status_code, body = _get(client, db, entity=entity)

    assert status_code == 200
    assert len(body) == 1
    assert body[0]["state"] == "OH"
    assert body[0]["tax_jurisdiction_id"] == str(OHIO.id)
    assert body[0]["rate_bp"] == 725
