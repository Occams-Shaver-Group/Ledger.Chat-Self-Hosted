"""Kolega M31 — ``ledger_name`` is a URL path segment and a real namespace.

The defect: ``ledger_name`` was only ``Optional[str]``/``max_length=64`` and
was spliced raw into Formance URL paths such as
``f'{base}/{ledger}/transactions'``. The database unique index stopped two
entities in the same database sharing a name, but imposed no charset and did
not stop an entity claiming ``main`` — the legacy global ledger — or a
ledger that already exists outside the ``entities`` table.

The fix validates the name in the schema AND in the service that writes the
column (``^[a-z0-9][a-z0-9_-]{0,63}$``), reserves the platform's ``main``
ledger, and refuses an explicit name whose Formance ledger already holds
entries.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import httpx
import pydantic
import pytest

from src.services import entity_service
from src.services.entity_service import (
    DuplicateLedgerNameError,
    EntityService,
    EntityServiceError,
)
from src.validators.entity import EntityCreate, validate_ledger_name

FORNANCE_ENV = "FORNANCE_LEDGER_URL"


def _create(**overrides) -> EntityCreate:
    defaults = {"name": "Acme Holdings Ltd"}
    defaults.update(overrides)
    return EntityCreate(**defaults)


def _db() -> AsyncMock:
    """A session with no existing entity and a refresh that fills defaults."""
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    async def _refresh(obj: object) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    db.refresh = _refresh
    db.add = MagicMock()
    return db


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://formance:3068/some-ledger/transactions")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(str(status), request=request, response=response)


# ---------------------------------------------------------------------------
# The schema rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["acme", "acme-main", "a1_b-2", "entity-deadbeef", "a" * 64],
)
def test_safe_ledger_names_are_accepted(name: str) -> None:
    assert _create(ledger_name=name).ledger_name == name


def test_a_blank_name_still_means_derive_it() -> None:
    """An old client sending "" keeps the auto-derived name, as before."""
    assert _create(ledger_name="").ledger_name is None
    assert _create(ledger_name="   ").ledger_name is None


@pytest.mark.parametrize(
    "name",
    [
        "Acme",                      # upper case is not a URL-safe slug
        "../evil",
        "a/b",
        "a b",
        "-leading-dash",
        "a" * 65,                    # beyond VARCHAR(64)
        "a\nb",
        "a%2fb",
        "main",                      # the legacy global ledger is reserved
    ],
)
def test_unsafe_or_reserved_names_are_refused(name: str) -> None:
    with pytest.raises(pydantic.ValidationError):
        _create(ledger_name=name)


# ---------------------------------------------------------------------------
# The service rule (defence in depth for callers that skip pydantic)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_service_refuses_a_name_that_bypassed_the_schema() -> None:
    data = _create(ledger_name="acme")
    # A script/test double that never went through pydantic's field validator.
    data.ledger_name = "../evil"
    db = _db()

    with pytest.raises(EntityServiceError) as exc_info:
        await EntityService.create_entity(db, data, created_by=uuid.uuid4())

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invalid_ledger_name"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_the_service_refuses_the_reserved_main_ledger() -> None:
    data = _create(ledger_name="acme")
    data.ledger_name = "main"
    db = _db()

    with pytest.raises(EntityServiceError) as exc_info:
        await EntityService.create_entity(db, data, created_by=uuid.uuid4())

    assert exc_info.value.status_code == 422
    assert "reserved" in exc_info.value.message


# ---------------------------------------------------------------------------
# The Formance side: do not attach to a ledger that already holds a book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_explicit_name_with_entries_in_formance_is_refused(
    monkeypatch,
) -> None:
    monkeypatch.setenv(FORNANCE_ENV, "http://formance:3068")
    monkeypatch.setattr(
        entity_service.formance_client,
        "list_transactions",
        AsyncMock(return_value={"data": [{"txid": 1}]}),
    )
    db = _db()

    with pytest.raises(DuplicateLedgerNameError):
        await EntityService.create_entity(
            db, _create(ledger_name="someone-elses-book"), created_by=uuid.uuid4()
        )

    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_ledger_that_does_not_exist_yet_is_free(monkeypatch) -> None:
    """404 means setup will create it for this entity — not a collision."""
    monkeypatch.setenv(FORNANCE_ENV, "http://formance:3068")
    monkeypatch.setattr(
        entity_service.formance_client,
        "list_transactions",
        AsyncMock(side_effect=_http_error(404)),
    )
    db = _db()

    entity = await EntityService.create_entity(
        db, _create(ledger_name="brand-new-book"), created_by=uuid.uuid4()
    )

    assert entity.ledger_name == "brand-new-book"
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_an_empty_existing_ledger_is_free(monkeypatch) -> None:
    monkeypatch.setenv(FORNANCE_ENV, "http://formance:3068")
    monkeypatch.setattr(
        entity_service.formance_client,
        "list_transactions",
        AsyncMock(return_value={"data": []}),
    )

    entity = await EntityService.create_entity(
        _db(), _create(ledger_name="empty-book"), created_by=uuid.uuid4()
    )

    assert entity.ledger_name == "empty-book"


@pytest.mark.asyncio
async def test_formance_being_unreachable_does_not_block_creation(
    monkeypatch,
) -> None:
    """Postgres is authoritative; a company must be creatable before Formance."""
    monkeypatch.setenv(FORNANCE_ENV, "http://formance:3068")
    monkeypatch.setattr(
        entity_service.formance_client,
        "list_transactions",
        AsyncMock(side_effect=httpx.ConnectError("down")),
    )

    entity = await EntityService.create_entity(
        _db(), _create(ledger_name="offline-book"), created_by=uuid.uuid4()
    )

    assert entity.ledger_name == "offline-book"


@pytest.mark.asyncio
async def test_without_a_configured_mirror_no_probe_is_made(monkeypatch) -> None:
    monkeypatch.delenv(FORNANCE_ENV, raising=False)
    probe = AsyncMock()
    monkeypatch.setattr(entity_service.formance_client, "list_transactions", probe)

    await EntityService.create_entity(
        _db(), _create(ledger_name="acme-main"), created_by=uuid.uuid4()
    )

    probe.assert_not_awaited()


def test_validate_ledger_name_is_single_rule() -> None:
    """The helper the schema and the service share refuses the same shapes."""
    assert validate_ledger_name("acme-main") == "acme-main"
    for bad in ("main", "Main", "../x", "a/b", ""):
        with pytest.raises(ValueError):
            validate_ledger_name(bad)
