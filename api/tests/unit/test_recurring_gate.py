"""Kolega M26 — an automated recurring run proposes a DRAFT, never posts one.

The defect: ``_create_transaction_from_template`` wrote its own Transaction
and Posting rows and flipped ``status = 'posted'``. ``process_due_templates``
runs from the scheduler (and ``POST /recurring/process``) with no user and no
approval context, so every period produced an unapproved journal entry that
skipped ``TransactionService`` validation, the approval gate and the Formance
mirror.

The fix leaves the entry in DRAFT: a human posts it through the ordinary
route, which applies ``ensure_approved``, validates the balance, assigns the
JE reference and mirrors to the entity's ledger. These tests pin that the
automated path never posts and never fabricates posting facts.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.models.recurring import (
    RecurringInvoice,
    RecurringTemplate,
    RecurringTransaction,
)
from src.models.transaction import Posting, Transaction
from src.services.recurring_service import RecurringService, RecurringServiceError

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
RUN_DATE = date(2026, 7, 1)


class _Result:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _ProcessDb:
    """A session for one pass: due templates, the active entity, and writes."""

    def __init__(self, templates, entities, named_entity=None) -> None:
        self.templates = list(templates)
        self.entities = list(entities)
        self.named_entity = named_entity
        self.added: list = []
        self.commits = 0

    async def execute(self, stmt):
        sql = str(stmt)
        if "FROM recurring_templates" in sql:
            return _Result(self.templates)
        if "FROM entities" in sql:
            return _Result(self.entities)
        return _Result([])

    async def get(self, model, pk, **kwargs):
        from src.models.entity import Entity

        if (
            model is Entity
            and self.named_entity is not None
            and pk == self.named_entity.id
        ):
            return self.named_entity
        return None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if getattr(obj, "created_at", None) is None:
                obj.created_at = NOW

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass

    async def refresh(self, obj, attribute_names=None) -> None:
        await self.flush()


def _entity(currency: str = "GBP", entity_id=None):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=entity_id or uuid.uuid4(), currency=currency, is_active=True
    )


def _template_and_detail(entity_id=None):
    template_id = uuid.uuid4()
    template = RecurringTemplate(
        id=template_id,
        entity_id=entity_id,
        name="Monthly Rent",
        template_type="transaction",
        frequency="monthly",
        next_run_date=RUN_DATE,
        end_type="never",
        is_active=True,
        run_count=0,
        created_at=NOW,
        updated_at=NOW,
    )
    detail = RecurringTransaction(
        id=uuid.uuid4(),
        template_id=template_id,
        description="Rent",
        debit_account_id=uuid.uuid4(),
        credit_account_id=uuid.uuid4(),
        amount_pence=80_000,
    )
    template.recurring_transaction = detail
    return template, detail


@pytest.mark.asyncio
async def test_the_automated_entry_is_left_in_draft() -> None:
    """No reference, no recorded_at, status draft — a human must post it."""
    entity = _entity()
    template, detail = _template_and_detail()
    db = _ProcessDb([], [entity])

    transaction = await RecurringService._create_transaction_from_template(
        db, template, detail
    )

    assert transaction.status == "draft"
    assert transaction.reference is None
    assert transaction.recorded_at is None
    assert transaction.entity_id == entity.id
    assert transaction.effective_date == RUN_DATE
    postings = [obj for obj in db.added if isinstance(obj, Posting)]
    assert len(postings) == 2
    assert sum(p.debit_amount for p in postings) == 80_000
    assert sum(p.credit_amount for p in postings) == 80_000


@pytest.mark.asyncio
async def test_the_automated_entry_is_never_posted_or_mirrored() -> None:
    """The scheduler path must not call post_transaction or the mirror."""
    entity = _entity()
    template, detail = _template_and_detail()
    db = _ProcessDb([], [entity])

    with (
        patch(
            "src.services.transaction_service.TransactionService.post_transaction",
            new_callable=AsyncMock,
        ) as post,
        patch(
            "src.services.transaction_service.TransactionService._post_to_formance",
            new_callable=AsyncMock,
        ) as mirror,
        patch(
            "src.services.transaction_service.TransactionService._generate_je_reference",
            new_callable=AsyncMock,
        ) as reference,
    ):
        await RecurringService._create_transaction_from_template(
            db, template, detail
        )

    post.assert_not_awaited()
    mirror.assert_not_awaited()
    reference.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_processed_template_creates_a_draft_and_advances() -> None:
    """A full pass advances the schedule but posts nothing."""
    entity = _entity()
    template, _detail = _template_and_detail()
    db = _ProcessDb([template], [entity])

    result = await RecurringService.process_due_templates(db)

    assert result.processed == 1
    assert result.failures == []
    created = next(obj for obj in db.added if isinstance(obj, Transaction))
    assert created.status == "draft"
    assert created.reference is None
    assert created.recorded_at is None
    # The series still advances, so the next period is proposed next time.
    assert template.next_run_date == date(2026, 8, 1)
    assert template.run_count == 1
    assert db.commits == 1


@pytest.mark.asyncio
async def test_an_ambiguous_deployment_still_refuses_to_guess() -> None:
    template, detail = _template_and_detail()

    with pytest.raises(RecurringServiceError) as exc_info:
        await RecurringService._create_transaction_from_template(
            _ProcessDb([], [_entity("GBP"), _entity("USD")]), template, detail
        )

    assert exc_info.value.status_code == 409


# ---------------------------------------------------------------------------
# M26 — the template's entity is explicit (migration 055)
# ---------------------------------------------------------------------------


def test_the_template_model_carries_a_nullable_entity_scope() -> None:
    column = RecurringTemplate.__table__.c.entity_id

    assert column.nullable is True
    assert {fk.target_fullname for fk in column.foreign_keys} == {"entities.id"}


@pytest.mark.asyncio
async def test_a_named_entity_wins_over_the_single_active_one() -> None:
    """The template's own company books the entry, not whatever is active.

    Before 055 there was no column to consult, so a second active entity
    turned every run into a 409 or (worse) a guess. The template's entity is
    now a fact.
    """
    named = _entity("USD")
    active = _entity("GBP")
    template, detail = _template_and_detail(entity_id=named.id)
    db = _ProcessDb([], [active], named_entity=named)

    transaction = await RecurringService._create_transaction_from_template(
        db, template, detail
    )

    assert transaction.entity_id == named.id
    assert transaction.currency == "USD"
    assert transaction.status == "draft"


@pytest.mark.asyncio
async def test_the_invoice_path_resolves_the_same_named_entity() -> None:
    named = _entity("USD")
    template, _detail = _template_and_detail(entity_id=named.id)
    db = _ProcessDb([], [], named_entity=named)

    entity = await RecurringService._resolve_template_entity(db, template)

    assert entity is named


@pytest.mark.asyncio
async def test_a_template_naming_a_missing_entity_is_refused() -> None:
    """A stale entity must not silently fall back to another company's book."""
    template, detail = _template_and_detail(entity_id=uuid.uuid4())
    db = _ProcessDb([], [_entity("GBP")])

    with pytest.raises(RecurringServiceError) as exc_info:
        await RecurringService._create_transaction_from_template(
            db, template, detail
        )

    assert exc_info.value.status_code == 409
    assert "does not exist" in exc_info.value.message


