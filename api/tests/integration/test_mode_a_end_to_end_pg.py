"""Contract F-MA-05 — the Mode A worked example through the MCP tool surface.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database. The
fixture seeds a fresh entity and deletes only the rows that entity owns, so
this file can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_mode_a_end_to_end_pg.py -q

No mocks: every cutover step is a real ``ToolExecutor.execute`` call — the
same path the MCP gateway uses — over the migrated schema. The worked example
is the contract's payload:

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

The evidence pack is written to ``tmp_path`` only. It is canonical JSON
(``sort_keys=True, separators=(",", ":")``) hashed with SHA-256; the test
prints the digest and proves a one-byte tamper fails the stdlib verifier.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.migration import MigrationBatch, OpeningItem
from src.models.transaction import Transaction
from src.models.user import User
from src.services.migration_batch_service import MigrationBatchService
from src.services.report_service import ReportService
from src.services.tool_executor import ToolExecutor
from src.validators.migration import (
    MigrationApprovalRequest,
    MigrationCommitRequest,
)
from src.validators.report import ReportRunRequest

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

T0 = date(2026, 6, 30)
DUE = date(2026, 7, 31)
SCHEDULE_DATE = date(2026, 7, 31)

#: The contract's worked-example amounts, in pence.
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
APPROVAL_AT = datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc)

EVIDENCE_SCHEMA = "ledgerchat.mode-a.evidence/v1"
MANIFEST_SCHEMA = "ledgerchat.mode-a.evidence.manifest/v1"

EXPECTED_COUNTS = {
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
        text("delete from invoices where entity_id = :entity_id"), params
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
# Seed helpers
# ---------------------------------------------------------------------------


async def _seed(db) -> SimpleNamespace:
    """Seed one accrual entity with the worked example's chart of accounts."""
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"mode-a-e2e-{suffix}@example.com",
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
        email=f"mode-a-e2e-approver-{suffix}@example.com",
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
        name=f"Mode A E2E {suffix} Ltd",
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


# ---------------------------------------------------------------------------
# The worked-example payload, as the skill sends it over MCP
# ---------------------------------------------------------------------------


def _tb_postings() -> list[dict]:
    return [
        {"account_code": "1200", "debit_amount": TB_BANK},
        {"account_code": "3200", "debit_amount": TB_AR_NET},
        {"account_code": "3200", "credit_amount": TB_AP_NET},
        {"account_code": "3200", "credit_amount": TB_UNCLEARED},
        {"account_code": "3000", "credit_amount": TB_RETAINED},
    ]


