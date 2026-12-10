"""Contract F-MA-04 — the six migration tools over the real Postgres path.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database. The
tools are driven through ``ToolExecutor.execute`` exactly as the chat and the
MCP gateway drive them; the worked example is the contract's payload:

    Opening TB (stamped with the batch)          DR        CR
      bank 1200                              1,120,000
      clearing 3200                            450,000
      clearing 3200                                        200,000
      clearing 3200                                        120,000
      retained earnings 3000                             1,250,000

    Opening items (each its own two-leg clearing journal)
      ar_invoice      500,000   Dr 1100 / Cr 3200
      ar_credit        50,000   Dr 3200 / Cr 1100
      ap_bill         200,000   Dr 3200 / Cr 2000
      bank_withdrawal 120,000   Dr 3200 / Cr 1200

    Future schedule
      depreciation 07/2026      10,000   Dr 5000 / Cr 1500

No mocks: each test seeds one entity, runs the tool, and reads the committed
rows with SQL. The fixture deletes only the rows that entity owns, so this
file can share the scratch database with the rest of the suite.
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.migration import MigrationBatch, OpeningItem
from src.models.transaction import Transaction
from src.models.user import User
from src.services.migration_batch_service import MigrationBatchService
from src.services.tool_executor import ToolExecutor
from src.validators.migration import (
    MigrationApprovalRequest,
    MigrationCommitRequest,
)

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

T0 = date(2026, 6, 30)
DUE = date(2026, 7, 31)
SCHEDULE_DATE = date(2026, 7, 31)

TB_BANK = 1_120_000
TB_AR_NET = 450_000
TB_AP_NET = 200_000
TB_UNCLEARED = 120_000
TB_RETAINED = 1_250_000
AR_INVOICE = 500_000
AR_CREDIT = 50_000
AP_BILL = 200_000
BANK_WITHDRAWAL = 120_000
DEPRECIATION = 10_000

APPROVAL_HASH = "a" * 64
FREEZE_HASH = "b" * 64

CAPABILITIES = {
    "version": "0.1",
    "cmif_version": "1",
    "supports_atomic_commit": True,
    "supports_schedules": True,
    "supports_dimensions": False,
    "supports_inventory": False,
    "supports_opening_items": True,
}

WORKED_COUNTS = {
    "tb_lines": 5,
    "ar_items": 2,
    "ap_items": 1,
    "bank_items": 1,
    "schedules": 1,
}


# ---------------------------------------------------------------------------
# Fixture — a session on the scratch DB, cleaned after each test
# ---------------------------------------------------------------------------


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    """Delete the rows one seeded entity owns, child tables first."""
    params = {"entity_id": entity_id}
    await db.execute(
        text(
            "delete from approval_steps where approval_request_id in "
            "(select id from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id))"
        ),
        params,
    )
    await db.execute(
        text(
            "delete from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from opening_items where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from transactions where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from migration_batches where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from contacts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from entities where id = :entity_id"), params
    )


@pytest_asyncio.fixture
async def db():
    """A session on the scratch database with per-test cleanup."""
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        session.info["mode_a_entities"] = []
        session.info["mode_a_users"] = []
        session.info["mode_a_factory"] = factory
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["mode_a_entities"]):
            await _cleanup_entity(session, entity_id)
        for user_id in session.info["mode_a_users"]:
            await session.execute(
                text("delete from users where id = :user_id"),
                {"user_id": user_id},
            )
        await session.commit()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Seed and payload helpers
# ---------------------------------------------------------------------------


async def _seed(db) -> SimpleNamespace:
    """Seed one accrual entity with the worked example's chart of accounts."""
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"mode-a-tools-{suffix}@example.com",
        hashed_password="x",
        display_name="Mode A Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    db.info["mode_a_users"].append(user.id)
    await db.flush()

    approver = User(
        id=uuid.uuid4(),
        email=f"mode-a-tools-approver-{suffix}@example.com",
        hashed_password="x",
        display_name="Mode A Approver",
        role="owner",
        is_active=True,
    )
    db.add(approver)
    db.info["mode_a_users"].append(approver.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"Mode A Tools {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=user.id,
        is_active=True,
    )
    db.add(entity)
    db.info["mode_a_entities"].append(entity.id)
    await db.flush()

    def account(code: str, name: str, category: str, type_: str) -> Account:
        row = Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code=code,
            name=name,
            category=category,
            type=type_,
            is_active=True,
        )
        db.add(row)
        return row

    accounts = {
        "1100": account("1100", "Trade Debtors", "Asset", "CurrentAsset"),
        "1200": account("1200", "Bank Current Account", "Asset", "Bank"),
        "1500": account(
            "1500", "Accumulated Depreciation", "Asset", "FixedAsset"
        ),
        "2000": account(
            "2000", "Trade Creditors", "Liability", "CurrentLiability"
        ),
        "3000": account("3000", "Retained Earnings", "Equity", "Equity"),
        "3200": account(
            "3200", "Opening Balance Clearing", "Equity", "Equity"
        ),
        "4000": account("4000", "Sales", "Revenue", "Revenue"),
        "5000": account("5000", "Depreciation Expense", "Expense", "Expense"),
    }

    contact = Contact(
        id=uuid.uuid4(),
        entity_id=entity.id,
        type="both",
        name=f"Counterparty {suffix}",
        email=f"counterparty-{suffix}@example.com",
        country="GB",
        currency="GBP",
    )
    db.add(contact)
    await db.commit()

    return SimpleNamespace(
        user=user,
        approver=approver,
        entity=entity,
        accounts=accounts,
        contact=contact,
    )