@pytest.mark.asyncio
async def test_a_template_naming_an_inactive_entity_is_refused_at_run_time() -> None:
    """A company deactivated after the template was created gets no drafts."""
    named = _entity("USD")
    named.is_active = False
    template, detail = _template_and_detail(entity_id=named.id)
    db = _ProcessDb([], [_entity("GBP")], named_entity=named)

    with pytest.raises(RecurringServiceError) as exc_info:
        await RecurringService._create_transaction_from_template(
            db, template, detail
        )

    assert exc_info.value.status_code == 409
    assert "inactive" in exc_info.value.message


def test_migration_055_backfills_only_an_unambiguous_entity() -> None:
    """The backfill must never guess between several active companies."""
    migration = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "055_recurring_entity.py"
    )
    text = migration.read_text()

    assert 'revision: str = "055"' in text
    assert 'down_revision: Union[str, None] = "054"' in text
    assert '"recurring_templates"' in text
    assert "entities.is_active = true" in text
    assert ") = 1" in text


# ---------------------------------------------------------------------------
# M26 — the API stores the company the caller names
# ---------------------------------------------------------------------------

_SENTINEL = object()


class _ApiDb:
    """A session for the create/update routes and the run that follows.

    ``get`` answers the account/contact/entity lookups the service makes;
    ``execute`` answers the due-template scan and the legacy active-entity
    fallback. ``refresh`` wires the detail row the route's response needs.
    """

    def __init__(self, *, entities=(), accounts=(), contacts=(), templates=()):
        self.entities = list(entities)
        self.accounts = {a.id: a for a in accounts}
        self.contacts = {c.id: c for c in contacts}
        self.templates = list(templates)
        self.added: list = []
        self.commits = 0

    async def execute(self, stmt):
        sql = str(stmt)
        if "FROM recurring_templates" in sql:
            return _Result(self.templates)
        if "FROM entities" in sql:
            return _Result([e for e in self.entities if e.is_active])
        return _Result([])

    async def get(self, model, pk, **kwargs):
        from src.models.account import Account
        from src.models.contact import Contact
        from src.models.entity import Entity

        if model is Entity:
            return next((e for e in self.entities if e.id == pk), None)
        if model is Account:
            return self.accounts.get(pk)
        if model is Contact:
            return self.contacts.get(pk)
        if model is RecurringTemplate:
            return next((t for t in self.templates if t.id == pk), None)
        return None

    def add(self, obj) -> None:
        self.added.append(obj)
        if isinstance(obj, RecurringTemplate):
            self.templates.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if isinstance(obj, RecurringTemplate):
                obj.run_count = obj.run_count or 0
                obj.created_at = obj.created_at or NOW
                obj.updated_at = obj.updated_at or NOW

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass

    async def refresh(self, obj, attribute_names=None) -> None:
        await self.flush()
        if not isinstance(obj, RecurringTemplate):
            return
        obj.run_count = obj.run_count or 0
        obj.created_at = obj.created_at or NOW
        obj.updated_at = obj.updated_at or NOW
        names = attribute_names or []
        if "recurring_transaction" in names:
            for added in self.added:
                if (
                    isinstance(added, RecurringTransaction)
                    and added.template_id == obj.id
                ):
                    obj.recurring_transaction = added
                    break
        if "recurring_invoice" in names:
            for added in self.added:
                if (
                    isinstance(added, RecurringInvoice)
                    and added.template_id == obj.id
                ):
                    obj.recurring_invoice = added
                    break


