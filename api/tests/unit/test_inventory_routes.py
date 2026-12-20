"""Contract F2 — inventory HTTP routes: status codes, guards and shapes.

No database is touched: ``get_db`` and ``get_current_user`` are overridden on
the FastAPI app, the session double answers the entity-scope queries, and the
inventory service methods are patched so the router's own contract is driven
through the real application: role guards, entity requirement, 404 mapping,
201-create / 200-replay and the JSON response shape.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.services.inventory_service import InventoryError, InventoryService

ENTITY_ID = uuid.uuid4()
OTHER_ENTITY_ID = uuid.uuid4()
ITEM_ID = uuid.uuid4()
MOVEMENT_ID = uuid.uuid4()
TRANSACTION_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
KEY = uuid.uuid4()
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
MOVEMENT_DATE = date(2026, 7, 1)


class _Result:
    def __init__(self, value=None, rows=None) -> None:
        self._value = value
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _RouteSession:
    """Just enough session for the entity-scope dependency."""

    def __init__(self, entities=None) -> None:
        if entities is None:
            entities = [_entity()]
        self.entities = {entity.id: entity for entity in entities}

    async def execute(self, statement):
        sql = str(statement)
        entities = list(self.entities.values())
        active = [entity for entity in entities if entity.is_active]
        if "entities.is_active IS true" in sql:
            return _Result(
                value=active[0] if active else None, rows=active
            )
        if "FROM entities" in sql and "entities.name" not in sql:
            # select(Entity.id).limit(1): the legacy-vs-no-active probe.
            return _Result(
                value=entities[0].id if entities else None
            )
        if "FROM entities" in sql:
            ident = statement.compile().params.get("id_1")
            return _Result(value=self.entities.get(ident))
        return _Result()


def _entity(entity_id=ENTITY_ID, *, active=True):
    return SimpleNamespace(
        id=entity_id,
        is_active=active,
        migration_mode=False,
    )


def _item(entity_id=ENTITY_ID, *, quantity="10", value=5000):
    return SimpleNamespace(
        id=ITEM_ID,
        entity_id=entity_id,
        sku="WIDGET",
        name="Widget",
        quantity_on_hand=Decimal(quantity),
        value_on_hand_minor=value,
        inventory_account_code="1200",
        cogs_account_code="5000",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _movement():
    return SimpleNamespace(
        id=MOVEMENT_ID,
        entity_id=ENTITY_ID,
        item_id=ITEM_ID,
        kind="receipt",
        quantity=Decimal("10"),
        unit_cost_minor=500,
        value_minor=5000,
        quantity_after=Decimal("10"),
        value_after_minor=5000,
        movement_date=MOVEMENT_DATE,
        offset_account_code="2000",
        transaction_id=TRANSACTION_ID,
        idempotency_key=KEY,
        memo="first delivery",
        created_at=NOW,
    )


def _client(role: str = "owner", db=None) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, role=role, is_active=True
    )
    app.dependency_overrides[get_db] = lambda: (
        db if db is not None else _RouteSession()
    )
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _patch_service(monkeypatch, name: str, **kwargs):
    calls = []

    async def fake(*args, **kw):
        calls.append((args, kw))
        return kwargs["result"] if "result" in kwargs else None

    monkeypatch.setattr(InventoryService, name, fake)
    return calls


def _movement_payload(**overrides):
    payload = {
        "kind": "receipt",
        "quantity": "10",
        "unit_cost_minor": 500,
        "movement_date": MOVEMENT_DATE.isoformat(),
        "memo": "first delivery",
        "idempotency_key": str(KEY),
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------


def test_create_item_returns_201_with_weighted_average(monkeypatch) -> None:
    item = _item()
    calls = _patch_service(monkeypatch, "create_item", result=item)
    client = _client("owner")
    response = client.post(
        "/api/v1/inventory/items",
        json={"sku": "WIDGET", "name": "Widget"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == str(ITEM_ID)
    assert body["entity_id"] == str(ENTITY_ID)
    assert body["sku"] == "WIDGET"
    assert body["name"] == "Widget"
    assert body["quantity_on_hand"] == "10.0000"
    assert body["value_on_hand_minor"] == 5000
    assert body["weighted_average_cost_minor"] == 500
    assert body["inventory_account_code"] == "1200"
    assert body["cogs_account_code"] == "5000"
    assert body["is_active"] is True

    args, kwargs = calls[0]
    assert args[1].sku == "WIDGET"
    assert kwargs["entity_id"] == ENTITY_ID
    assert kwargs["actor_id"] == USER_ID


def test_item_response_weighted_average_is_null_when_empty(monkeypatch) -> None:
    _patch_service(
        monkeypatch, "list_items", result=[_item(quantity="0", value=0)]
    )
    client = _client("owner")
    response = client.get("/api/v1/inventory/items")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body[0]["quantity_on_hand"] == "0.0000"
    assert body[0]["weighted_average_cost_minor"] is None


def test_list_items_returns_entity_items(monkeypatch) -> None:
    calls = _patch_service(monkeypatch, "list_items", result=[_item()])
    client = _client("viewer")
    response = client.get(
        "/api/v1/inventory/items", params={"include_inactive": "true"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body) == 1
    assert body[0]["sku"] == "WIDGET"
    assert calls[0][1]["entity_id"] == ENTITY_ID
    assert calls[0][1]["include_inactive"] is True


def test_get_item_returns_200_and_404(monkeypatch) -> None:
    _patch_service(monkeypatch, "get_item", result=_item())
    client = _client("accountant")
    response = client.get(f"/api/v1/inventory/items/{ITEM_ID}")
    assert response.status_code == 200, response.text
    assert response.json()["id"] == str(ITEM_ID)

    async def missing(db, item_id, *, entity_id):
        raise InventoryError(
            "inventory_item_not_found",
            f"inventory item {item_id} does not exist",
            status_code=404,
        )

    monkeypatch.setattr(InventoryService, "get_item", missing)
    response = client.get(f"/api/v1/inventory/items/{uuid.uuid4()}")
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["error_type"] == "inventory_item_not_found"
    assert "error" in detail
    assert detail["details"] is None


def test_create_item_maps_service_refusals(monkeypatch) -> None:
    async def duplicate(db, data, *, entity_id, actor_id=None):
        raise InventoryError(
            "inventory_sku_exists",
            "duplicate sku",
            status_code=409,
            details={"sku": data.sku},
        )

    monkeypatch.setattr(InventoryService, "create_item", duplicate)
    client = _client("owner")
    response = client.post(
        "/api/v1/inventory/items",
        json={"sku": "WIDGET", "name": "Widget"},
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error_type"] == "inventory_sku_exists"
    assert detail["details"] == {"sku": "WIDGET"}

    async def bad_account(db, data, *, entity_id, actor_id=None):
        raise InventoryError(
            "inventory_account_invalid",
            "account must be Asset",
            status_code=422,
            details={"code": "1200", "reason": "wrong_category"},
        )

    monkeypatch.setattr(InventoryService, "create_item", bad_account)
    response = client.post(
        "/api/v1/inventory/items",
        json={"sku": "WIDGET", "name": "Widget"},
    )
    assert response.status_code == 422
    assert (
        response.json()["detail"]["error_type"]
        == "inventory_account_invalid"
    )


def test_create_item_validates_required_fields() -> None:
    client = _client("owner")
    response = client.post(
        "/api/v1/inventory/items", json={"sku": "", "name": ""}
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Movements
# ---------------------------------------------------------------------------


def test_post_movement_new_returns_201_and_replay_returns_200(
    monkeypatch,
) -> None:
    calls = []

    async def record(db, item_id, data, *, entity_id, actor_id=None):
        calls.append((item_id, data, entity_id, actor_id))
        return _movement(), len(calls) > 1

    monkeypatch.setattr(InventoryService, "record_movement", record)
    client = _client("owner")

    first = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json=_movement_payload(),
    )
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["reused"] is False
    movement = body["movement"]
    assert movement["id"] == str(MOVEMENT_ID)
    assert movement["item_id"] == str(ITEM_ID)
    assert movement["kind"] == "receipt"
    assert movement["quantity"] == "10.0000"
    assert movement["quantity_after"] == "10.0000"
    assert movement["unit_cost_minor"] == 500
    assert movement["value_minor"] == 5000
    assert movement["value_after_minor"] == 5000
    assert movement["movement_date"] == "2026-07-01"
    assert movement["offset_account_code"] == "2000"
    assert movement["transaction_id"] == str(TRANSACTION_ID)
    assert movement["idempotency_key"] == str(KEY)
    assert movement["memo"] == "first delivery"
    assert calls[0][0] == ITEM_ID
    assert calls[0][2] == ENTITY_ID
    assert calls[0][3] == USER_ID

    replay = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json=_movement_payload(),
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["reused"] is True
    assert replay.json()["movement"]["id"] == str(MOVEMENT_ID)


def test_post_movement_maps_insufficient_stock_and_period_closed(
    monkeypatch,
) -> None:
    async def oversell(db, item_id, data, *, entity_id, actor_id=None):
        raise InventoryError(
            "inventory_insufficient_stock",
            "cannot issue 6: only 5 on hand",
            status_code=409,
            details={"available": "5", "requested": "6"},
        )

    monkeypatch.setattr(InventoryService, "record_movement", oversell)
    client = _client("owner")
    response = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json=_movement_payload(kind="issue", unit_cost_minor=None),
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["error_type"] == "inventory_insufficient_stock"
    assert detail["details"] == {"available": "5", "requested": "6"}

    async def locked(db, item_id, data, *, entity_id, actor_id=None):
        raise InventoryError(
            "period_closed",
            "The year is closed through 2026-06-30",
            status_code=409,
            details={"locked_through": "2026-06-30"},
        )

    monkeypatch.setattr(InventoryService, "record_movement", locked)
    response = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json=_movement_payload(),
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error_type"] == "period_closed"
    assert response.json()["detail"]["details"] == {
        "locked_through": "2026-06-30"
    }


def test_post_movement_validates_quantity_precision_and_kind() -> None:
    client = _client("owner")
    bad_qty = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json=_movement_payload(quantity="1.23456"),
    )
    assert bad_qty.status_code == 422
    bad_kind = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json=_movement_payload(kind="transfer"),
    )
    assert bad_kind.status_code == 422
    missing_key = client.post(
        f"/api/v1/inventory/items/{ITEM_ID}/movements",
        json={k: v for k, v in _movement_payload().items() if k != "idempotency_key"},
    )
    assert missing_key.status_code == 422


def test_get_movements_returns_list(monkeypatch) -> None:
    calls = _patch_service(
        monkeypatch, "list_movements", result=[_movement()]
    )
    client = _client("viewer")
    response = client.get(
        f"/api/v1/inventory/items/{ITEM_ID}/movements"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body) == 1
    assert body[0]["id"] == str(MOVEMENT_ID)
    assert calls[0][0][1] == ITEM_ID
    assert calls[0][1]["entity_id"] == ENTITY_ID


# ---------------------------------------------------------------------------
# Guards: roles and entity scope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "accountant", "bookkeeper"])
def test_writes_are_owner_admin_only(role: str, monkeypatch) -> None:
    created = []
    recorded = []

    async def create_item(db, data, *, entity_id, actor_id=None):
        created.append(data)
        return _item()

    async def record_movement(db, item_id, data, *, entity_id, actor_id=None):
        recorded.append(data)
        return _movement(), False

    monkeypatch.setattr(InventoryService, "create_item", create_item)
    monkeypatch.setattr(InventoryService, "record_movement", record_movement)
    client = _client(role, _RouteSession())
    assert (
        client.post(
            "/api/v1/inventory/items",
            json={"sku": "WIDGET", "name": "Widget"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/inventory/items/{ITEM_ID}/movements",
            json=_movement_payload(),
        ).status_code
        == 403
    )
    assert created == []
    assert recorded == []


def test_owner_and_admin_may_write(monkeypatch) -> None:
    _patch_service(monkeypatch, "create_item", result=_item())
    for role in ("owner", "admin"):
        client = _client(role)
        response = client.post(
            "/api/v1/inventory/items",
            json={"sku": "WIDGET", "name": "Widget"},
        )
        assert response.status_code == 201


@pytest.mark.parametrize("role", ["viewer", "accountant", "bookkeeper"])
def test_any_authenticated_role_may_read(monkeypatch, role: str) -> None:
    _patch_service(monkeypatch, "list_items", result=[_item()])
    _patch_service(monkeypatch, "get_item", result=_item())
    _patch_service(monkeypatch, "list_movements", result=[_movement()])
    client = _client(role)
    assert client.get("/api/v1/inventory/items").status_code == 200
    assert (
        client.get(f"/api/v1/inventory/items/{ITEM_ID}").status_code == 200
    )
    assert (
        client.get(
            f"/api/v1/inventory/items/{ITEM_ID}/movements"
        ).status_code
        == 200
    )


def test_entity_scope_is_required_on_every_route(monkeypatch) -> None:
    _patch_service(monkeypatch, "create_item", result=_item())
    _patch_service(monkeypatch, "list_items", result=[])
    _patch_service(monkeypatch, "get_item", result=_item())
    _patch_service(monkeypatch, "record_movement", result=(_movement(), False))
    _patch_service(monkeypatch, "list_movements", result=[])
    client = _client("owner", _RouteSession(entities=[]))

    responses = [
        client.post(
            "/api/v1/inventory/items",
            json={"sku": "WIDGET", "name": "Widget"},
        ),
        client.get("/api/v1/inventory/items"),
        client.get(f"/api/v1/inventory/items/{ITEM_ID}"),
        client.post(
            f"/api/v1/inventory/items/{ITEM_ID}/movements",
            json=_movement_payload(),
        ),
        client.get(f"/api/v1/inventory/items/{ITEM_ID}/movements"),
    ]
    for response in responses:
        assert response.status_code == 409, response.text
        assert (
            response.json()["detail"]["error_type"] == "entity_required"
        )


def test_explicit_entity_scope_is_passed_and_unknown_is_404(
    monkeypatch,
) -> None:
    calls = _patch_service(monkeypatch, "list_items", result=[])
    other_entity = _entity(OTHER_ENTITY_ID)
    db = _RouteSession(entities=[_entity(), other_entity])
    client = _client("owner", db)
    response = client.get(
        "/api/v1/inventory/items",
        params={"entity_id": str(OTHER_ENTITY_ID)},
    )
    assert response.status_code == 200, response.text
    assert calls[0][1]["entity_id"] == OTHER_ENTITY_ID

    unknown = client.get(
        "/api/v1/inventory/items",
        params={"entity_id": str(uuid.uuid4())},
    )
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["type"] == "entity_not_found"