def _tb_postings() -> list[dict]:
    return [
        {"account_code": "1200", "debit_amount": TB_BANK},
        {"account_code": "3200", "credit_amount": TB_UNCLEARED},
        {"account_code": "3200", "debit_amount": TB_AR_NET},
        {"account_code": "3200", "credit_amount": TB_AP_NET},
        {"account_code": "3000", "credit_amount": TB_RETAINED},
    ]


def _opening_items(seed: SimpleNamespace) -> list[dict]:
    """The four worked-example sub-ledger items."""
    def ar_ap(
        kind: str,
        external_id: str,
        reference: str,
        amount: int,
    ) -> dict:
        return {
            "kind": kind,
            "source_system": "sage",
            "external_id": external_id,
            "contact_id": str(seed.contact.id),
            "document_reference": reference,
            "issue_date": T0.isoformat(),
            "due_date": DUE.isoformat(),
            "currency": "GBP",
            "amount_minor": amount,
            "tax_code": "20%",
            "tax_amount_minor": 0,
        }

    return [
        ar_ap("ar_invoice", "AR-0001", "INV-MIG-0001", AR_INVOICE),
        ar_ap("ar_credit", "AR-CN-0001", "CN-MIG-0001", AR_CREDIT),
        ar_ap("ap_bill", "AP-0001", "BILL-MIG-0001", AP_BILL),
        {
            "kind": "bank_withdrawal",
            "source_system": "sage",
            "external_id": "BANK-0001",
            "issue_date": T0.isoformat(),
            "currency": "GBP",
            "amount_minor": BANK_WITHDRAWAL,
            "bank_account_code": "1200",
        },
    ]


def _schedule() -> dict:
    return {
        "description": "Depreciation 07/2026",
        "effective_date": SCHEDULE_DATE.isoformat(),
        "postings": [
            {"account_code": "5000", "debit_amount": DEPRECIATION},
            {"account_code": "1500", "credit_amount": DEPRECIATION},
        ],
    }


def _validate_params(
    job_id: uuid.UUID,
    seed: SimpleNamespace,
    *,
    tb_postings: list[dict] | None = None,
) -> dict:
    return {
        "job_id": str(job_id),
        "opening_tb": {
            "description": "MIG-TB-001",
            "effective_date": T0.isoformat(),
            "postings": tb_postings if tb_postings is not None else _tb_postings(),
        },
        "opening_items": _opening_items(seed),
        "schedules": [_schedule()],
    }


def _commit_params(
    job_id: uuid.UUID,
    seed: SimpleNamespace,
    *,
    approval: bool = True,
    batch: MigrationBatch | None = None,
) -> dict:
    params = _validate_params(job_id, seed)
    params["freeze_proof_hash"] = FREEZE_HASH
    params["statement_balances"] = {"1200": TB_BANK}
    if approval:
        params["approval"] = {
            "name": "A. Accountant",
            "at": "2026-06-30T17:00:00+00:00",
            "scope": "entity + batch hash",
            "hash": APPROVAL_HASH,
        }
        if batch is not None:
            # The service checks the hash against the canonical payload; a
            # fixed 64-hex string is not an approval of these numbers.
            request = MigrationCommitRequest(
                **{key: value for key, value in params.items() if key != "job_id"}
            )
            params["approval"]["hash"] = (
                MigrationBatchService.approval_digest(batch, request)
            )
            batch.approval_payload_hash = (
                MigrationBatchService.payload_digest(batch, request)
            )
    return params