def _opening_items(seed: SimpleNamespace) -> list[dict]:
    """The four worked-example sub-ledger items, with the same source keys."""

    def ar_ap(
        kind: str, external_id: str, reference: str, amount: int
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


def _schedules() -> list[dict]:
    return [
        {
            "description": "Depreciation 07/2026",
            "effective_date": SCHEDULE_DATE.isoformat(),
            "postings": [
                {"account_code": "5000", "debit_amount": DEPRECIATION},
                {"account_code": "1500", "credit_amount": DEPRECIATION},
            ],
        }
    ]


def _payload(seed: SimpleNamespace) -> dict:
    """The complete commit request, before the tool adds ``job_id``."""
    return {
        "opening_tb": {
            "description": "MIG-TB-001",
            "effective_date": T0.isoformat(),
            "postings": _tb_postings(),
        },
        "opening_items": _opening_items(seed),
        "schedules": _schedules(),
        "approval": {
            "name": "A. Accountant",
            "at": APPROVAL_AT.isoformat(),
            "scope": "entity + batch hash",
            "hash": APPROVAL_HASH,
        },
        "freeze_proof_hash": FREEZE_HASH,
        "statement_balances": {"1200": TB_BANK},
    }


def _validate_payload(payload: dict) -> dict:
    """Validation carries the financial payload, not the human controls."""
    return {
        key: payload[key]
        for key in ("opening_tb", "opening_items", "schedules")
    }


# ---------------------------------------------------------------------------
# Tool-call helpers
# ---------------------------------------------------------------------------


async def _stage(db, seed: SimpleNamespace) -> uuid.UUID:
    """Open one staged batch through ``migration.stage_bundle``."""
    envelope = await ToolExecutor.execute(
        db,
        "migration.stage_bundle",
        {
            "entity_id": str(seed.entity.id),
            "source_platform": "sage",
            "cutover_date": T0.isoformat(),
            "currency": "GBP",
            "clearing_account_code": "3200",
            "idempotency_key": str(uuid.uuid4()),
            "tax_basis": "accrual",
            "freeze_proof_hash": FREEZE_HASH,
        },
        user_id=seed.user.id,
    )
    assert envelope["success"] is True, envelope
    assert envelope["result"]["status"] == "staged"
    batch_id = uuid.UUID(envelope["result"]["job_id"])
    # A cutover is committed by a user other than the one who approved it:
    # record the second active user's approval before returning.
    await MigrationBatchService.approve_batch(
        db,
        batch_id,
        MigrationApprovalRequest(scope="staged batch + cutover date", payload_hash="a" * 64),
        seed.approver.id,
        entity_id=seed.entity.id,
    )
    return batch_id


async def _commit(
    db, seed: SimpleNamespace, batch_id: uuid.UUID, payload: dict
) -> dict:
    batch = await db.get(MigrationBatch, batch_id)
    assert batch is not None
    # The service binds the approval hash to the canonical payload, so the
    # caller computes it for THIS batch rather than pasting a fixed string.
    # The payload is updated in place so the evidence pack records the
    # approval that was actually used.
    request = MigrationCommitRequest(**payload)
    payload["approval"]["hash"] = MigrationBatchService.approval_digest(
        batch, request
    )
    batch.approval_payload_hash = MigrationBatchService.payload_digest(
        batch, request
    )
    envelope = await ToolExecutor.execute(
        db,
        "migration.commit",
        {"job_id": str(batch_id), **payload},
        user_id=seed.user.id,
    )
    assert envelope["success"] is True, envelope
    return envelope["result"]


async def _verify(
    db,
    seed: SimpleNamespace,
    batch_id: uuid.UUID,
    statement_balances: dict[str, int] | None = None,
) -> dict:
    params = {"job_id": str(batch_id)}
    if statement_balances is not None:
        params["statement_balances"] = statement_balances
    envelope = await ToolExecutor.execute(
        db, "migration.verify", params, user_id=seed.user.id
    )
    assert envelope["success"] is True, envelope
    return envelope["result"]


async def _batch_items(db, batch_id: uuid.UUID) -> list[OpeningItem]:
    return list(
        (
            await db.execute(
                select(OpeningItem).where(OpeningItem.batch_id == batch_id)
            )
        ).scalars().all()
    )


async def _batch_transaction_count(db, batch_id: uuid.UUID) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.migration_batch_id == batch_id)
        )
    )


def _assert_clean_cutover(verify: dict) -> None:
    """The proof the contract demands: every probe nets to zero."""
    assert verify["ar_control_balance"] == TB_AR_NET
    assert verify["ar_opening_net"] == AR_INVOICE - AR_CREDIT
    assert verify["ar_parity"] == 0
    assert verify["ap_control_balance"] == TB_AP_NET
    assert verify["ap_opening_net"] == AP_BILL
    assert verify["ap_parity"] == 0
    assert verify["clearing_balance"] == 0
    assert verify["bank_book_balance"] == TB_BANK - BANK_WITHDRAWAL
    assert verify["bank_uncleared_net"] == -BANK_WITHDRAWAL
    assert verify["bank_identity"] == 0
    assert verify["variance"] == 0
    assert verify["ok"] is True
    assert verify["target_tb"]["balanced"] is True


# ---------------------------------------------------------------------------
# Evidence pack
# ---------------------------------------------------------------------------


