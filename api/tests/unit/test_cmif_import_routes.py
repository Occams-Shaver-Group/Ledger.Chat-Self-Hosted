"""Contract F1 — CMIF import and migration-mode HTTP routes.

No database is touched: ``get_db`` and ``get_current_user`` are overridden on
the FastAPI app and a session double answers the shape queries. Role guards,
status codes (201 create / 200 reuse), structured 422 bodies, scope 404s and
the migration-mode toggle are all driven through the real router.
"""

from __future__ import annotations

import csv
import io
import uuid
import zipfile
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.cmif import CMIFImportBatch
from src.models.entity import Entity
from src.validators.entity import EntityResponse

CUTOVER = date(2026, 6, 30)
ENTITY_ID = uuid.uuid4()
OTHER_ENTITY_ID = uuid.uuid4()
IMPORT_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

COA_HEADER = "account_code,name,type,source_id"
TB_HEADER = "account_code,currency,debit,credit"
CONTACTS_HEADER = "external_id,name,roles,email,tax_number,currency"
AR_HEADER = (
    "external_id,kind,contact_id,document_reference,issue_date,due_date,"
    "currency,amount_minor,tax_code,tax_amount_minor,tax_basis"
)
BANK_HEADER = "external_id,kind,bank_account_code,issue_date,amount_minor"


def _csv(header: str, rows: list[tuple] | None = None) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header.split(","))
    for row in rows or []:
        writer.writerow(list(row))
    return buf.getvalue().encode("utf-8")


def _bundle_bytes(*, unbalanced: bool = False) -> bytes:
    credit = "900" if unbalanced else "1000"
    files = {
        "coa_accounts.csv": _csv(
            COA_HEADER,
            [
                ("1100", "Debtors", "Asset", "s1"),
                ("1200", "Bank", "Asset", "s2"),
                ("2000", "Creditors", "Liability", "s3"),
                ("3000", "Equity", "Equity", "s4"),
                ("3200", "Clearing", "Equity", "s5"),
            ],
        ),
        "contacts.csv": _csv(
            CONTACTS_HEADER,
            [("C1", "Acme", "customer", "a@example.com", "", "GBP")],
        ),
        "opening_tb_lines.csv": _csv(
            TB_HEADER,
            [("1200", "GBP", "1000", "0"), ("3200", "GBP", "0", credit)],
        ),
        "open_ar_items.csv": _csv(
            AR_HEADER,
            [
                (
                    "AR-1",
                    "ar_invoice",
                    "C1",
                    "INV-1",
                    "2026-06-01",
                    "2026-06-30",
                    "GBP",
                    "500",
                    "VAT20",
                    "0",
                    "accrual",
                )
            ],
        ),
        "open_ap_items.csv": _csv(AR_HEADER),
        "uncleared_bank.csv": _csv(BANK_HEADER),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _Result:
    def __init__(self, scalar=None, rows=None) -> None:
        self._scalar = scalar
        self._rows = list(rows or [])

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(
        self,
        *,
        entities: dict | None = None,
        import_row=None,
        existing_import=None,
    ) -> None:
        if entities is None:
            entities = {ENTITY_ID: _entity()}
        self.entities = entities
        self.import_row = import_row
        self.existing_import = existing_import
        self.added: list = []
        self.commits = 0
        self.flushes = 0
        self.refreshed: list = []

    async def get(self, model, ident, **kwargs):
        if model is Entity:
            return self.entities.get(ident)
        if model is CMIFImportBatch:
            if self.import_row is not None and self.import_row.id == ident:
                return self.import_row
            return None
        return None

    async def execute(self, statement):
        sql = str(statement)
        if "cmif_import_batches" in sql:
            rows = [self.existing_import] if self.existing_import is not None else []
            return _Result(rows=rows)
        # Entity scope / active-entity resolution.
        active = [e for e in self.entities.values() if e.is_active]
        if "is_active" in sql:
            return _Result(scalar=active[0] if active else None, rows=active)
        entities = list(self.entities.values())
        return _Result(
            scalar=entities[0] if entities else None, rows=active
        )

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        self.refreshed.append(obj)
        if isinstance(obj, CMIFImportBatch) and getattr(obj, "id", None) is None:
            obj.id = IMPORT_ID


def _entity(entity_id=ENTITY_ID, *, mode=False, active=True):
    return SimpleNamespace(
        id=entity_id,
        is_active=active,
        migration_mode=mode,
    )


def _client(role: str = "owner", db=None) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, role=role, is_active=True
    )
    app.dependency_overrides[get_db] = lambda: (
        db if db is not None else _FakeSession()
    )
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _import_form(**overrides) -> dict:
    data = {
        "entity_id": str(ENTITY_ID),
        "source_platform": "xero",
        "cutover_date": CUTOVER.isoformat(),
        "currency": "GBP",
    }
    data.update(overrides)
    return data