async def _bind_payload(db, job_id: uuid.UUID, params: dict) -> None:
    """Record the approver's payload digest for this commit payload.

    The real flow gets it from ``migration.approve``; these tests approve
    before the payload is built, so persist the digest on the batch row.
    """
    batch = await db.get(MigrationBatch, job_id)
    assert batch is not None
    request = MigrationCommitRequest(
        **{key: value for key, value in params.items() if key != "job_id"}
    )
    batch.approval_payload_hash = MigrationBatchService.payload_digest(
        batch, request
    )
    await db.commit()


async def _stage(
    db,
    seed: SimpleNamespace,
    *,
    key: uuid.UUID | None = None,
    include_entity: bool = True,
) -> tuple[uuid.UUID, dict]:
    params = {
        "source_platform": "sage",
        "cutover_date": T0.isoformat(),
        "currency": "GBP",
        "clearing_account_code": "3200",
        "tax_basis": "accrual",
        "manifest_hash": "c" * 64,
        "freeze_proof_hash": FREEZE_HASH,
        "idempotency_key": str(key or uuid.uuid4()),
    }
    if include_entity:
        params["entity_id"] = str(seed.entity.id)
    envelope = await ToolExecutor.execute(
        db, "migration.stage_bundle", params, user_id=seed.user.id
    )
    assert envelope["success"] is True, envelope
    return uuid.UUID(envelope["result"]["job_id"]), params


async def _record_approval(db, seed: SimpleNamespace, job_id: uuid.UUID) -> None:
    """Record the second active user's approval via the same service."""
    await MigrationBatchService.approve_batch(
        db,
        job_id,
        MigrationApprovalRequest(scope="staged batch + cutover date", payload_hash="a" * 64),
        seed.approver.id,
        entity_id=seed.entity.id,
    )


def _other_session(db):
    return db.info["mode_a_factory"]()


async def _fresh_batch(db, batch_id: uuid.UUID) -> MigrationBatch | None:
    async with _other_session(db) as other:
        return await other.get(MigrationBatch, batch_id)


async def _clearing_is_active(db, clearing_id: uuid.UUID) -> bool:
    async with _other_session(db) as other:
        account = await other.get(Account, clearing_id)
        assert account is not None
        return account.is_active


async def _transaction_count(db, batch_id: uuid.UUID) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.migration_batch_id == batch_id)
        )
    )


async def _item_count(db, batch_id: uuid.UUID) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(OpeningItem)
            .where(OpeningItem.batch_id == batch_id)
        )
    )


# ---------------------------------------------------------------------------
# 1. Capabilities
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_capabilities_tool_returns_the_build_flags(db) -> None:
    envelope = await ToolExecutor.execute(
        db, "migration.capabilities", {}, user_id=None
    )

    assert envelope["success"] is True, envelope
    assert envelope["result"] == CAPABILITIES


# ---------------------------------------------------------------------------
# 2. stage_bundle commits a job; the idempotency key makes a retry a refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage_bundle_commits_a_job_and_refuses_a_duplicate_key(db) -> None:
    seed = await _seed(db)

    job_id, params = await _stage(db, seed)
    assert isinstance(job_id, uuid.UUID)

    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "staged"
    assert batch.entity_id == seed.entity.id
    assert batch.source_platform == "sage"
    assert batch.cutover_date == T0
    assert batch.currency == "GBP"
    assert batch.tax_basis == "accrual"
    assert batch.counts is None

    duplicate = await ToolExecutor.execute(
        db, "migration.stage_bundle", params, user_id=seed.user.id
    )
    assert duplicate["success"] is False
    assert duplicate["error_type"] == "duplicate"
    assert "already used" in duplicate["error"]

    count = await db.scalar(select(func.count()).select_from(MigrationBatch))
    assert count == 1

    # entity_id may be omitted: the one active entity is the cutover's.
    resolved_id, _ = await _stage(db, seed, include_entity=False)
    resolved = await _fresh_batch(db, resolved_id)
    assert resolved is not None
    assert resolved.entity_id == seed.entity.id