def _verify_evidence_pack(
    pack_path: Path, manifest_path: Path
) -> bool:
    """Recompute the pack's SHA-256 with the standard library only."""
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        raw = pack_path.read_bytes()
    except (OSError, ValueError):
        return False
    if manifest.get("schema") != MANIFEST_SCHEMA:
        return False
    if manifest.get("algorithm") != "sha256":
        return False
    if manifest.get("file") != pack_path.name:
        return False
    if manifest.get("bytes") != len(raw):
        return False
    return manifest.get("sha256") == hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# 1-8. The full worked example, then rollback and a same-key re-commit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_worked_example_runs_through_the_tool_surface_and_its_pack_verifies(
    db, tmp_path, capsys
) -> None:
    seed = await _seed(db)
    payload = _payload(seed)
    clearing_id = seed.accounts["3200"].id

    # ---- 1. capabilities ------------------------------------------------
    envelope = await ToolExecutor.execute(
        db, "migration.capabilities", {}, user_id=seed.user.id
    )
    assert envelope["success"] is True
    capabilities = envelope["result"]
    assert capabilities["supports_atomic_commit"] is True
    assert capabilities["supports_schedules"] is True
    assert capabilities["supports_opening_items"] is True
    assert capabilities["supports_dimensions"] is False
    assert capabilities["supports_inventory"] is False

    # ---- 2. stage_bundle ------------------------------------------------
    batch_id = await _stage(db, seed)

    # ---- 3. validate ----------------------------------------------------
    envelope = await ToolExecutor.execute(
        db,
        "migration.validate",
        {"job_id": str(batch_id), **_validate_payload(payload)},
        user_id=seed.user.id,
    )
    assert envelope["success"] is True, envelope
    assert envelope["result"]["valid"] is True
    assert envelope["result"]["errors"] == []
    assert envelope["result"]["counts"] == EXPECTED_COUNTS

    # ---- 4. commit ------------------------------------------------------
    result = await _commit(db, seed, batch_id, payload)
    assert result["batch_id"] == str(batch_id)
    assert result["status"] == "posted"
    assert result["counts"] == EXPECTED_COUNTS
    _assert_clean_cutover(result["verify"])

    target_tb = {
        line["account_code"]: line["net_amount"]
        for line in result["verify"]["target_tb"]["accounts"]
    }
    assert target_tb["1100"] == TB_AR_NET
    assert target_tb["1200"] == TB_BANK - BANK_WITHDRAWAL
    assert target_tb["2000"] == -TB_AP_NET
    assert target_tb["3200"] == 0
    assert target_tb["3000"] == -TB_RETAINED

    batch = await db.get(MigrationBatch, batch_id)
    assert batch is not None
    assert batch.status == "posted"
    assert await _batch_transaction_count(db, batch_id) == 6
    items = await _batch_items(db, batch_id)
    assert len(items) == 4
    assert all(item.status == "open" for item in items)

    clearing = await db.get(Account, clearing_id)
    assert clearing is not None
    await db.refresh(clearing)
    assert clearing.is_active is False

    # ---- 5. evidence pack ----------------------------------------------
    ar = await ReportService.run_ar_aging(
        db,
        ReportRunRequest(
            template_name="aged_ar",
            start_date=date(2026, 1, 1),
            end_date=DUE,
            entity_id=seed.entity.id,
        ),
        entity_id=seed.entity.id,
    )
    ap = await ReportService.run_ap_aging(
        db,
        ReportRunRequest(
            template_name="aged_ap",
            start_date=date(2026, 1, 1),
            end_date=DUE,
            entity_id=seed.entity.id,
        ),
        entity_id=seed.entity.id,
    )
    assert ar.total_outstanding == TB_AR_NET
    assert ap.total_outstanding == TB_AP_NET

    item_ids = {item.id for item in items}
    ar_lines = [
        line.model_dump(mode="json")
        for line in ar.lines
        if line.opening_item_id in item_ids
    ]
    ap_lines = [
        line.model_dump(mode="json")
        for line in ap.lines
        if line.opening_item_id in item_ids
    ]
    assert len(ar_lines) == 2
    assert len(ap_lines) == 1
    assert sum(line["outstanding"] for line in ar_lines) == TB_AR_NET
    assert sum(line["outstanding"] for line in ap_lines) == TB_AP_NET

    pack = {
        "schema": EVIDENCE_SCHEMA,
        "batch_id": str(batch_id),
        "entity_id": str(seed.entity.id),
        "source": "sage",
        "cutover_date": T0.isoformat(),
        "currency": "GBP",
        "approval": payload["approval"],
        "freeze_proof_hash": FREEZE_HASH,
        "counts": result["counts"],
        "verify": result["verify"],
        "target_tb": result["verify"]["target_tb"],
        "ar_lines": ar_lines,
        "ap_lines": ap_lines,
    }
    canonical = json.dumps(
        pack, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()

    pack_path = tmp_path / "pack.json"
    manifest_path = tmp_path / "manifest.json"
    pack_path.write_bytes(canonical)
    manifest_path.write_text(
        json.dumps(
            {
                "schema": MANIFEST_SCHEMA,
                "algorithm": "sha256",
                "file": pack_path.name,
                "bytes": len(canonical),
                "sha256": digest,
                "canonicalisation": (
                    'json.dumps(sort_keys=True, separators=(",", ":"))'
                ),
            },
            sort_keys=True,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # The written bytes are the canonical form and the pack carries no secrets.
    assert (
        json.dumps(
            json.loads(canonical), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        == canonical
    )
    lowered = canonical.decode("utf-8").lower()
    for marker in (
        "password",
        "secret",
        "token",
        "api_key",
        "apikey",
        "authorization",
        "bearer ",
    ):
        assert marker not in lowered

    print(f"mode-a evidence pack sha256: {digest}")
    assert _verify_evidence_pack(pack_path, manifest_path) is True

    # One byte changes the digest: the offline verifier must refuse it.
    tampered = bytearray(canonical)
    tampered[0] ^= 0x01
    pack_path.write_bytes(bytes(tampered))
    assert _verify_evidence_pack(pack_path, manifest_path) is False
    pack_path.write_bytes(canonical)
    assert _verify_evidence_pack(pack_path, manifest_path) is True

    # ---- 6. verify through the tool ------------------------------------
    verified = await _verify(
        db, seed, batch_id, payload["statement_balances"]
    )
    assert verified["batch_id"] == str(batch_id)
    _assert_clean_cutover(verified)

    # ---- 7. rollback and verify after rollback -------------------------
    envelope = await ToolExecutor.execute(
        db,
        "migration.rollback",
        {"job_id": str(batch_id), "reason": "read-back mismatch"},
        user_id=seed.user.id,
    )
    assert envelope["success"] is True, envelope
    rollback = envelope["result"]
    assert rollback["status"] == "reversed"
    assert rollback["verify"]["variance"] == 0
    assert rollback["verify"]["ok"] is True

    batch = await db.get(MigrationBatch, batch_id)
    assert batch is not None
    await db.refresh(batch)
    assert batch.status == "reversed"
    assert batch.reversed_at is not None
    assert batch.rollback_reason == "read-back mismatch"
    assert all(item.status == "void" for item in await _batch_items(db, batch_id))

    clearing = await db.get(Account, clearing_id)
    await db.refresh(clearing)
    assert clearing.is_active is True

    after_rollback = await _verify(db, seed, batch_id)
    assert after_rollback["ar_parity"] == 0
    assert after_rollback["ap_parity"] == 0
    assert after_rollback["clearing_balance"] == 0
    assert after_rollback["bank_identity"] is None
    assert after_rollback["variance"] == 0
    assert after_rollback["ok"] is True

    # ---- 8. re-commit the same source keys in a new batch ---------------
    second_batch_id = await _stage(db, seed)
    assert second_batch_id != batch_id

    second = await _commit(db, seed, second_batch_id, payload)
    assert second["batch_id"] == str(second_batch_id)
    assert second["status"] == "posted"
    assert second["counts"] == EXPECTED_COUNTS
    _assert_clean_cutover(second["verify"])

    assert await _batch_transaction_count(db, second_batch_id) == 6
    second_items = await _batch_items(db, second_batch_id)
    assert len(second_items) == 4
    assert all(item.status == "open" for item in second_items)

    # The source keys are the same: four void rows and four live rows.
    all_items = list(
        (
            await db.execute(
                select(OpeningItem).where(
                    OpeningItem.entity_id == seed.entity.id
                )
            )
        ).scalars().all()
    )
    assert len(all_items) == 8
    by_key: dict[tuple[str, str], list[str]] = {}
    for item in all_items:
        by_key.setdefault(
            (item.source_system, item.external_id), []
        ).append(item.status)
    assert len(by_key) == 4
    for statuses in by_key.values():
        assert sorted(statuses) == ["open", "void"]

    clearing = await db.get(Account, clearing_id)
    await db.refresh(clearing)
    assert clearing.is_active is False

    printed = capsys.readouterr().out
    assert digest in printed


# ---------------------------------------------------------------------------
# 9. An anonymous commit is refused without posting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_commit_is_refused_without_posting(db) -> None:
    seed = await _seed(db)
    batch_id = await _stage(db, seed)

    envelope = await ToolExecutor.execute(
        db,
        "migration.commit",
        {"job_id": str(batch_id), **_payload(seed)},
        user_id=None,
    )

    assert envelope["success"] is False
    assert "authenticated" in envelope["error"]

    batch = await db.get(MigrationBatch, batch_id)
    assert batch is not None
    await db.refresh(batch)
    assert batch.status == "staged"
    assert batch.posted_at is None
    assert await _batch_transaction_count(db, batch_id) == 0
    assert await _batch_items(db, batch_id) == []
