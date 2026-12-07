"""The module-permission middleware (H12).

The live defect: ``MODULE_PERMISSIONS`` reserved transaction writes to
``accountant`` and bank writes to ``bookkeeper``, but the matrix was enforced
on only two LLM-config routes. A ``viewer`` could POST a transaction because
every other business router was mounted with authentication alone.

``resolve_rule`` is the decision table; the middleware tests below drive a
small app through it, so a mapping mistake and a wiring mistake are different
failures. The last group drives the real application.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.middleware import module_permission
from src.middleware.module_permission import (
    ModulePermissionMiddleware,
    resolve_rule,
)
from src.middleware.permissions import clear_would_be_denials, would_be_denials

VIEWER = SimpleNamespace(id=uuid.uuid4(), role="viewer", is_active=True)
BOOKKEEPER = SimpleNamespace(id=uuid.uuid4(), role="bookkeeper", is_active=True)
ACCOUNTANT = SimpleNamespace(id=uuid.uuid4(), role="accountant", is_active=True)


# ---------------------------------------------------------------------------
# The mapping — anchored prefixes, one action per HTTP method
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("path", "method", "expected"),
    [
        ("/api/v1/transactions", "GET", ("transactions", "read")),
        ("/api/v1/transactions/", "GET", ("transactions", "read")),
        ("/api/v1/transactions/", "POST", ("transactions", "write")),
        ("/api/v1/transactions/abc/post", "POST", ("transactions", "write")),
        ("/api/v1/transactions/abc", "PATCH", ("transactions", "write")),
        ("/api/v1/bank", "POST", ("bank", "write")),
        ("/api/v1/bank/rules/", "POST", ("bank", "write")),
        ("/api/v1/invoices/", "POST", ("invoices", "write")),
        ("/api/v1/coa/", "POST", ("coa", "write")),
        ("/api/v1/vat/", "POST", ("vat", "write")),
        ("/api/v1/reports/", "GET", ("reports", "read")),
        ("/api/v1/reports/", "POST", ("reports", "write")),
        # H12 — the chat's posting paths and the bill settlement.
        ("/api/v1/orchestrator/message", "POST", ("transactions", "write")),
        ("/api/v1/orchestrator/document", "POST", ("transactions", "write")),
        ("/api/v1/orchestrator/approve", "POST", ("transactions", "write")),
        ("/api/v1/orchestrator/pending", "GET", ("transactions", "read")),
        (
            "/api/v1/bills/6f1c3e1e-2c4a-4b8e-9a3d-0f5f5b0b1a2c/settle",
            "POST",
            ("transactions", "write"),
        ),
        (
            "/api/v1/bills/6f1c3e1e-2c4a-4b8e-9a3d-0f5f5b0b1a2c/settlement",
            "GET",
            ("transactions", "read"),
        ),
        # The other money paths keep their own module's reserved verb.
        ("/api/v1/contacts/", "POST", ("contacts", "write")),
        ("/api/v1/accounts", "GET", ("coa", "read")),
        ("/api/v1/recurring/", "POST", ("invoices", "write")),
        ("/api/v1/fx/revaluations", "POST", ("transactions", "write")),
        ("/api/v1/reconciliation/", "POST", ("reconciliation", "write")),
        ("/api/v1/ledger-outbox/drain", "POST", ("transactions", "write")),
        ("/api/v1/migration/", "POST", ("admin", "write")),
        # Per-request checks, not a prefix-wide role: a bookkeeper may decide
        # a level-1 approval and a tool is checked against its own module.
        ("/api/v1/approvals/", "POST", None),
        ("/api/v1/tools/execute", "POST", None),
        # HEAD is a read; the matrix is not asked to distinguish it.
        ("/api/v1/coa/", "HEAD", ("coa", "read")),
        # Adjacent paths are NOT swallowed by a bare prefix match.
        ("/api/v1/transactions-archive", "POST", None),
        ("/api/v1/bankruptcy", "POST", None),
        ("/api/v1/bug-reports/", "POST", None),
        ("/api/v1/entities/setup-options", "GET", None),
    ],
)
def test_resolve_rule(path: str, method: str, expected) -> None:
    assert resolve_rule(path, method) == expected


# ---------------------------------------------------------------------------
# A small app that only records whether the route was reached
# ---------------------------------------------------------------------------

@pytest.fixture
def gated_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(ModulePermissionMiddleware)

    def _ok() -> dict:
        return {"ok": True}

    for prefix in (
        "/api/v1/transactions",
        "/api/v1/bank",
        "/api/v1/invoices",
        "/api/v1/coa",
        "/api/v1/vat",
        "/api/v1/reports",
        "/api/v1/orchestrator",
        "/api/v1/contacts",
    ):
        test_app.add_api_route(prefix + "/", _ok, methods=["GET"])
        test_app.add_api_route(prefix + "/", _ok, methods=["POST"])

    # The bill paths are concrete enough to show the map owns the whole
    # prefix, including the settle POST that posts the payment journal.
    test_app.add_api_route(
        "/api/v1/bills/{bill_id}/settle", _ok, methods=["POST"]
    )
    test_app.add_api_route(
        "/api/v1/bills/{bill_id}/settlement", _ok, methods=["GET"]
    )

    return test_app


def _as(user, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _load_user(request):
        return user

    monkeypatch.setattr(module_permission, "_load_user", _load_user)


def _anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _load_user(request):
        return None

    monkeypatch.setattr(module_permission, "_load_user", _load_user)


def test_a_viewer_may_read_transactions(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)
    assert TestClient(gated_app).get("/api/v1/transactions/").status_code == 200


def test_a_viewer_may_not_write_transactions(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)
    resp = TestClient(gated_app).post("/api/v1/transactions/")

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on transactions"


def test_an_accountant_may_write_transactions(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(ACCOUNTANT, monkeypatch)
    assert TestClient(gated_app).post("/api/v1/transactions/").status_code == 200


def test_a_viewer_may_not_write_bank_but_a_bookkeeper_may(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)
    assert TestClient(gated_app).post("/api/v1/bank/").status_code == 403

    _as(BOOKKEEPER, monkeypatch)
    assert TestClient(gated_app).post("/api/v1/bank/").status_code == 200


def test_a_viewer_may_not_write_invoices(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)
    assert TestClient(gated_app).post("/api/v1/invoices/").status_code == 403


def test_a_viewer_may_still_write_reports(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The matrix grants reports writes to every role; the middleware must not
    be stricter than it — a report run is not a posting."""
    _as(VIEWER, monkeypatch)
    assert TestClient(gated_app).post("/api/v1/reports/").status_code == 200