# ---------------------------------------------------------------------------
# 3. validate is a dry run that answers valid false instead of posting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validate_accepts_the_worked_example_and_refuses_a_bad_tb(
    db,
) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)

    ok = await ToolExecutor.execute(
        db, "migration.validate", _validate_params(job_id, seed)
    )
    assert ok["success"] is True, ok
    assert ok["result"] == {
        "valid": True,
        "errors": [],
        "counts": WORKED_COUNTS,
    }
    assert await _transaction_count(db, job_id) == 0
    assert await _item_count(db, job_id) == 0

    unbalanced = _tb_postings()
    unbalanced[4]["credit_amount"] = TB_RETAINED - 1
    bad = await ToolExecutor.execute(
        db,
        "migration.validate",
        _validate_params(job_id, seed, tb_postings=unbalanced),
    )
    assert bad["success"] is True, bad
    assert bad["result"]["valid"] is False
    assert bad["result"]["counts"] == WORKED_COUNTS
    assert any(
        "unbalanced" in message.lower()
        for message in bad["result"]["errors"]
    )

    control = _tb_postings()
    control[0]["account_code"] = "1100"
    control_result = await ToolExecutor.execute(
        db,
        "migration.validate",
        _validate_params(job_id, seed, tb_postings=control),
    )
    assert control_result["success"] is True, control_result
    assert control_result["result"]["valid"] is False
    assert any(
        "control account" in message.lower()
        for message in control_result["result"]["errors"]
    )

    # A dry run writes nothing, even after the refusals.
    assert await _transaction_count(db, job_id) == 0
    assert await _item_count(db, job_id) == 0
    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "staged"


# ---------------------------------------------------------------------------
# 4. commit posts, stamps the batch and locks the clearing account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_commit_tool_posts_the_worked_example_and_locks_clearing(db) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)
    await _record_approval(db, seed, job_id)
    staged = await _fresh_batch(db, job_id)
    assert staged is not None
    params = _commit_params(job_id, seed, batch=staged)
    await _bind_payload(db, job_id, params)

    envelope = await ToolExecutor.execute(
        db,
        "migration.commit",
        params,
        user_id=seed.user.id,
    )
    assert envelope["success"] is True, envelope

    result = envelope["result"]
    assert result["batch_id"] == str(job_id)
    assert result["status"] == "posted"
    assert result["counts"] == WORKED_COUNTS
    assert result["verify"]["ok"] is True
    assert result["verify"]["variance"] == 0
    assert result["verify"]["ar_parity"] == 0
    assert result["verify"]["ap_parity"] == 0
    assert result["verify"]["clearing_balance"] == 0
    assert result["verify"]["bank_identity"] == 0

    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "posted"
    assert batch.posted_at is not None
    assert batch.approval_name == "Mode A Approver"
    assert batch.approval_scope == "staged batch + cutover date"
    assert batch.approval_hash == params["approval"]["hash"]
    assert batch.freeze_proof_hash == FREEZE_HASH
    assert batch.counts == WORKED_COUNTS

    # 1 TB + 4 items + 1 schedule, all stamped with the batch.
    assert await _transaction_count(db, job_id) == 6
    assert await _item_count(db, job_id) == 4
    assert await _clearing_is_active(db, seed.accounts["3200"].id) is False