def _post_import(client: TestClient, *, data=None, bundle=None):
    return client.post(
        "/api/v1/migration/cmif/import",
        files={
            "bundle": (
                "bundle.zip",
                bundle if bundle is not None else _bundle_bytes(),
                "application/zip",
            )
        },
        data=data if data is not None else _import_form(),
    )


# ---------------------------------------------------------------------------
# POST /cmif/import
# ---------------------------------------------------------------------------


def test_import_returns_201_and_stages_the_batch() -> None:
    db = _FakeSession()
    client = _client("owner", db)
    response = _post_import(
        client,
        data=_import_form(freeze_proof_hash="a" * 64, manifest_hash=None),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["import_id"] == str(IMPORT_ID)
    assert body["status"] == "staged"
    assert body["entity_id"] == str(ENTITY_ID)
    assert body["source_platform"] == "xero"
    assert body["cutover_date"] == "2026-06-30"
    assert body["currency"] == "GBP"
    assert body["freeze_proof_hash"] == "a" * 64
    assert body["manifest_hash"] is None
    assert body["reused"] is False
    assert body["counts"]["coa_accounts"] == 5
    assert body["counts"]["open_ar_items"] == 1
    assert len(body["bundle_sha256"]) == 64
    assert len(db.added) == 1
    assert isinstance(db.added[0], CMIFImportBatch)
    assert db.commits == 1


def test_import_returns_200_on_reuse() -> None:
    existing = CMIFImportBatch(
        id=IMPORT_ID,
        entity_id=ENTITY_ID,
        status="staged",
        source_platform="xero",
        cutover_date=CUTOVER,
        currency="GBP",
        bundle_sha256=_first_sha(bundle_bytes=_bundle_bytes()),
        manifest_hash=None,
        freeze_proof_hash=None,
        counts={"files": {}, "inventory_unmanaged": False},
        staged_bundle={"files": {}},
    )
    db = _FakeSession(existing_import=existing)
    client = _client("admin", db)
    response = _post_import(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["import_id"] == str(IMPORT_ID)
    assert body["reused"] is True
    assert db.added == []
    assert db.commits == 0


def _first_sha(bundle_bytes: bytes) -> str:
    """Compute the bundle hash the same way the service does (CSV bytes only)."""
    import hashlib

    with zipfile.ZipFile(io.BytesIO(bundle_bytes)) as zf:
        lines = sorted(
            f"{name}:{hashlib.sha256(zf.read(name)).hexdigest()}\n"
            for name in zf.namelist()
            if name.endswith(".csv")
        )
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def test_import_maps_validation_refusal_to_structured_422_body() -> None:
    client = _client("owner", _FakeSession())
    response = _post_import(client, bundle=_bundle_bytes(unbalanced=True))
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, dict)
    assert detail["error_type"] == "cmif_tb_unbalanced"
    assert "error" in detail and detail["error"]
    assert detail["details"]["errors"][0]["code"] == "cmif_tb_unbalanced"


def test_import_maps_invalid_archive_to_422() -> None:
    client = _client("owner", _FakeSession())
    response = _post_import(client, bundle=b"not a zip")
    assert response.status_code == 422
    detail = response.json()["detail"]
    # Details are absent for an invalid archive; the historic string shape
    # is used by _http_error.
    assert "not a readable ZIP" in detail


def test_import_returns_404_for_unknown_entity() -> None:
    db = _FakeSession(entities={})
    client = _client("owner", db)
    response = _post_import(client)
    assert response.status_code == 404, response.text
    assert "does not exist" in response.json()["detail"]
    assert db.added == []


def test_import_rejects_bad_optional_hash_format() -> None:
    client = _client("owner", _FakeSession())
    response = _post_import(client, data=_import_form(manifest_hash="not-hex"))
    assert response.status_code == 422
    assert response.json()["detail"]["error_type"] == "cmif_validation_error"


# ---------------------------------------------------------------------------
# GET /cmif/imports/{import_id}
# ---------------------------------------------------------------------------


def _import_row(entity_id=ENTITY_ID) -> CMIFImportBatch:
    return CMIFImportBatch(
        id=IMPORT_ID,
        entity_id=entity_id,
        status="staged",
        source_platform="xero",
        cutover_date=CUTOVER,
        currency="GBP",
        bundle_sha256="b" * 64,
        counts={"files": {"coa_accounts.csv": 5}, "inventory_unmanaged": False},
        staged_bundle={"files": {}},
    )


def test_get_import_returns_the_staged_row() -> None:
    row = _import_row()
    db = _FakeSession(import_row=row)
    client = _client("owner", db)
    response = client.get(f"/api/v1/migration/cmif/imports/{IMPORT_ID}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["import_id"] == str(IMPORT_ID)
    assert body["status"] == "staged"
    assert body["reused"] is False
    assert body["counts"]["files"]["coa_accounts.csv"] == 5


def test_get_import_returns_404_for_unknown_import() -> None:
    db = _FakeSession(import_row=None)
    client = _client("owner", db)
    response = client.get(f"/api/v1/migration/cmif/imports/{uuid.uuid4()}")
    assert response.status_code == 404


def test_get_import_404s_when_entity_scope_is_another_entity() -> None:
    row = _import_row(entity_id=ENTITY_ID)
    other = _entity(OTHER_ENTITY_ID)
    db = _FakeSession(
        entities={ENTITY_ID: _entity(), OTHER_ENTITY_ID: other},
        import_row=row,
    )
    client = _client("owner", db)
    response = client.get(
        f"/api/v1/migration/cmif/imports/{IMPORT_ID}",
        params={"entity_id": str(OTHER_ENTITY_ID)},
    )
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Migration-mode routes
# ---------------------------------------------------------------------------


def test_migration_mode_enable_disable_and_idempotent() -> None:
    entity = _entity(mode=False)
    db = _FakeSession(entities={ENTITY_ID: entity})
    client = _client("owner", db)

    enabled = client.post(
        f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode",
        json={"enabled": True, "reason": "cutover"},
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json() == {
        "entity_id": str(ENTITY_ID),
        "migration_mode": True,
        "changed": True,
    }
    assert entity.migration_mode is True
    assert db.commits == 1

    idempotent = client.post(
        f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode",
        json={"enabled": True},
    )
    assert idempotent.status_code == 200
    assert idempotent.json()["changed"] is False
    assert db.commits == 1

    status = client.get(
        f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode"
    )
    assert status.status_code == 200
    assert status.json() == {
        "entity_id": str(ENTITY_ID),
        "migration_mode": True,
    }

    disabled = client.post(
        f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode",
        json={"enabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["changed"] is True
    assert disabled.json()["migration_mode"] is False
    assert entity.migration_mode is False


def test_migration_mode_404_for_unknown_entity() -> None:
    db = _FakeSession(entities={})
    client = _client("owner", db)
    unknown = uuid.uuid4()
    post = client.post(
        f"/api/v1/migration/entities/{unknown}/migration-mode",
        json={"enabled": True},
    )
    assert post.status_code == 404
    get = client.get(
        f"/api/v1/migration/entities/{unknown}/migration-mode"
    )
    assert get.status_code == 404


def test_entity_response_exposes_migration_mode() -> None:
    response = EntityResponse(
        id=ENTITY_ID,
        name="Acme",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency="GBP",
        ledger_name="entity-acme",
        created_by=USER_ID,
        is_active=True,
        migration_mode=True,
        created_at=NOW,
        updated_at=NOW,
    )
    assert response.migration_mode is True


# ---------------------------------------------------------------------------
# Role guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "accountant", "bookkeeper"])
def test_all_new_routes_forbid_non_owner_admin_roles(role: str) -> None:
    db = _FakeSession(import_row=_import_row())
    client = _client(role, db)

    assert _post_import(client).status_code == 403
    assert (
        client.get(
            f"/api/v1/migration/cmif/imports/{IMPORT_ID}"
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode",
            json={"enabled": True},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode"
        ).status_code
        == 403
    )
    assert db.commits == 0


def test_owner_and_admin_are_allowed() -> None:
    for role in ("owner", "admin"):
        db = _FakeSession(entities={ENTITY_ID: _entity(mode=False)})
        client = _client(role, db)
        response = client.post(
            f"/api/v1/migration/entities/{ENTITY_ID}/migration-mode",
            json={"enabled": True},
        )
        assert response.status_code == 200
