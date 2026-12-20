"""Contract F1 — CMIF import staging and migration_mode over real Postgres.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database. The
fixture seeds its own entities/users and deletes only the rows those entities
own, so it can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_cmif_import_pg.py -q
"""

from __future__ import annotations

import csv
import io
import os
import uuid
import zipfile
from datetime import date
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.cmif import CMIFImportBatch
from src.models.entity import Entity
from src.models.transaction import Transaction
from src.models.user import User
from src.services.cmif_import_service import (
    CMIFImportError,
    CMIFImportService,
)
from src.services.migration_mode_service import MigrationModeService
from src.services.orchestrator import (
    CounterpartyRequiredError,
    _enforce_approval,
)

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

T0 = date(2026, 6, 30)


# ---------------------------------------------------------------------------
# Bundle helper
# ---------------------------------------------------------------------------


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
            "account_code,name,type,source_id",
            [
                ("1100", "Debtors", "Asset", "s1"),
                ("1200", "Bank", "Asset", "s2"),
                ("2000", "Creditors", "Liability", "s3"),
                ("3000", "Equity", "Equity", "s4"),
                ("3200", "Clearing", "Equity", "s5"),
            ],
        ),
        "contacts.csv": _csv(
            "external_id,name,roles,email,tax_number,currency",
            [("C1", "Acme", "customer", "a@example.com", "", "GBP")],
        ),
        "opening_tb_lines.csv": _csv(
            "account_code,currency,debit,credit",
            [("1200", "GBP", "1000", "0"), ("3200", "GBP", "0", credit)],
        ),
        "open_ar_items.csv": _csv(
            "external_id,kind,contact_id,document_reference,issue_date,"
            "due_date,currency,amount_minor,tax_code,tax_amount_minor,"
            "tax_basis",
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
        "open_ap_items.csv": _csv(
            "external_id,kind,contact_id,document_reference,issue_date,"
            "due_date,currency,amount_minor,tax_code,tax_amount_minor,"
            "tax_basis"
        ),
        "uncleared_bank.csv": _csv(
            "external_id,kind,bank_account_code,issue_date,amount_minor"
        ),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Fixture and cleanup
# ---------------------------------------------------------------------------


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    params = {"entity_id": entity_id}
    await db.execute(
        text("delete from cmif_import_batches where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from entities where id = :entity_id"), params
    )


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        session.info["cmif_entities"] = []
        session.info["cmif_users"] = []
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["cmif_entities"]):
            await _cleanup_entity(session, entity_id)
        for user_id in session.info["cmif_users"]:
            await session.execute(
                text("delete from users where id = :user_id"),
                {"user_id": user_id},
            )
        await session.commit()
    await engine.dispose()