# ---------------------------------------------------------------------------
# 5. verify and rollback over the tool surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_and_rollback_tools_net_the_cutover_to_zero(db) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)
    await _record_approval(db, seed, job_id)
    staged = await _fresh_batch(db, job_id)
    assert staged is not None
    params = _commit_params(job_id, seed, batch=staged)
    await _bind_payload(db, job_id, params)
    committed = await ToolExecutor.execute(
        db,
        "migration.commit",
        params,
        user_id=seed.user.id,
    )
    assert committed["success"] is True, committed

    verified = await ToolExecutor.execute(
        db,
        "migration.verify",
        {"job_id": str(job_id), "statement_balances": {"1200": TB_BANK}},
    )
    assert verified["success"] is True, verified
    assert verified["result"]["batch_id"] == str(job_id)
    assert verified["result"]["ok"] is True
    assert verified["result"]["variance"] == 0

    rolled_back = await ToolExecutor.execute(
        db,
        "migration.rollback",
        {"job_id": str(job_id), "reason": "read-back mismatch"},
        user_id=seed.user.id,
    )
    assert rolled_back["success"] is True, rolled_back
    assert rolled_back["result"]["batch_id"] == str(job_id)
    assert rolled_back["result"]["status"] == "reversed"
    assert rolled_back["result"]["counts"] == WORKED_COUNTS
    assert rolled_back["result"]["verify"]["ok"] is True
    assert rolled_back["result"]["verify"]["variance"] == 0

    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "reversed"
    assert batch.reversed_at is not None
    assert batch.rollback_reason == "read-back mismatch"
    assert await _clearing_is_active(db, seed.accounts["3200"].id) is True

    after = await ToolExecutor.execute(
        db, "migration.verify", {"job_id": str(job_id)}
    )
    assert after["success"] is True, after
    assert after["result"]["ok"] is True
    assert after["result"]["variance"] == 0


# ---------------------------------------------------------------------------
# 6. commit is user-aware and never substitutes chat approval for the payload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_or_unapproved_commit_is_refused_before_any_post(
    db,
) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)

    anonymous = await ToolExecutor.execute(
        db, "migration.commit", _commit_params(job_id, seed), user_id=None
    )
    assert anonymous["success"] is False
    assert "authenticated" in anonymous["error"].lower()
    assert await _transaction_count(db, job_id) == 0
    assert await _item_count(db, job_id) == 0
    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "staged"

    unapproved = await ToolExecutor.execute(
        db,
        "migration.commit",
        _commit_params(job_id, seed, approval=False),
        user_id=seed.user.id,
    )
    assert unapproved["success"] is False
    assert unapproved["error_type"] == "approval_required"
    assert "approval" in unapproved["error"].lower()
    assert await _transaction_count(db, job_id) == 0
    assert await _item_count(db, job_id) == 0
    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "staged"
    assert await _clearing_is_active(db, seed.accounts["3200"].id) is True


# ---------------------------------------------------------------------------
# 6b. migration.approve — the MCP path records a second active user
# ---------------------------------------------------------------------------


async def _add_user(db, *, active: bool = True) -> User:
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"mode-a-approver-{suffix}@example.com",
        hashed_password="x",
        display_name="Second Approver",
        role="owner",
        is_active=active,
    )
    db.add(user)
    db.info["mode_a_users"].append(user.id)
    await db.commit()
    return user


async def _approve(db, job_id, user, seed, *, scope="reviewed the opening TB"):
    return await ToolExecutor.execute(
        db,
        "migration.approve",
        {
            "job_id": str(job_id),
            "scope": scope,
            "payload_hash": "a" * 64,
            "entity_id": str(seed.entity.id),
        },
        user_id=user.id,
    )


@pytest.mark.asyncio
async def test_another_active_user_can_approve_through_the_tool(db) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)
    approver = await _add_user(db)

    envelope = await _approve(db, job_id, approver, seed)
    assert envelope["success"] is True, envelope
    assert envelope["result"]["batch_id"] == str(job_id)
    assert envelope["result"]["approver_user_id"] == str(approver.id)

    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.approval_approver_id == approver.id
    assert batch.approval_name == "Second Approver"
    assert batch.approval_scope == "reviewed the opening TB"

    # The approval is what lets the different user commit.
    params = _commit_params(job_id, seed, batch=batch)
    await _bind_payload(db, job_id, params)
    committed = await ToolExecutor.execute(
        db,
        "migration.commit",
        params,
        user_id=seed.user.id,
    )
    assert committed["success"] is True, committed
    assert committed["result"]["status"] == "posted"


@pytest.mark.asyncio
async def test_the_committer_cannot_self_approve_through_the_tools(db) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)

    # The approval tool records the caller honestly; commit then refuses it
    # because the approver and the committer are the same person.
    approved = await _approve(db, job_id, seed.user, seed)
    assert approved["success"] is True, approved
    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.approval_approver_id == seed.user.id

    params = _commit_params(job_id, seed, batch=batch)
    await _bind_payload(db, job_id, params)
    committed = await ToolExecutor.execute(
        db,
        "migration.commit",
        params,
        user_id=seed.user.id,
    )
    assert committed["success"] is False
    assert committed["error_type"] == "approval_separation_required"
    assert await _transaction_count(db, job_id) == 0
    assert await _item_count(db, job_id) == 0
    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.status == "staged"
    assert await _clearing_is_active(db, seed.accounts["3200"].id) is True