def _account(entity_id=None):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=uuid.uuid4(), is_active=True, entity_id=entity_id
    )


def _install_api_db(db) -> None:
    async def _fake_get_db():
        yield db

    app.dependency_overrides[get_db] = _fake_get_db


def _clear_api_db() -> None:
    app.dependency_overrides.pop(get_db, None)


def _template_body(debit_id, credit_id, entity_id=_SENTINEL) -> dict:
    body = {
        "name": "Monthly Rent",
        "template_type": "transaction",
        "frequency": "monthly",
        "next_run_date": RUN_DATE.isoformat(),
        "end_type": "never",
        "transaction_detail": {
            "description": "Rent",
            "debit_account_id": str(debit_id),
            "credit_account_id": str(credit_id),
            "amount_pence": 80_000,
        },
    }
    if entity_id is not _SENTINEL:
        body["entity_id"] = None if entity_id is None else str(entity_id)
    return body


@pytest.mark.asyncio
async def test_post_with_entity_id_persists_it_and_the_run_uses_it() -> None:
    """The stored company wins even when two entities are active (no 409)."""
    named = _entity("USD")
    other = _entity("GBP")
    debit, credit = _account(), _account()
    db = _ApiDb(entities=[named, other], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id, named.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 201, response.text
    assert response.json()["entity_id"] == str(named.id)

    template = next(obj for obj in db.added if isinstance(obj, RecurringTemplate))
    assert template.entity_id == named.id

    # Two active companies make the legacy fallback ambiguous; the stored
    # scope must be consulted BEFORE that lookup.
    result = await RecurringService.process_due_templates(db)

    assert result.processed == 1
    assert result.failures == []
    created = next(obj for obj in db.added if isinstance(obj, Transaction))
    assert created.entity_id == named.id
    assert created.currency == "USD"


@pytest.mark.asyncio
async def test_post_with_an_unknown_entity_is_refused_not_a_fk_500() -> None:
    debit, credit = _account(), _account()
    db = _ApiDb(accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id, uuid.uuid4()),
        )
    finally:
        _clear_api_db()

    assert response.status_code in (404, 409), response.text
    assert not any(isinstance(obj, RecurringTemplate) for obj in db.added)