async def _seed(db) -> SimpleNamespace:
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"cmif-{suffix}@example.com",
        hashed_password="x",
        display_name="CMIF Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    db.info["cmif_users"].append(user.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"CMIF Import {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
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
    db.info["cmif_entities"].append(entity.id)
    await db.commit()
    await db.refresh(entity)
    return SimpleNamespace(user=user, entity=entity)


async def _entity_counts(db, entity_id: uuid.UUID) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in (
        "cmif_import_batches",
        "accounts",
        "contacts",
        "transactions",
        "migration_batches",
        "opening_items",
    ):
        counts[table] = int(
            await db.scalar(
                text(f"select count(*) from {table} where entity_id = :entity_id"),
                {"entity_id": entity_id},
            )
        )
    counts["postings"] = int(
        await db.scalar(
            text(
                "select count(*) from postings p "
                "join transactions t on t.id = p.transaction_id "
                "where t.entity_id = :entity_id"
            ),
            {"entity_id": entity_id},
        )
    )
    return counts


# ---------------------------------------------------------------------------
# 1. Staging writes exactly one cmif_import_batches row and nothing else
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmif_import_stages_a_real_zip_with_zero_ledger_writes(db) -> None:
    seed = await _seed(db)
    assert seed.entity.migration_mode is False
    before = await _entity_counts(db, seed.entity.id)
    assert before == {
        "cmif_import_batches": 0,
        "accounts": 0,
        "contacts": 0,
        "transactions": 0,
        "migration_batches": 0,
        "opening_items": 0,
        "postings": 0,
    }

    batch, reused = await CMIFImportService.import_bundle(
        db,
        bundle_bytes=_bundle_bytes(),
        entity_id=seed.entity.id,
        source_platform="xero",
        cutover_date=T0,
        currency="gbp",
        freeze_proof_hash="f" * 64,
        actor_id=seed.user.id,
        commit=True,
    )
    assert reused is False
    assert isinstance(batch, CMIFImportBatch)
    assert batch.id is not None
    assert batch.status == "staged"
    assert batch.source_platform == "xero"
    assert batch.cutover_date == T0
    assert batch.currency == "GBP"
    assert batch.freeze_proof_hash == "f" * 64
    assert batch.manifest_hash is None
    assert batch.created_by == seed.user.id
    assert len(batch.bundle_sha256) == 64
    assert batch.counts["coa_accounts"] == 5
    assert batch.counts["contacts"] == 1
    assert batch.counts["tb_lines"] == 2
    assert batch.counts["open_ar_items"] == 1
    assert batch.counts["open_ap_items"] == 0
    assert batch.counts["uncleared_bank"] == 0
    assert batch.counts["inventory_unmanaged"] is False
    assert (
        batch.staged_bundle["files"]["open_ar_items.csv"][0]["external_id"]
        == "AR-1"
    )

    after = await _entity_counts(db, seed.entity.id)
    expected = dict(before)
    expected["cmif_import_batches"] = 1
    assert after == expected

    # Replay: same row returned, no second row written.
    replay, reused_again = await CMIFImportService.import_bundle(
        db,
        bundle_bytes=_bundle_bytes(),
        entity_id=seed.entity.id,
        source_platform="xero",
        cutover_date=T0,
        currency="GBP",
        freeze_proof_hash="f" * 64,
        actor_id=seed.user.id,
        commit=True,
    )
    assert reused_again is True
    assert replay.id == batch.id
    assert await _entity_counts(db, seed.entity.id) == after

    loaded = await CMIFImportService.get_import(
        db, batch.id, entity_id=seed.entity.id
    )
    assert loaded.id == batch.id

    # An invalid bundle leaves the staging table untouched.
    with pytest.raises(CMIFImportError) as exc:
        await CMIFImportService.import_bundle(
            db,
            bundle_bytes=_bundle_bytes(unbalanced=True),
            entity_id=seed.entity.id,
            source_platform="xero",
            cutover_date=T0,
            currency="GBP",
            commit=True,
        )
    assert exc.value.error_type == "cmif_tb_unbalanced"
    assert await _entity_counts(db, seed.entity.id) == after


# ---------------------------------------------------------------------------
# 2. migration_mode persists and bypasses the posting gates over real rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_migration_mode_persists_and_controls_the_posting_gate(db) -> None:
    seed = await _seed(db)
    entity_id = seed.entity.id

    entity, changed = await MigrationModeService.set_mode(
        db,
        entity_id,
        True,
        actor_id=seed.user.id,
        reason="cutover window",
    )
    assert changed is True
    assert entity.migration_mode is True

    # Reload from the database: the flag is persisted, not just in memory.
    persisted = (
        await db.execute(select(Entity).where(Entity.id == entity_id))
    ).scalar_one()
    assert persisted.migration_mode is True

    # Idempotent second enable.
    _, changed_again = await MigrationModeService.set_mode(
        db, entity_id, True
    )
    assert changed_again is False

    # A transaction that would trip the counterparty gate posts through the
    # gate while migration_mode is true.
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=entity_id,
        description="Cutover posting",
        currency="GBP",
        status="draft",
        total_amount=10_000_000,
        effective_date=T0,
        counterparty_required=True,
        contact_id=None,
    )
    await _enforce_approval(db, tx, seed.user.id)  # no raise

    # Disabling the flag restores the gate.
    disabled, changed_off = await MigrationModeService.set_mode(
        db, entity_id, False, reason="cutover done"
    )
    assert changed_off is True
    assert disabled.migration_mode is False
    await db.refresh(persisted)
    assert persisted.migration_mode is False

    with pytest.raises(CounterpartyRequiredError):
        await _enforce_approval(db, tx, seed.user.id)

    # An uncoupled entity is not affected by this entity's flag.
    other = await _seed(db)
    await MigrationModeService.set_mode(db, entity_id, True)
    other_tx = Transaction(
        id=uuid.uuid4(),
        entity_id=other.entity.id,
        description="Other book posting",
        currency="GBP",
        status="draft",
        total_amount=10_000_000,
        effective_date=T0,
        counterparty_required=True,
        contact_id=None,
    )
    with pytest.raises(CounterpartyRequiredError):
        await _enforce_approval(db, other_tx, other.user.id)
