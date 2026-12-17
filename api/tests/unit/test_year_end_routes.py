"""Unit tests for the year-end routes (close lifecycle, pack, filing periods).

No database is touched: ``get_db`` and ``get_current_user`` are overridden on
the FastAPI app and the year-end services are patched where persistence or
pack building would otherwise run.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.entity import Entity
from src.models.year_end import FilingPeriod, FiscalYearClose
from src.services.fiscal_year_service import (
    FilingPeriodValidationError,
    FiscalYearError,
)
from src.services.year_end_close_service import (
    ReviewCheck,
    ReviewResult,
    YearEndApprovalRequiredError,
    YearEndAuthorizationError,
    YearEndBlockedError,
    YearEndNotFoundError,
    YearEndStateError,
    YearEndValidationError,
)

ENTITY_ID = uuid.uuid4()
CLOSE_ID = uuid.uuid4()
FILING_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
OTHER_ID = uuid.uuid4()
REQ_ID = uuid.uuid4()
JOURNAL_ID = uuid.uuid4()
REVERSAL_ID = uuid.uuid4()
RETAINED_ID = uuid.uuid4()
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
FY_START = date(2025, 4, 1)
FY_END = date(2026, 3, 31)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeSession:
    """Enough of an AsyncSession for the year-end and filing routes."""

    def __init__(
        self,
        *,
        entity="default",
        filing_row: FilingPeriod | None = None,
        filing_rows: list[FilingPeriod] | None = None,
    ) -> None:
        if entity == "default":
            self.entity = SimpleNamespace(id=ENTITY_ID)
        else:
            self.entity = entity
        self.filing_row = filing_row
        self.filing_rows = list(filing_rows or [])
        self.added: list = []
        self.commits = 0
        self.refreshed: list = []
        self.statements: list = []

    async def get(self, model, ident):
        if model is Entity:
            return self.entity
        if model is FilingPeriod:
            if self.filing_row is not None and self.filing_row.id == ident:
                return self.filing_row
            return None
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        rows = self.filing_rows
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: rows)
        )

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        self.refreshed.append(obj)
        if isinstance(obj, FilingPeriod):
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if getattr(obj, "created_at", None) is None:
                obj.created_at = NOW
            if getattr(obj, "updated_at", None) is None:
                obj.updated_at = NOW


def _close(**overrides) -> FiscalYearClose:
    values = dict(
        id=CLOSE_ID,
        entity_id=ENTITY_ID,
        fiscal_year_start=FY_START,
        fiscal_year_end=FY_END,
        status="open",
        pack_version=1,
        net_profit_minor=None,
        retained_earnings_account_id=None,
        closing_journal_id=None,
        reversal_journal_id=None,
        pack_superseded_at=None,
        closed_at=None,
        closed_by=None,
        reopened_at=None,
        reopened_by=None,
        reopen_reason=None,
        approval_request_id=None,
        created_at=NOW,
        updated_at=NOW,
    )
    values.update(overrides)
    return FiscalYearClose(**values)


def _filing(**overrides) -> FilingPeriod:
    values = dict(
        id=FILING_ID,
        entity_id=ENTITY_ID,
        regime="uk_ct",
        start_date=FY_START,
        end_date=FY_END,
        label="CT accounting period 2025-04-01 to 2026-03-31",
        statutory_reference=None,
        created_at=NOW,
        updated_at=NOW,
    )
    values.update(overrides)
    return FilingPeriod(**values)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _client(role: str = "owner", db=None) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=USER_ID, role=role, is_active=True
    )
    app.dependency_overrides[get_db] = lambda: (
        db if db is not None else _FakeSession()
    )
    return TestClient(app)


# ---------------------------------------------------------------------------
# Role guards
# ---------------------------------------------------------------------------


WRITE_ENDPOINTS = [
    (
        "post",
        "/api/v1/year-end/periods",
        {"entity_id": str(ENTITY_ID), "year_ending": "2026-03-31"},
    ),
    ("post", f"/api/v1/year-end/periods/{CLOSE_ID}/review", None),
    ("post", f"/api/v1/year-end/periods/{CLOSE_ID}/close", None),
    ("post", f"/api/v1/year-end/periods/{CLOSE_ID}/reopen", {"reason": "Fix"}),
    (
        "post",
        f"/api/v1/entities/{ENTITY_ID}/filing-periods",
        {
            "regime": "uk_ct",
            "start_date": "2025-04-01",
            "end_date": "2026-03-31",
            "label": "CT",
        },
    ),
    (
        "patch",
        f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        {"label": "Renamed"},
    ),
]


@pytest.mark.parametrize("method,path,payload", WRITE_ENDPOINTS)
def test_write_endpoints_forbid_viewer_and_accountant(method, path, payload):
    client = _client(role="viewer")
    kwargs = {"json": payload} if payload is not None else {}
    assert getattr(client, method)(path, **kwargs).status_code == 403

    client = _client(role="accountant")
    assert getattr(client, method)(path, **kwargs).status_code == 403


def test_bookkeeper_is_forbidden_from_close():
    client = _client(role="bookkeeper")
    response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/close")
    assert response.status_code == 403


def test_create_close_period_allowed_for_owner_and_admin():
    close = _close()
    for role in ("owner", "admin"):
        client = _client(role=role)
        with patch(
            "src.routes.year_end.YearEndCloseService.open_period",
            new_callable=AsyncMock,
            return_value=close,
        ) as opened:
            response = client.post(
                "/api/v1/year-end/periods",
                json={
                    "entity_id": str(ENTITY_ID),
                    "year_ending": FY_END.isoformat(),
                },
            )
        assert response.status_code == 201
        assert opened.await_count == 1


@pytest.mark.parametrize("role", ["owner", "admin", "accountant"])
def test_get_periods_allowed_for_accountant(role):
    closes = [_close()]
    client = _client(role=role)
    with patch(
        "src.routes.year_end.YearEndCloseService.list_periods",
        new_callable=AsyncMock,
        return_value=closes,
    ) as listing:
        response = client.get(
            "/api/v1/year-end/periods",
            params={"entity_id": str(ENTITY_ID)},
        )
    assert response.status_code == 200
    assert listing.await_args.args[1] == ENTITY_ID
    assert response.json()[0]["id"] == str(CLOSE_ID)


def test_get_periods_forbids_viewer():
    client = _client(role="viewer")
    response = client.get(
        "/api/v1/year-end/periods",
        params={"entity_id": str(ENTITY_ID)},
    )
    assert response.status_code == 403


def test_get_periods_requires_entity_id():
    client = _client(role="accountant")
    assert client.get("/api/v1/year-end/periods").status_code == 422


@pytest.mark.parametrize("role", ["owner", "admin", "accountant"])
def test_pack_read_allowed_for_owner_admin_accountant(role):
    client = _client(role=role)
    metadata = {
        "close_id": str(CLOSE_ID),
        "entity_id": str(ENTITY_ID),
        "period": "year ending 2026-03-31",
        "pack_version": 1,
        "superseded": False,
        "manifest": {"pack_version": 1},
        "files": [
            {
                "filename": "accounts-pack.zip",
                "content_type": "application/zip",
                "bytes": 4,
                "sha256": "a" * 64,
            }
        ],
    }
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_metadata",
        new_callable=AsyncMock,
        return_value=metadata,
    ):
        meta_response = client.get(
            f"/api/v1/year-end/periods/{CLOSE_ID}/pack"
        )
    assert meta_response.status_code == 200
    assert meta_response.json()["files"][0]["filename"] == "accounts-pack.zip"

    pack_file = SimpleNamespace(
        filename="accounts-pack.zip",
        content_type="application/zip",
        content=b"PK\x03\x04",
    )
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_file",
        new_callable=AsyncMock,
        return_value=pack_file,
    ):
        file_response = client.get(
            f"/api/v1/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip"
        )
    assert file_response.status_code == 200
    assert file_response.content == b"PK\x03\x04"


def test_pack_read_forbids_viewer():
    client = _client(role="viewer")
    assert (
        client.get(f"/api/v1/year-end/periods/{CLOSE_ID}/pack").status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip"
        ).status_code
        == 403
    )


# ---------------------------------------------------------------------------
# Open / list / review
# ---------------------------------------------------------------------------


def test_create_close_period_calls_open_and_returns_201_shape():
    close = _close()
    db = _FakeSession()
    client = _client(role="owner", db=db)
    with patch(
        "src.routes.year_end.YearEndCloseService.open_period",
        new_callable=AsyncMock,
        return_value=close,
    ) as opened:
        response = client.post(
            "/api/v1/year-end/periods",
            json={
                "entity_id": str(ENTITY_ID),
                "year_ending": FY_END.isoformat(),
            },
        )
    assert response.status_code == 201
    args = opened.await_args.args
    assert args[0] is db
    assert args[1] == ENTITY_ID
    assert args[2] == FY_END
    assert response.json()["id"] == str(CLOSE_ID)
    assert response.json()["status"] == "open"
    assert response.json()["pack_version"] == 1
    assert response.json()["fiscal_year_start"] == "2025-04-01"
    assert response.json()["fiscal_year_end"] == "2026-03-31"


def test_open_period_maps_validation_error_to_422():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.open_period",
        new_callable=AsyncMock,
        side_effect=YearEndValidationError("entity not found"),
    ):
        response = client.post(
            "/api/v1/year-end/periods",
            json={
                "entity_id": str(ENTITY_ID),
                "year_ending": FY_END.isoformat(),
            },
        )
    assert response.status_code == 422
    assert response.json()["detail"] == {
        "type": "year_end_invalid",
        "message": "entity not found",
    }


def test_list_periods_maps_service_errors():
    client = _client(role="accountant")
    with patch(
        "src.routes.year_end.YearEndCloseService.list_periods",
        new_callable=AsyncMock,
        side_effect=FiscalYearError("bad", status_code=409, error_type="locked"),
    ):
        response = client.get(
            "/api/v1/year-end/periods",
            params={"entity_id": str(ENTITY_ID)},
        )
    assert response.status_code == 409
    assert response.json()["detail"] == {"type": "locked", "message": "bad"}


def test_review_returns_checks_payload():
    result = ReviewResult(
        close_id=CLOSE_ID,
        checks=[
            ReviewCheck(
                key="draft_journals",
                severity="blocking",
                ok=False,
                message="1 draft journal in the year",
            ),
            ReviewCheck(
                key="filing_period",
                severity="warning",
                ok=True,
                message="Filing period present",
            ),
        ],
    )
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.review_period",
        new_callable=AsyncMock,
        return_value=result,
    ) as reviewed:
        response = client.post(
            f"/api/v1/year-end/periods/{CLOSE_ID}/review"
        )
    assert response.status_code == 200
    assert reviewed.await_args.args[1] == CLOSE_ID
    body = response.json()
    assert body["close_id"] == str(CLOSE_ID)
    assert body["ok"] is False
    assert body["checks"][0] == {
        "key": "draft_journals",
        "severity": "blocking",
        "ok": False,
        "message": "1 draft journal in the year",
    }
    assert len(body["checks"]) == 2


def test_review_forbids_accountant():
    client = _client(role="accountant")
    response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/review")
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Close
# ---------------------------------------------------------------------------


def test_close_success_returns_period_shape():
    closed = _close(
        status="closed",
        closed_at=NOW,
        closed_by=USER_ID,
        net_profit_minor=60_000,
        retained_earnings_account_id=RETAINED_ID,
        closing_journal_id=JOURNAL_ID,
        approval_request_id=REQ_ID,
    )
    db = _FakeSession()
    client = _client(role="owner", db=db)
    with patch(
        "src.routes.year_end.YearEndCloseService.close_period",
        new_callable=AsyncMock,
        return_value=closed,
    ) as close_mock:
        response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/close")
    assert response.status_code == 200
    args = close_mock.await_args.args
    assert args[0] is db
    assert args[1] == CLOSE_ID
    assert args[2].id == USER_ID
    assert args[2].role == "owner"
    body = response.json()
    assert body["status"] == "closed"
    assert body["closing_journal_id"] == str(JOURNAL_ID)
    assert body["net_profit_minor"] == 60_000
    assert body["closed_by"] == str(USER_ID)


def test_close_maps_approval_required_to_409():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.close_period",
        new_callable=AsyncMock,
        side_effect=YearEndApprovalRequiredError(
            "A second owner/admin approval is required",
            approval_request_id=REQ_ID,
        ),
    ):
        response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/close")
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "type": "approval_required",
        "approval_request_id": str(REQ_ID),
        "message": "A second owner/admin approval is required",
    }


def test_close_maps_blocked_to_409_with_blockers():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.close_period",
        new_callable=AsyncMock,
        side_effect=YearEndBlockedError(blockers=["draft journal", "vat open"]),
    ):
        response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/close")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["type"] == "close_blocked"
    assert detail["blockers"] == ["draft journal", "vat open"]
    assert "blocked" in detail["message"].lower()


def test_close_maps_same_actor_retry_authorization_error_to_403():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.close_period",
        new_callable=AsyncMock,
        side_effect=YearEndAuthorizationError(
            "A different owner/admin must approve",
            error_type="second_approver_required",
        ),
    ):
        response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/close")
    assert response.status_code == 403
    assert response.json()["detail"] == {
        "type": "second_approver_required",
        "message": "A different owner/admin must approve",
    }


@pytest.mark.parametrize(
    "exc,status,error_type",
    [
        (YearEndNotFoundError("missing"), 404, "year_end_not_found"),
        (YearEndStateError("wrong state"), 409, "invalid_close_state"),
        (YearEndValidationError("invalid"), 422, "year_end_invalid"),
    ],
)
def test_close_maps_other_year_end_errors(exc, status, error_type):
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.close_period",
        new_callable=AsyncMock,
        side_effect=exc,
    ):
        response = client.post(f"/api/v1/year-end/periods/{CLOSE_ID}/close")
    assert response.status_code == status
    assert response.json()["detail"] == {
        "type": error_type,
        "message": exc.message,
    }


# ---------------------------------------------------------------------------
# Reopen
# ---------------------------------------------------------------------------


def test_reopen_passes_reason_and_returns_period():
    reopened = _close(
        status="reopened",
        reopened_at=NOW,
        reopened_by=USER_ID,
        reopen_reason="Correct error",
        reversal_journal_id=REVERSAL_ID,
        pack_superseded_at=NOW,
    )
    db = _FakeSession()
    client = _client(role="admin", db=db)
    with patch(
        "src.routes.year_end.YearEndCloseService.reopen_period",
        new_callable=AsyncMock,
        return_value=reopened,
    ) as reopen_mock:
        response = client.post(
            f"/api/v1/year-end/periods/{CLOSE_ID}/reopen",
            json={"reason": "  Correct error  "},
        )
    assert response.status_code == 200
    args = reopen_mock.await_args.args
    assert args[0] is db
    assert args[1] == CLOSE_ID
    assert args[2].role == "admin"
    assert args[3] == "  Correct error  "
    body = response.json()
    assert body["status"] == "reopened"
    assert body["reopen_reason"] == "Correct error"
    assert body["reversal_journal_id"] == str(REVERSAL_ID)


def test_reopen_maps_approval_required_to_409():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.reopen_period",
        new_callable=AsyncMock,
        side_effect=YearEndApprovalRequiredError(
            "A second owner/admin approval is required",
            approval_request_id=REQ_ID,
        ),
    ):
        response = client.post(
            f"/api/v1/year-end/periods/{CLOSE_ID}/reopen",
            json={"reason": "Fix it"},
        )
    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "approval_required"
    assert response.json()["detail"]["approval_request_id"] == str(REQ_ID)


def test_reopen_empty_reason_is_422():
    client = _client(role="owner")
    response = client.post(
        f"/api/v1/year-end/periods/{CLOSE_ID}/reopen",
        json={"reason": ""},
    )
    assert response.status_code == 422


def test_reopen_whitespace_reason_service_validation_maps_422():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndCloseService.reopen_period",
        new_callable=AsyncMock,
        side_effect=YearEndValidationError(
            "a non-empty reason is required to reopen a fiscal year"
        ),
    ):
        response = client.post(
            f"/api/v1/year-end/periods/{CLOSE_ID}/reopen",
            json={"reason": "   "},
        )
    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "year_end_invalid"


# ---------------------------------------------------------------------------
# Pack metadata and download
# ---------------------------------------------------------------------------


def test_pack_metadata_returns_files_and_superseded():
    client = _client(role="accountant")
    metadata = {
        "close_id": str(CLOSE_ID),
        "entity_id": str(ENTITY_ID),
        "period": "year ending 2026-03-31",
        "start_date": "2025-04-01",
        "end_date": "2026-03-31",
        "pack_version": 2,
        "superseded": True,
        "superseded_at": NOW.isoformat(),
        "manifest": {"pack_version": 2, "files": []},
        "files": [
            {
                "filename": "00-README.txt",
                "content_type": "text/plain; charset=utf-8",
                "bytes": 12,
                "sha256": "b" * 64,
            },
            {
                "filename": "accounts-pack.zip",
                "content_type": "application/zip",
                "bytes": 100,
                "sha256": "c" * 64,
            },
        ],
    }
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_metadata",
        new_callable=AsyncMock,
        return_value=metadata,
    ):
        response = client.get(f"/api/v1/year-end/periods/{CLOSE_ID}/pack")
    assert response.status_code == 200
    body = response.json()
    assert body["close_id"] == str(CLOSE_ID)
    assert body["entity_id"] == str(ENTITY_ID)
    assert body["period"] == "year ending 2026-03-31"
    assert body["pack_version"] == 2
    assert body["superseded"] is True
    assert body["manifest"] == {"pack_version": 2, "files": []}
    assert [f["filename"] for f in body["files"]] == [
        "00-README.txt",
        "accounts-pack.zip",
    ]


def test_pack_metadata_404_when_pack_not_built():
    client = _client(role="owner")
    metadata = {
        "close_id": str(CLOSE_ID),
        "entity_id": str(ENTITY_ID),
        "period": "year ending 2026-03-31",
        "pack_version": 1,
        "superseded": False,
        "manifest": None,
        "files": [],
    }
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_metadata",
        new_callable=AsyncMock,
        return_value=metadata,
    ):
        response = client.get(f"/api/v1/year-end/periods/{CLOSE_ID}/pack")
    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "pack_not_built"


def test_pack_metadata_404_when_close_missing():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_metadata",
        new_callable=AsyncMock,
        side_effect=YearEndNotFoundError("close not found"),
    ):
        response = client.get(f"/api/v1/year-end/periods/{CLOSE_ID}/pack")
    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "year_end_not_found"


def test_pack_file_returns_bytes_and_headers():
    client = _client(role="accountant")
    pack_file = SimpleNamespace(
        filename="accounts-pack.zip",
        content_type="application/zip",
        content=b"PK\x03\x04fake",
    )
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_file",
        new_callable=AsyncMock,
        return_value=pack_file,
    ) as get_file:
        response = client.get(
            f"/api/v1/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip"
        )
    assert response.status_code == 200
    assert response.content == b"PK\x03\x04fake"
    assert response.headers["content-type"] == "application/zip"
    assert (
        response.headers["content-disposition"]
        == 'attachment; filename="accounts-pack.zip"'
    )
    assert get_file.await_args.args[1] == CLOSE_ID
    assert get_file.await_args.args[2] == "accounts-pack.zip"


def test_pack_file_unknown_filename_404():
    client = _client(role="owner")
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_file",
        new_callable=AsyncMock,
        side_effect=YearEndNotFoundError("pack file not found"),
    ):
        response = client.get(
            f"/api/v1/year-end/periods/{CLOSE_ID}/pack/nope.csv"
        )
    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "year_end_not_found"


def test_pack_file_without_stored_content_404():
    client = _client(role="owner")
    pack_file = SimpleNamespace(
        filename="accounts-pack.zip",
        content_type="application/zip",
        content=None,
    )
    with patch(
        "src.routes.year_end.YearEndPackService.get_pack_file",
        new_callable=AsyncMock,
        return_value=pack_file,
    ):
        response = client.get(
            f"/api/v1/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip"
        )
    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "pack_file_not_found"


# ---------------------------------------------------------------------------
# Filing periods
# ---------------------------------------------------------------------------


def test_list_filing_periods_returns_rows():
    rows = [
        _filing(
            id=uuid.uuid4(),
            regime="uk_ct",
            start_date=date(2025, 4, 1),
            end_date=date(2026, 3, 31),
            label="CT 2025/26",
        ),
        _filing(
            id=uuid.uuid4(),
            regime="uk_income_tax",
            start_date=date(2024, 4, 6),
            end_date=date(2025, 4, 5),
            label="Tax year 2024/25",
        ),
    ]
    db = _FakeSession(filing_rows=rows)
    client = _client(role="accountant", db=db)
    response = client.get(f"/api/v1/entities/{ENTITY_ID}/filing-periods")
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 2
    assert body[0]["id"] == str(rows[0].id)
    assert body[0]["regime"] == "uk_ct"
    assert body[0]["start_date"] == "2025-04-01"
    assert body[0]["end_date"] == "2026-03-31"
    assert body[1]["regime"] == "uk_income_tax"
    assert "created_at" in body[0]


def test_list_filing_periods_missing_entity_404():
    db = _FakeSession(entity=None)
    client = _client(role="accountant", db=db)
    response = client.get(f"/api/v1/entities/{ENTITY_ID}/filing-periods")
    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "entity_not_found"


def test_create_filing_period_validates_and_returns_201():
    db = _FakeSession()
    client = _client(role="owner", db=db)
    with patch(
        "src.routes.year_end.FiscalYearService.validate_filing_period"
    ) as validate:
        response = client.post(
            f"/api/v1/entities/{ENTITY_ID}/filing-periods",
            json={
                "regime": "uk_ct",
                "start_date": "2025-04-01",
                "end_date": "2026-03-31",
                "label": "CT accounting period",
                "statutory_reference": "CH-123",
            },
        )
    assert response.status_code == 201
    validate.assert_called_once_with(
        "uk_ct", date(2025, 4, 1), date(2026, 3, 31)
    )
    assert db.commits == 1
    assert len(db.added) == 1
    row = db.added[0]
    assert isinstance(row, FilingPeriod)
    assert row.entity_id == ENTITY_ID
    assert row.regime == "uk_ct"
    assert row.statutory_reference == "CH-123"
    body = response.json()
    assert body["id"] is not None
    assert body["entity_id"] == str(ENTITY_ID)
    assert body["regime"] == "uk_ct"
    assert body["start_date"] == "2025-04-01"
    assert body["end_date"] == "2026-03-31"
    assert body["label"] == "CT accounting period"
    assert body["statutory_reference"] == "CH-123"
    assert body["created_at"] == "2026-12-17T12:00:00Z"


def test_create_filing_period_uk_ct_over_12_months_422():
    db = _FakeSession()
    client = _client(role="owner", db=db)
    response = client.post(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods",
        json={
            "regime": "uk_ct",
            "start_date": "2025-04-01",
            "end_date": "2026-04-01",
            "label": "Too long",
        },
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "filing_period_invalid"
    assert "12 months" in detail["message"]
    assert db.added == []


def test_create_filing_period_wrong_tax_year_dates_422():
    db = _FakeSession()
    client = _client(role="owner", db=db)
    response = client.post(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods",
        json={
            "regime": "uk_income_tax",
            "start_date": "2025-04-06",
            "end_date": "2026-04-06",
            "label": "Wrong tax year",
        },
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "filing_period_invalid"
    assert "6 April" in detail["message"]
    assert db.added == []


def test_create_filing_period_missing_entity_404():
    db = _FakeSession(entity=None)
    client = _client(role="owner", db=db)
    response = client.post(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods",
        json={
            "regime": "uk_ct",
            "start_date": "2025-04-01",
            "end_date": "2026-03-31",
            "label": "CT",
        },
    )
    assert response.status_code == 404
    assert response.json()["detail"]["type"] == "entity_not_found"
    assert db.added == []


def test_patch_filing_period_merges_fields_and_validates_final_dates():
    row = _filing()
    db = _FakeSession(filing_row=row)
    client = _client(role="owner", db=db)
    with patch(
        "src.routes.year_end.FiscalYearService.validate_filing_period"
    ) as validate:
        response = client.patch(
            f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
            json={"label": "Renamed period", "statutory_reference": "ARD-1"},
        )
    assert response.status_code == 200
    validate.assert_called_once_with(
        row.regime, row.start_date, row.end_date
    )
    assert row.label == "Renamed period"
    assert row.statutory_reference == "ARD-1"
    assert row.regime == "uk_ct"
    assert db.commits == 1
    body = response.json()
    assert body["label"] == "Renamed period"
    assert body["statutory_reference"] == "ARD-1"


def test_patch_filing_period_rejects_dates_beyond_12_months():
    row = _filing()
    db = _FakeSession(filing_row=row)
    client = _client(role="owner", db=db)
    response = client.patch(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        json={"end_date": "2026-04-01"},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "filing_period_invalid"
    assert row.end_date == FY_END
    assert db.commits == 0


def test_patch_filing_period_rejects_regime_change_with_wrong_dates():
    row = _filing()
    db = _FakeSession(filing_row=row)
    client = _client(role="owner", db=db)
    response = client.patch(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        json={"regime": "uk_income_tax"},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "filing_period_invalid"
    assert row.regime == "uk_ct"
    assert db.commits == 0


def test_patch_filing_period_missing_or_wrong_entity_404():
    client = _client(role="owner", db=_FakeSession(filing_row=None))
    missing = client.patch(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        json={"label": "Renamed"},
    )
    assert missing.status_code == 404

    other_entity_row = _filing(entity_id=OTHER_ID)
    client = _client(
        role="owner", db=_FakeSession(filing_row=other_entity_row)
    )
    wrong = client.patch(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        json={"label": "Renamed"},
    )
    assert wrong.status_code == 404
    assert wrong.json()["detail"]["type"] == "filing_period_not_found"


def test_patch_filing_period_can_clear_statutory_reference():
    row = _filing(statutory_reference="OLD")
    db = _FakeSession(filing_row=row)
    client = _client(role="admin", db=db)
    response = client.patch(
        f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        json={"statutory_reference": None},
    )
    assert response.status_code == 200
    assert row.statutory_reference is None
    assert response.json()["statutory_reference"] is None


def test_filing_period_validation_error_class():
    # Guard against accidental base-class drift used by the route mapping.
    error = FilingPeriodValidationError("bad")
    assert error.status_code == 422
    assert error.error_type == "filing_period_invalid"