def test_an_unauthenticated_request_is_left_to_the_auth_dependency(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No identity is not a denial: 401 belongs to the route, not a 403 here."""
    _anonymous(monkeypatch)
    assert TestClient(gated_app).post("/api/v1/transactions/").status_code == 200


def test_an_ungated_path_is_untouched(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)
    assert TestClient(gated_app).post("/api/v1/bug-reports/").status_code == 404


# ---------------------------------------------------------------------------
# H12 — the chat's posting paths and the bill settlement
# ---------------------------------------------------------------------------


def test_a_viewer_may_not_post_through_the_orchestrator(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)

    for path in (
        "/api/v1/orchestrator/message",
        "/api/v1/orchestrator/document",
        "/api/v1/orchestrator/approve",
    ):
        resp = TestClient(gated_app).post(path)

        assert resp.status_code == 403
        assert (
            resp.json()["detail"]
            == "Insufficient permissions for write on transactions"
        )


def test_an_accountant_may_post_through_the_orchestrator(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(ACCOUNTANT, monkeypatch)

    assert (
        TestClient(gated_app).post("/api/v1/orchestrator/").status_code
        == 200
    )


def test_a_viewer_may_not_settle_a_bill_but_an_accountant_may(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    bill = uuid.uuid4()

    _as(VIEWER, monkeypatch)
    resp = TestClient(gated_app).post(f"/api/v1/bills/{bill}/settle")
    assert resp.status_code == 403
    assert (
        resp.json()["detail"]
        == "Insufficient permissions for write on transactions"
    )

    _as(ACCOUNTANT, monkeypatch)
    assert (
        TestClient(gated_app).post(f"/api/v1/bills/{bill}/settle").status_code
        == 200
    )


def test_a_viewer_may_read_a_bill_settlement(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reading a settlement is a transactions read, which the matrix grants."""
    _as(VIEWER, monkeypatch)

    assert (
        TestClient(gated_app)
        .get(f"/api/v1/bills/{uuid.uuid4()}/settlement")
        .status_code
        == 200
    )


# ---------------------------------------------------------------------------
# PERMISSION_MODE — the same switch the tool executor reads
# ---------------------------------------------------------------------------

def test_log_mode_records_the_denial_and_lets_it_through(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_would_be_denials()
    monkeypatch.setenv("PERMISSION_MODE", "log")
    _as(VIEWER, monkeypatch)

    resp = TestClient(gated_app).post("/api/v1/transactions/")

    assert resp.status_code == 200
    denials = would_be_denials()
    assert len(denials) == 1
    assert denials[0].module == "transactions"
    assert denials[0].access == "write"
    assert denials[0].role == "viewer"
    clear_would_be_denials()


def test_off_mode_skips_the_check(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_would_be_denials()
    monkeypatch.setenv("PERMISSION_MODE", "off")
    _as(VIEWER, monkeypatch)

    resp = TestClient(gated_app).post("/api/v1/transactions/")

    assert resp.status_code == 200
    assert would_be_denials() == ()


# ---------------------------------------------------------------------------
# The user is the database row, not the token's role claim
# ---------------------------------------------------------------------------

def test_a_stale_token_claim_cannot_restore_a_demoted_role(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token minted while accountant must not write after being demoted."""
    from src.config import database

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, model, ident):
            return SimpleNamespace(id=ident, role="viewer", is_active=True)

    class _Factory:
        def __call__(self):
            return _Session()

    monkeypatch.setattr(module_permission, "_bearer_token", lambda request: "token")
    monkeypatch.setattr(
        module_permission,
        "decode_access_token",
        lambda token: {"sub": str(uuid.uuid4()), "role": "accountant"},
    )
    monkeypatch.setattr(database, "get_session_factory", lambda: _Factory())

    resp = TestClient(gated_app).post(
        "/api/v1/transactions/",
        headers={"Authorization": "Bearer token"},
    )

    assert resp.status_code == 403


def test_an_inactive_user_is_left_for_the_auth_dependency(
    gated_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.config import database

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, model, ident):
            return SimpleNamespace(id=ident, role="accountant", is_active=False)

    class _Factory:
        def __call__(self):
            return _Session()

    monkeypatch.setattr(module_permission, "_bearer_token", lambda request: "token")
    monkeypatch.setattr(
        module_permission,
        "decode_access_token",
        lambda token: {"sub": str(uuid.uuid4()), "role": "accountant"},
    )
    monkeypatch.setattr(database, "get_session_factory", lambda: _Factory())

    resp = TestClient(gated_app).post(
        "/api/v1/transactions/",
        headers={"Authorization": "Bearer token"},
    )

    # Not a 403: the row is gone/inactive, so get_current_user will 401 it.
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# The real application carries the middleware
# ---------------------------------------------------------------------------

def test_the_real_app_refuses_a_viewer_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.index import app

    _as(VIEWER, monkeypatch)
    resp = TestClient(app).post(
        "/api/v1/transactions/",
        json={"postings": [], "idempotency_key": str(uuid.uuid4())},
    )

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on transactions"


def test_the_real_app_refuses_a_viewer_orchestrator_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chat's posting path is gated on the real router table too."""
    from src.index import app

    _as(VIEWER, monkeypatch)
    resp = TestClient(app).post(
        "/api/v1/orchestrator/message",
        json={"message": "pay Acme 100"},
    )

    assert resp.status_code == 403
    assert (
        resp.json()["detail"]
        == "Insufficient permissions for write on transactions"
    )


def test_the_real_app_refuses_a_viewer_bill_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settling a bill posts a payment journal: a viewer cannot reach it."""
    from src.index import app

    _as(VIEWER, monkeypatch)
    bill = uuid.uuid4()
    resp = TestClient(app).post(
        f"/api/v1/bills/{bill}/settle",
        json={"settled_on": "2026-12-07", "bank_account_id": str(uuid.uuid4())},
    )

    assert resp.status_code == 403


def test_the_real_app_still_serves_health() -> None:
    from src.index import app

    assert TestClient(app).get("/health").status_code == 200


# ---------------------------------------------------------------------------
# H12 — MTD filing, documents writes and the skill reload
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("path", "method", "expected"),
    [
        # Filing a VAT return with HMRC is a vat write (accountant).
        (f"/api/v1/mtd/submit/{uuid.uuid4()}", "POST", ("vat", "write")),
        ("/api/v1/mtd/obligations", "GET", ("vat", "read")),
        # The Documents panel's writes; reading stays a viewer read.
        ("/api/v1/documents/upload", "POST", ("documents", "write")),
        (
            f"/api/v1/documents/{uuid.uuid4()}/extract",
            "POST",
            ("documents", "write"),
        ),
        (
            f"/api/v1/documents/{uuid.uuid4()}/confirm",
            "POST",
            ("documents", "write"),
        ),
        ("/api/v1/documents/", "GET", ("documents", "read")),
        # Swapping the tool surface is administrative.
        ("/api/v1/skills/reload", "POST", ("admin", "write")),
        # Listing skills is not the reload path and stays ungated.
        ("/api/v1/skills", "GET", None),
    ],
)
def test_boundary_rules_resolve(path: str, method: str, expected) -> None:
    assert resolve_rule(path, method) == expected


@pytest.fixture
def boundary_app() -> FastAPI:
    """Only the boundary routes named by this workstream."""
    test_app = FastAPI()
    test_app.add_middleware(ModulePermissionMiddleware)

    def _ok() -> dict:
        return {"ok": True}

    test_app.add_api_route(
        "/api/v1/mtd/submit/{vat_return_id}", _ok, methods=["POST"]
    )
    test_app.add_api_route("/api/v1/mtd/obligations", _ok, methods=["GET"])
    test_app.add_api_route("/api/v1/documents/", _ok, methods=["GET"])
    test_app.add_api_route("/api/v1/documents/upload", _ok, methods=["POST"])
    test_app.add_api_route(
        "/api/v1/documents/{document_id}/extract", _ok, methods=["POST"]
    )
    test_app.add_api_route(
        "/api/v1/documents/{document_id}/confirm", _ok, methods=["POST"]
    )
    test_app.add_api_route("/api/v1/skills/reload", _ok, methods=["POST"])
    return test_app


def test_a_viewer_may_not_file_a_vat_return(
    boundary_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H12 — the defect: /mtd was absent from the map, so a viewer got 200."""
    _as(VIEWER, monkeypatch)
    resp = TestClient(boundary_app).post(
        f"/api/v1/mtd/submit/{uuid.uuid4()}"
    )

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on vat"


def test_an_accountant_may_file_a_vat_return(
    boundary_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(ACCOUNTANT, monkeypatch)
    assert (
        TestClient(boundary_app)
        .post(f"/api/v1/mtd/submit/{uuid.uuid4()}")
        .status_code
        == 200
    )


def test_a_viewer_may_not_write_documents_but_a_bookkeeper_may(
    boundary_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = uuid.uuid4()
    paths = [
        "/api/v1/documents/upload",
        f"/api/v1/documents/{document}/extract",
        f"/api/v1/documents/{document}/confirm",
    ]

    _as(VIEWER, monkeypatch)
    for path in paths:
        resp = TestClient(boundary_app).post(path)
        assert resp.status_code == 403
        assert (
            resp.json()["detail"]
            == "Insufficient permissions for write on documents"
        )

    _as(BOOKKEEPER, monkeypatch)
    for path in paths:
        assert TestClient(boundary_app).post(path).status_code == 200


def test_a_viewer_may_still_list_documents(
    boundary_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(VIEWER, monkeypatch)
    assert TestClient(boundary_app).get("/api/v1/documents/").status_code == 200


def test_reloading_skills_requires_admin(
    boundary_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(BOOKKEEPER, monkeypatch)
    resp = TestClient(boundary_app).post("/api/v1/skills/reload")
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on admin"

    _as(ACCOUNTANT, monkeypatch)
    assert (
        TestClient(boundary_app).post("/api/v1/skills/reload").status_code
        == 403
    )

    _as(SimpleNamespace(id=uuid.uuid4(), role="admin", is_active=True), monkeypatch)
    assert (
        TestClient(boundary_app).post("/api/v1/skills/reload").status_code
        == 200
    )

    _as(SimpleNamespace(id=uuid.uuid4(), role="owner", is_active=True), monkeypatch)
    assert (
        TestClient(boundary_app).post("/api/v1/skills/reload").status_code
        == 200
    )


def test_the_real_app_refuses_a_viewer_vat_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real router table carries the /mtd -> vat rule."""
    from src.index import app

    _as(VIEWER, monkeypatch)
    resp = TestClient(app).post(f"/api/v1/mtd/submit/{uuid.uuid4()}")

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on vat"


def test_the_real_app_files_for_an_accountant_with_the_service_stubbed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H12 proof on the real app: viewer 403, accountant passes.

    ``MtdService`` is stubbed, so a 200 means the request reached the route
    and the submission path — not that HMRC was called.
    """
    from datetime import datetime, timezone
    from types import SimpleNamespace as _Namespace

    from src.config.database import get_db
    from src.index import app
    from src.middleware.auth import get_current_user
    from src.routes import mtd as mtd_route
    from src.services.mtd_service import MtdService
    from src.validators.mtd import SubmitResponse

    vat_return_id = uuid.uuid4()
    db = _Namespace()
    submitted: list[tuple[object, uuid.UUID]] = []

    async def _fake_submit(session, return_id):
        submitted.append((session, return_id))
        return SubmitResponse(
            vat_return_id=return_id,
            submission_id="SUB-1",
            correlation_id="CORR-1",
            processing_date=datetime.now(timezone.utc),
        )

    async def _gb_ok(session):
        return None

    previous_user = app.dependency_overrides.get(get_current_user)
    previous_db = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_current_user] = lambda: ACCOUNTANT
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(mtd_route, "_require_gb_entity", _gb_ok)
    monkeypatch.setattr(MtdService, "submit_vat_return", _fake_submit)
    try:
        _as(ACCOUNTANT, monkeypatch)
        resp = TestClient(app).post(f"/api/v1/mtd/submit/{vat_return_id}")
    finally:
        for key, previous in (
            (get_current_user, previous_user),
            (get_db, previous_db),
        ):
            if previous is None:
                app.dependency_overrides.pop(key, None)
            else:
                app.dependency_overrides[key] = previous

    assert resp.status_code == 200
    assert submitted == [(db, vat_return_id)]


def test_the_real_app_refuses_a_viewer_document_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.index import app

    _as(VIEWER, monkeypatch)
    resp = TestClient(app).post("/api/v1/documents/upload")

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on documents"


def test_the_real_app_accepts_a_bookkeeper_document_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bookkeeper is the documents write floor; the service is stubbed."""
    from datetime import datetime, timezone
    from types import SimpleNamespace as _Namespace

    from src.config.database import get_db
    from src.index import app
    from src.middleware.auth import get_current_user
    from src.services.document_service import DocumentService
    from src.validators.document import (
        DocumentResponse,
        DocumentUploadResponse,
    )

    entity_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    response = DocumentUploadResponse(
        document=DocumentResponse(
            id=uuid.uuid4(),
            filename="receipt.pdf",
            content_type="application/pdf",
            file_size=4,
            minio_key="documents/deadbeef",
            status="uploaded",
            created_at=now,
            updated_at=now,
        ),
        message="stored",
    )
    captured: list[dict] = []

    async def _fake_upload(session, **kwargs):
        captured.append(kwargs)
        return response

    previous_user = app.dependency_overrides.get(get_current_user)
    previous_db = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_current_user] = lambda: BOOKKEEPER
    app.dependency_overrides[get_db] = lambda: _Namespace()
    monkeypatch.setattr(DocumentService, "upload_document", _fake_upload)
    try:
        _as(BOOKKEEPER, monkeypatch)
        resp = TestClient(app).post(
            "/api/v1/documents/upload",
            params={"entity_id": str(entity_id)},
            files={"file": ("receipt.pdf", b"data", "application/pdf")},
        )
    finally:
        for key, previous in (
            (get_current_user, previous_user),
            (get_db, previous_db),
        ):
            if previous is None:
                app.dependency_overrides.pop(key, None)
            else:
                app.dependency_overrides[key] = previous

    assert resp.status_code == 201
    assert captured and captured[0]["entity_id"] == entity_id


def test_the_real_app_refuses_a_viewer_skill_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.index import app

    _as(VIEWER, monkeypatch)
    resp = TestClient(app).post("/api/v1/skills/reload")

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Insufficient permissions for write on admin"


# ---------------------------------------------------------------------------
# Approval middleware — the amount is never a route-supplied number
# ---------------------------------------------------------------------------


class _RecordDB:
    """A session double whose ``get`` returns one canned row."""

    def __init__(self, row: object) -> None:
        self.row = row
        self.gets: list[tuple[object, object]] = []

    async def get(self, model, ident):
        self.gets.append((model, ident))
        return self.row


def _approval_app(db: _RecordDB, **references) -> FastAPI:
    """A tiny app whose only route is gated by ``require_approval``."""
    from fastapi import Depends

    from src.config.database import get_db
    from src.middleware.approval import require_approval
    from src.middleware.auth import get_current_user

    test_app = FastAPI()
    test_app.dependency_overrides[get_db] = lambda: db
    test_app.dependency_overrides[get_current_user] = lambda: ACCOUNTANT

    @test_app.post("/post")
    async def _post(
        payload: dict,
        _approved: None = Depends(require_approval(**references)),
    ) -> dict:
        return {"ok": True, "payload": payload}

    return test_app


def test_require_approval_refuses_a_client_supplied_amount() -> None:
    """The old API took ``amount_pence`` positionally; that is now an error.

    A route can no longer write ``require_approval(payload.total_amount)``
    even by accident: the signature accepts only record identifiers, and
    money comes from the row they name.
    """
    from src.middleware.approval import require_approval

    with pytest.raises(TypeError):
        require_approval(50000, transaction_id=uuid.uuid4())


def test_require_approval_needs_exactly_one_record() -> None:
    from src.middleware.approval import require_approval

    with pytest.raises(ValueError):
        require_approval()

    with pytest.raises(ValueError):
        require_approval(
            transaction_id=uuid.uuid4(), invoice_id=uuid.uuid4()
        )


def test_require_approval_ignores_the_request_body_and_loads_the_record() -> None:
    """A huge ``total_amount`` in the payload cannot change the decision."""
    from src.models.transaction import Transaction

    record_id = uuid.uuid4()
    db = _RecordDB(SimpleNamespace(total_amount=100))  # £1.00
    test_app = _approval_app(db, transaction_id=record_id)

    resp = TestClient(test_app).post(
        "/post", json={"total_amount": 99_999_999}
    )

    assert resp.status_code == 200
    assert db.gets == [(Transaction, record_id)]


def test_require_approval_creates_the_request_from_the_loaded_amount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.middleware import approval as approval_middleware

    record_id = uuid.uuid4()
    created: list = []

    async def _create_request(session, data, user_id):
        created.append(data)
        return SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            current_level=1,
            total_levels=2,
        )

    monkeypatch.setattr(
        approval_middleware.ApprovalService,
        "create_request",
        _create_request,
    )
    db = _RecordDB(SimpleNamespace(total_amount=60_000))  # £600.00
    test_app = _approval_app(db, transaction_id=record_id)

    resp = TestClient(test_app).post("/post", json={"total_amount": 1})

    assert resp.status_code == 202
    assert len(created) == 1
    assert created[0].threshold_amount == 60_000
    assert created[0].transaction_id == record_id


@pytest.mark.parametrize(
    ("reference", "row", "expected"),
    [
        ("invoice_id", SimpleNamespace(total=70_000), 70_000),
        ("vat_return_id", SimpleNamespace(box5=-80_000), 80_000),
    ],
)
def test_require_approval_maps_each_record_kind_to_its_amount(
    monkeypatch: pytest.MonkeyPatch, reference: str, row, expected: int
) -> None:
    """Invoices use ``total``, a VAT return uses ``box5`` (by magnitude)."""
    from src.middleware import approval as approval_middleware

    created: list = []

    async def _create_request(session, data, user_id):
        created.append(data)
        return SimpleNamespace(
            id=uuid.uuid4(),
            status="pending",
            current_level=1,
            total_levels=2,
        )

    monkeypatch.setattr(
        approval_middleware.ApprovalService,
        "create_request",
        _create_request,
    )
    record_id = uuid.uuid4()
    test_app = _approval_app(
        _RecordDB(row), **{reference: record_id}
    )

    resp = TestClient(test_app).post("/post", json={"total_amount": 1})

    assert resp.status_code == 202
    assert created[0].threshold_amount == expected
    assert getattr(created[0], reference) == record_id


def test_require_approval_refuses_a_record_without_an_amount() -> None:
    """An unvalued draft is not silently zero (which would auto-approve)."""
    record_id = uuid.uuid4()
    test_app = _approval_app(
        _RecordDB(SimpleNamespace(total_amount=None)),
        transaction_id=record_id,
    )

    resp = TestClient(test_app).post("/post", json={})

    assert resp.status_code == 409
    assert "no amount yet" in resp.json()["detail"]