@pytest.mark.asyncio
async def test_post_with_an_inactive_entity_is_refused() -> None:
    inactive = _entity("GBP")
    inactive.is_active = False
    debit, credit = _account(), _account()
    db = _ApiDb(entities=[inactive], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id, inactive.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert not any(isinstance(obj, RecurringTemplate) for obj in db.added)


@pytest.mark.asyncio
async def test_post_without_entity_id_keeps_the_legacy_resolution() -> None:
    """Omitted stays NULL; the run resolves the single active entity."""
    only = _entity("GBP")
    debit, credit = _account(), _account()
    db = _ApiDb(entities=[only], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 201, response.text
    assert response.json()["entity_id"] is None
    template = next(obj for obj in db.added if isinstance(obj, RecurringTemplate))
    assert template.entity_id is None

    result = await RecurringService.process_due_templates(db)

    assert result.processed == 1
    created = next(obj for obj in db.added if isinstance(obj, Transaction))
    assert created.entity_id == only.id


@pytest.mark.asyncio
async def test_patch_with_an_unknown_entity_is_refused() -> None:
    template, _detail = _template_and_detail()
    debit, credit = _account(), _account()
    db = _ApiDb(templates=[template])

    _install_api_db(db)
    try:
        response = TestClient(app).patch(
            f"/api/v1/recurring/templates/{template.id}",
            json=_template_body(debit.id, credit.id, uuid.uuid4()),
        )
    finally:
        _clear_api_db()

    assert response.status_code in (404, 409), response.text
    assert template.entity_id is None


# ---------------------------------------------------------------------------
# schema-3 — the docs state the shipping defaults, not an older posture
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_the_formance_docstring_matches_the_image_default() -> None:
    """The image binds loopback; the refusal docstring must not claim 0.0.0.0."""
    source = (
        REPO_ROOT / "formance-mcp" / "src" / "formance_mcp" / "server.py"
    ).read_text()
    dockerfile = (REPO_ROOT / "formance-mcp" / "Dockerfile").read_text()

    assert "The shipped image sets ``MCP_HOST=0.0.0.0``" not in source
    assert "defaults to ``MCP_HOST=127.0.0.1``" in source
    assert "MCP_HOST=127.0.0.1" in dockerfile


def test_the_cookie_docs_scope_it_to_the_websocket_handshake() -> None:
    """HTTP auth has no cookie path; only the chat WS handshake reads it."""
    env_example = (REPO_ROOT / ".env.example").read_text()
    deployment = (REPO_ROOT / "docs" / "operations" / "live-deployment.md").read_text()

    assert "browser session (and the WebSocket" not in env_example
    assert "chat WebSocket handshake ONLY" in env_example
    assert "no cookie path for" in env_example

    assert "Cookie the API reads for the session and the WebSocket" not in deployment
    assert "chat WebSocket handshake **only**" in deployment
    assert "no cookie path for HTTP auth" in deployment


# ---------------------------------------------------------------------------
# Kolega REC-2 — a template's accounts belong to the template's company
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_template_cannot_bind_another_companys_account() -> None:
    """Company A's template must not post through company B's chart."""
    named = _entity("GBP")
    other = _entity("USD")
    debit = _account(other.id)
    credit = _account(other.id)
    db = _ApiDb(entities=[named, other], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id, named.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert not any(isinstance(obj, RecurringTemplate) for obj in db.added)


@pytest.mark.asyncio
async def test_a_patch_cannot_rebind_another_companys_account() -> None:
    """The same rule holds on update, not only on create."""
    named = _entity("GBP")
    other = _entity("USD")
    template, _detail = _template_and_detail(entity_id=named.id)
    debit = _account(other.id)
    credit = _account(other.id)
    db = _ApiDb(
        templates=[template],
        entities=[named, other],
        accounts=[debit, credit],
    )

    _install_api_db(db)
    try:
        response = TestClient(app).patch(
            f"/api/v1/recurring/templates/{template.id}",
            json=_template_body(debit.id, credit.id, named.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert template.recurring_transaction.debit_account_id != debit.id


# ---------------------------------------------------------------------------
# Kolega REC-1 — POST /process is scoped to the caller's company
# ---------------------------------------------------------------------------


class _ScopedTemplatesDb(_ProcessDb):
    """A session that evaluates the due-template entity predicate."""

    async def execute(self, stmt):
        from sqlalchemy.dialects import postgresql

        sql = str(stmt)
        if "FROM recurring_templates" in sql:
            if "recurring_templates.entity_id = " in sql:
                params = stmt.compile(dialect=postgresql.dialect()).params
                wanted = {
                    value
                    for value in params.values()
                    if isinstance(value, uuid.UUID)
                }
                return _Result(
                    [t for t in self.templates if t.entity_id in wanted]
                )
            return _Result(self.templates)
        if "FROM entities" in sql:
            return _Result(self.entities)
        return _Result([])


@pytest.mark.asyncio
async def test_process_due_templates_can_be_scoped_to_one_company() -> None:
    """A scoped pass advances only that company's series."""
    a, b = _entity(), _entity()
    template_a, _ = _template_and_detail(entity_id=a.id)
    template_b, _ = _template_and_detail(entity_id=b.id)
    db = _ScopedTemplatesDb([template_a, template_b], [a, b], named_entity=a)

    result = await RecurringService.process_due_templates(db, entity_id=a.id)

    assert result.processed == 1
    assert template_a.next_run_date > RUN_DATE
    assert template_b.next_run_date == RUN_DATE
    transactions = [obj for obj in db.added if isinstance(obj, Transaction)]
    assert len(transactions) == 1
    assert transactions[0].entity_id == a.id


def test_a_bookkeeper_processes_only_their_companys_due_templates() -> None:
    """REC-1: the HTTP door resolves the caller's company first."""
    from types import SimpleNamespace

    from src.middleware.auth import get_current_user
    from src.services.recurring_service import RecurringProcessResult

    only = _entity("GBP")
    db = _ApiDb(entities=[only])
    _install_api_db(db)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="bookkeeper", is_active=True
    )
    run = AsyncMock(return_value=RecurringProcessResult())
    try:
        with patch.object(RecurringService, "process_due_templates", run):
            response = TestClient(app).post("/api/v1/recurring/process")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        _clear_api_db()

    assert response.status_code == 200, response.text
    assert run.await_args.kwargs["entity_id"] == only.id


def test_an_owner_runs_the_global_recurring_pass() -> None:
    """An owner/admin is the account's timer: every due series runs."""
    from types import SimpleNamespace

    from src.middleware.auth import get_current_user
    from src.services.recurring_service import RecurringProcessResult

    db = _ApiDb(entities=[_entity("GBP")])
    _install_api_db(db)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="owner", is_active=True
    )
    run = AsyncMock(return_value=RecurringProcessResult())
    try:
        with patch.object(RecurringService, "process_due_templates", run):
            response = TestClient(app).post("/api/v1/recurring/process")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        _clear_api_db()

    assert response.status_code == 200, response.text
    assert "entity_id" not in run.await_args.kwargs


# ---------------------------------------------------------------------------
# REC-3 — a template's accounts are checked even when no entity is named
# ---------------------------------------------------------------------------
# ``entity_id=None`` used to pass the ``_ALL_ENTITIES`` sentinel, which
# skipped account ownership entirely. The single active company is resolved
# for the check now, a NULL rebind is refused, and the run path enforces the
# same rule every period.


@pytest.mark.asyncio
async def test_create_without_an_entity_still_checks_the_accounts_company() -> None:
    """An omitted entity must not turn the account ownership check off."""
    named = _entity("GBP")
    other = _entity("USD")
    debit = _account(other.id)
    credit = _account(other.id)
    db = _ApiDb(entities=[named], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert not any(isinstance(obj, RecurringTemplate) for obj in db.added)


@pytest.mark.asyncio
async def test_patch_without_an_entity_still_checks_the_accounts_company() -> None:
    """A legacy template's PATCH is validated against the active company."""
    named = _entity("GBP")
    other = _entity("USD")
    # The template belongs to the active company so the request reaches the
    # account-company check; the accounts it names belong to another.
    template, _detail = _template_and_detail(entity_id=named.id)
    debit = _account(other.id)
    credit = _account(other.id)
    db = _ApiDb(
        templates=[template],
        entities=[named],
        accounts=[debit, credit],
    )

    _install_api_db(db)
    try:
        response = TestClient(app).patch(
            f"/api/v1/recurring/templates/{template.id}",
            json=_template_body(debit.id, credit.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert template.recurring_transaction.debit_account_id != debit.id


@pytest.mark.asyncio
async def test_patch_cannot_clear_the_templates_company() -> None:
    """``entity_id: null`` would un-scope the template under its accounts."""
    named = _entity("GBP")
    template, _detail = _template_and_detail(entity_id=named.id)
    debit = _account(named.id)
    credit = _account(named.id)
    db = _ApiDb(templates=[template], entities=[named], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).patch(
            f"/api/v1/recurring/templates/{template.id}",
            json=_template_body(debit.id, credit.id, entity_id=None),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert template.entity_id == named.id


@pytest.mark.asyncio
async def test_the_run_path_refuses_another_companys_account() -> None:
    """A template drafted into company B's chart never creates the entry."""
    named = _entity("GBP")
    other = _entity("USD")
    template, detail = _template_and_detail(entity_id=named.id)
    debit = _account(other.id)
    credit = _account(other.id)
    detail.debit_account_id = debit.id
    detail.credit_account_id = credit.id
    db = _ApiDb(entities=[named], accounts=[debit, credit])

    with pytest.raises(RecurringServiceError) as exc_info:
        await RecurringService._create_transaction_from_template(
            db, template, detail
        )

    assert exc_info.value.status_code == 409
    assert "another company" in exc_info.value.message
    assert not any(isinstance(obj, Transaction) for obj in db.added)


class _InactiveOnlyDb(_ApiDb):
    """Reports that company rows exist while none of them is active."""

    async def execute(self, stmt):
        sql = str(stmt)
        if "FROM entities" in sql and "entities.id" in sql and (
            "entities.name" not in sql
        ):
            return _Result([e.id for e in self.entities])
        return await super().execute(stmt)


@pytest.mark.asyncio
async def test_create_without_an_entity_refuses_an_all_inactive_deployment() -> None:
    """Every company inactive is nobody's book — not a licence to bind NULL."""
    inactive = _entity("GBP")
    inactive.is_active = False
    debit = _account()
    credit = _account()
    db = _InactiveOnlyDb(entities=[inactive], accounts=[debit, credit])

    _install_api_db(db)
    try:
        response = TestClient(app).post(
            "/api/v1/recurring/templates",
            json=_template_body(debit.id, credit.id),
        )
    finally:
        _clear_api_db()

    assert response.status_code == 409, response.text
    assert not any(isinstance(obj, RecurringTemplate) for obj in db.added)