@pytest.mark.asyncio
async def test_an_unknown_or_inactive_user_cannot_approve(db) -> None:
    seed = await _seed(db)
    job_id, _ = await _stage(db, seed)

    unknown = await ToolExecutor.execute(
        db,
        "migration.approve",
        {
            "job_id": str(job_id),
            "scope": "unknown caller",
            "payload_hash": "a" * 64,
            "entity_id": str(seed.entity.id),
        },
        user_id=uuid.uuid4(),
        user_role="owner",
    )
    assert unknown["success"] is False
    assert unknown["error_type"] == "approval_required"

    inactive = await _add_user(db, active=False)
    refused = await _approve(db, job_id, inactive, seed)
    assert refused["success"] is False
    assert refused["error_type"] == "approval_required"

    batch = await _fresh_batch(db, job_id)
    assert batch is not None
    assert batch.approval_approver_id is None


# ---------------------------------------------------------------------------
# 7. COA tools write to the resolved company, never to entity_id=NULL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_coa_tools_write_to_the_resolved_entity_not_null(db) -> None:
    seed = await _seed(db)
    entity_id = seed.entity.id

    added = await ToolExecutor.execute(
        db,
        "coa.add_account",
        {
            "code": "5210",
            "name": "Marketing",
            "category": "Expense",
            "type": "Expense",
            "entity_id": str(entity_id),
        },
        user_id=seed.user.id,
    )
    assert added["success"] is True, added
    assert added["result"]["code"] == "5210"

    account = (
        await db.execute(
            select(Account).where(
                Account.code == "5210", Account.entity_id == entity_id
            )
        )
    ).scalar_one_or_none()
    assert account is not None
    assert account.entity_id == entity_id
    unscoped = (
        await db.execute(
            select(Account).where(
                Account.code == "5210", Account.entity_id.is_(None)
            )
        )
    ).scalar_one_or_none()
    assert unscoped is None

    loaded = await ToolExecutor.execute(
        db,
        "coa.load_template",
        {
            "template_name": "uk_limited_company_vat",
            "entity_id": str(entity_id),
        },
        user_id=seed.user.id,
    )
    assert loaded["success"] is True, loaded

    clearing = (
        await db.execute(
            select(Account).where(
                Account.code == "1150", Account.entity_id == entity_id
            )
        )
    ).scalar_one_or_none()
    assert clearing is not None
    assert clearing.name == "Clearing Account"
    conversion = (
        await db.execute(
            select(Account).where(
                Account.code == "3200", Account.entity_id == entity_id
            )
        )
    ).scalar_one_or_none()
    assert conversion is not None
    # The seed already owns 3200 (the batch's clearing account), so the
    # template's dedup keeps it; what matters is that it is scoped to the
    # company and no NULL-scoped copy was created.
    assert conversion.entity_id == entity_id

    # Neither template code exists in the legacy NULL book.
    null_coded = (
        await db.execute(
            select(Account).where(
                Account.code.in_(("1150", "3200")),
                Account.entity_id.is_(None),
            )
        )
    ).scalars().all()
    assert [row.code for row in null_coded] == []


# ---------------------------------------------------------------------------
# 8. The gateway registry carries the seven definitions
# ---------------------------------------------------------------------------


def test_the_gateway_registry_exposes_the_seven_migration_tools() -> None:
    registry_path = os.path.join(REPO_ROOT, "skills", "registry.yaml")
    if not os.path.exists(registry_path):
        pytest.skip("skills/registry.yaml is not mounted in this test container")
    with open(registry_path) as handle:
        tools = {tool["id"]: tool for tool in (yaml.safe_load(handle) or [])}

    expected = {
        "migration.capabilities",
        "migration.stage_bundle",
        "migration.validate",
        "migration.approve",
        "migration.commit",
        "migration.verify",
        "migration.rollback",
    }
    assert expected <= set(tools)
    for tool_id in expected:
        assert tools[tool_id]["category"] == "GL"
        assert tools[tool_id]["inputSchema"]["type"] == "object"
