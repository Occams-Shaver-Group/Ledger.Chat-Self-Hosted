"""Year-end accounts pack on REAL Postgres (Slice 5).

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database.
Each test seeds its own users/entities/accounts and the fixture deletes only
those rows (and restores ``ApprovalSettings``) afterwards.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_year_end_pack_pg.py -q
"""

from __future__ import annotations

import csv
import io
import json
import os
import uuid
import zipfile
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from openpyxl import load_workbook
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.models.year_end import (
    FilingPeriod,
    FiscalYearClose,
    PeriodLock,
    YearEndPackFile,
)
from src.services.year_end_close_service import (
    YearEndCloseService,
    YearEndNotFoundError,
)
from src.services.year_end_pack_service import (
    REQUIRED_PACK_FILES,
    WORKING_PAPER_TABS,
    YearEndPackService,
    sha256_hex,
)

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

FY_START = date(2025, 4, 1)
FY_END = date(2026, 3, 31)


# ---------------------------------------------------------------------------
# Fixture — per-test session, owned rows cleaned, settings restored
# ---------------------------------------------------------------------------


async def _delete_approval_request(db, request_id: uuid.UUID) -> None:
    params = {"request_id": request_id}
    await db.execute(
        text(
            "delete from approval_steps where approval_request_id = :request_id"
        ),
        params,
    )
    await db.execute(
        text(
            "update fiscal_year_closes set approval_request_id = null "
            "where approval_request_id = :request_id"
        ),
        params,
    )
    await db.execute(
        text("delete from approval_requests where id = :request_id"),
        params,
    )


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    params = {"entity_id": entity_id}
    request_ids: set[uuid.UUID] = set()
    rows = await db.execute(
        text(
            "select approval_request_id from fiscal_year_closes "
            "where entity_id = :entity_id "
            "and approval_request_id is not null"
        ),
        params,
    )
    request_ids.update(row[0] for row in rows)
    rows = await db.execute(
        text(
            "select id from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    request_ids.update(row[0] for row in rows)
    for request_id in request_ids:
        await _delete_approval_request(db, request_id)

    await db.execute(
        text("delete from period_locks where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from year_end_audit_events where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text(
            "delete from year_end_pack_files where close_id in "
            "(select id from fiscal_year_closes where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from fiscal_year_closes where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from vat_periods where entity_id = :entity_id"), params
    )
    await db.execute(
        text(
            "delete from reconciliation_sessions where bank_account_id in "
            "(select id from bank_accounts where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from bank_accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from migration_batches where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from invoices where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from contacts where entity_id = :entity_id"), params
    )
    await db.execute(
        text(
            "delete from postings where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from transactions where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from filing_periods where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from entities where id = :entity_id"), params
    )


async def _cleanup_user(db, user_id: uuid.UUID) -> None:
    params = {"user_id": user_id}
    rows = await db.execute(
        text("select id from approval_requests where requested_by = :user_id"),
        params,
    )
    for (request_id,) in list(rows):
        await _delete_approval_request(db, request_id)
    await db.execute(text("delete from users where id = :user_id"), params)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        session.info["yep_entities"] = []
        session.info["yep_users"] = []
        snapshot = (
            await session.execute(
                text(
                    "select dual_approval_enabled, "
                    "dual_approval_threshold_pence, updated_by "
                    "from approval_settings where id = 1"
                )
            )
        ).first()
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["yep_entities"]):
            await _cleanup_entity(session, entity_id)
        if snapshot is not None:
            await session.execute(
                text(
                    "update approval_settings set "
                    "dual_approval_enabled = :dual, "
                    "dual_approval_threshold_pence = :threshold, "
                    "updated_by = :updated_by where id = 1"
                ),
                {
                    "dual": snapshot[0],
                    "threshold": snapshot[1],
                    "updated_by": snapshot[2],
                },
            )
        else:
            await session.execute(
                text("delete from approval_settings where id = 1")
            )
        for user_id in session.info["yep_users"]:
            await _cleanup_user(session, user_id)
        await session.commit()
    await engine.dispose()


@pytest.fixture(autouse=True)
def _stub_pdf_renderer(monkeypatch):
    """Stub the PDF seam (repo pattern) and keep HTML for content assertions."""
    calls: list[str] = []

    def _stub(html: str) -> bytes:
        calls.append(html)
        return b"%PDF-fake\n" + html.encode("utf-8")

    monkeypatch.setattr(
        "src.services.invoice_service.render_pdf_bytes", _stub
    )
    return calls


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _make_user(db, *, role: str = "owner") -> User:
    suffix = uuid.uuid4().hex[:12]
    user = User(
        id=uuid.uuid4(),
        email=f"yep-{role}-{suffix}@example.com",
        hashed_password="x",
        display_name=f"YEP {role.title()} {suffix}",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.info["yep_users"].append(user.id)
    await db.flush()
    return user


async def _make_account(
    db,
    entity_id: uuid.UUID,
    code: str,
    name: str,
    category: str,
    type_: str,
) -> Account:
    row = Account(
        id=uuid.uuid4(),
        entity_id=entity_id,
        code=code,
        name=name,
        category=category,
        type=type_,
        is_active=True,
    )
    db.add(row)
    return row


async def _seed_entity(
    db,
    owner: User,
    *,
    fiscal_year_start: str = "04-01",
    filing_periods: list[tuple[str, date, date, str]] | None = None,
    with_contact: bool = False,
) -> SimpleNamespace:
    suffix = uuid.uuid4().hex[:10]
    entity = Entity(
        id=uuid.uuid4(),
        name=f"Year End {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start=fiscal_year_start,
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=owner.id,
        is_active=True,
    )
    db.add(entity)
    db.info["yep_entities"].append(entity.id)
    await db.flush()

    accounts = {
        "1200": await _make_account(
            db, entity.id, "1200", "Bank Current Account", "Asset", "Bank"
        ),
        "3000": await _make_account(
            db, entity.id, "3000", "Retained Earnings", "Equity", "Equity"
        ),
        "4000": await _make_account(
            db, entity.id, "4000", "Sales Revenue", "Revenue", "Revenue"
        ),
        "5000": await _make_account(
            db, entity.id, "5000", "Operating Expenses", "Expense", "Expense"
        ),
    }
    if filing_periods is None:
        filing_periods = [
            (
                "uk_ct",
                FY_START,
                FY_END,
                f"CT accounting period {FY_START.isoformat()} to {FY_END.isoformat()}",
            )
        ]
    for regime, start, end, label in filing_periods:
        db.add(
            FilingPeriod(
                id=uuid.uuid4(),
                entity_id=entity.id,
                regime=regime,
                start_date=start,
                end_date=end,
                label=label,
            )
        )
    contact = None
    if with_contact:
        contact = Contact(
            id=uuid.uuid4(),
            entity_id=entity.id,
            type="customer",
            name="Acme Customer Ltd",
            email=f"customer-{suffix}@example.com",
            country="GB",
            payment_terms="Net 30",
            status="active",
            currency="GBP",
            total_invoiced=0,
            total_paid=0,
            total_owing=0,
        )
        db.add(contact)
    await db.commit()
    return SimpleNamespace(
        user=owner, entity=entity, accounts=accounts, contact=contact
    )


async def _post_tx(
    db,
    entity: Entity,
    effective_date: date,
    lines: list[tuple[Account, int, int]],
    *,
    description: str = "Test entry",
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        reference=f"JE-T-{uuid.uuid4().hex[:8]}",
        description=description,
        status="posted",
        effective_date=effective_date,
        currency=entity.currency,
        total_amount=sum(debit for _, debit, _ in lines),
        recorded_at=datetime.now(timezone.utc),
    )
    db.add(tx)
    await db.flush()
    for account, debit, credit in lines:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=tx.id,
                account_id=account.id,
                debit_amount=debit,
                credit_amount=credit,
                description=description,
            )
        )
    await db.commit()
    return tx


async def _seed_revenue_and_expense(db, seed: SimpleNamespace) -> None:
    await _post_tx(
        db,
        seed.entity,
        date(2025, 6, 15),
        [
            (seed.accounts["1200"], 100_000, 0),
            (seed.accounts["4000"], 0, 100_000),
        ],
        description="Sale",
    )
    await _post_tx(
        db,
        seed.entity,
        date(2025, 9, 20),
        [
            (seed.accounts["5000"], 40_000, 0),
            (seed.accounts["1200"], 0, 40_000),
        ],
        description="Expense",
    )


async def _pack_rows(db, close_id: uuid.UUID) -> dict[str, YearEndPackFile]:
    stmt = (
        select(YearEndPackFile)
        .where(YearEndPackFile.close_id == close_id)
        .order_by(YearEndPackFile.filename)
        .execution_options(populate_existing=True)
    )
    return {
        row.filename: row for row in (await db.execute(stmt)).scalars().all()
    }


async def _fresh_close(db, close_id: uuid.UUID) -> FiscalYearClose:
    stmt = (
        select(FiscalYearClose)
        .where(FiscalYearClose.id == close_id)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one()


async def _fresh_lock(db, entity_id: uuid.UUID) -> PeriodLock | None:
    stmt = (
        select(PeriodLock)
        .where(PeriodLock.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _trial_totals(
    db, entity_id: uuid.UUID, start: date, end: date
) -> tuple[int, int]:
    coalesced = func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )
    stmt = (
        select(
            func.coalesce(func.sum(Posting.debit_amount), 0),
            func.coalesce(func.sum(Posting.credit_amount), 0),
        )
        .select_from(Posting)
        .join(Transaction, Posting.transaction_id == Transaction.id)
        .where(
            Transaction.entity_id == entity_id,
            Transaction.status.in_(("posted", "reversed")),
            coalesced >= start,
            coalesced <= end,
        )
    )
    row = (await db.execute(stmt)).one()
    return int(row[0] or 0), int(row[1] or 0)


def _pence(text: str) -> int:
    negative = text.startswith("-")
    body = text.lstrip("-")
    whole, _, fraction = body.partition(".")
    value = int(whole or 0) * 100 + int((fraction + "00")[:2])
    return -value if negative else value


def _sheet_values(workbook, title: str) -> list[list]:
    ws = workbook[title]
    return [list(row) for row in ws.iter_rows(values_only=True)]


def _assert_no_sentinels(filename: str, data: bytes, sentinels: list[str]) -> None:
    for sentinel in sentinels:
        assert sentinel.encode("utf-8") not in data, (
            f"secret sentinel leaked into {filename}"
        )


async def _closed_with_activity(db, owner, seed) -> FiscalYearClose:
    await _seed_revenue_and_expense(db, seed)
    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    await YearEndCloseService.review_period(db, close.id)
    return await YearEndCloseService.close_period(db, close.id, owner)


# ---------------------------------------------------------------------------
# 1. Full pack, manifest hashes, ZIP/XLSX, read services, no secrets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_builds_complete_pack(db, monkeypatch) -> None:
    sentinels = [
        "sk-live-SENTINEL-4f1c9b2e",
        "SECRET-SENTINEL-8d3a",
        "llm-config-SENTINEL-7e6f",
    ]
    monkeypatch.setenv("OPENAI_API_KEY", sentinels[0])
    monkeypatch.setenv("SECRET_KEY", sentinels[1])
    monkeypatch.setenv("LLM_CONFIG", sentinels[2])

    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner, with_contact=True)
    closed = await _closed_with_activity(db, owner, seed)

    assert closed.pack_manifest is not None
    manifest = closed.pack_manifest
    assert manifest["period"] == "year ending 2026-03-31"
    assert manifest["prior_close"] is None
    assert manifest["filing_period"]["equal_to_accounting_year"] is True
    assert manifest["superseded"] is False
    assert manifest["warning"]

    files = await _pack_rows(db, closed.id)
    for required in REQUIRED_PACK_FILES:
        assert required in files, f"missing required pack file {required}"

    manifest_files = {entry["filename"]: entry for entry in manifest["files"]}
    assert "manifest.json" not in manifest_files
    assert "accounts-pack.zip" not in manifest_files
    for filename, entry in manifest_files.items():
        row = files[filename]
        assert row.content is not None
        assert row.bytes == entry["bytes"] == len(row.content)
        assert row.sha256 == entry["sha256"] == sha256_hex(row.content)
        assert row.content_type == entry["content_type"]

    # manifest.json and zip rows are persisted with matching hashes.
    for special in ("manifest.json", "accounts-pack.zip"):
        row = files[special]
        assert row.bytes == len(row.content)
        assert row.sha256 == sha256_hex(row.content)
    stored_manifest = json.loads(files["manifest.json"].content.decode("utf-8"))
    assert stored_manifest == manifest

    # ZIP contains every pack file under the entity folder (including manifest).
    zip_row = files["accounts-pack.zip"]
    with zipfile.ZipFile(io.BytesIO(zip_row.content)) as archive:
        names = archive.namelist()
        folder = f"year-end-{seed.entity.name.split()[2].lower()}-ltd-2026-03-31"
        expected_members = {
            f"{folder}/{name}"
            for name in files
            if name != "accounts-pack.zip"
        }
        assert len(names) == len(files) - 1
        assert set(names) == expected_members
        assert archive.read(f"{folder}/00-README.txt") == files[
            "00-README.txt"
        ].content
        assert archive.read(f"{folder}/manifest.json") == files[
            "manifest.json"
        ].content

    # XLSX has all required tabs and totals tie to the CSV and the ledger.
    workbook = load_workbook(io.BytesIO(files["17-working-papers.xlsx"].content))
    assert set(WORKING_PAPER_TABS).issubset(set(workbook.sheetnames))
    assert "Filing Period Accounts" in workbook.sheetnames
    assert "Prior Year Trial Balance" not in workbook.sheetnames
    assert "Prior Year Balance Sheet" not in workbook.sheetnames

    csv_rows = list(
        csv.reader(io.StringIO(files["01-trial-balance.csv"].content.decode()))
    )
    totals_row = next(row for row in csv_rows if len(row) > 3 and row[1] == "Totals")
    csv_debits = _pence(totals_row[2])
    csv_credits = _pence(totals_row[3])
    tb_sheet = _sheet_values(workbook, "Trial Balance")
    xlsx_totals = next(row for row in tb_sheet if row[1] == "Totals")
    ledger_debits, ledger_credits = await _trial_totals(
        db, seed.entity.id, FY_START, FY_END
    )
    assert xlsx_totals[3] == csv_debits == ledger_debits
    assert xlsx_totals[4] == csv_credits == ledger_credits
    assert ledger_debits == ledger_credits
    assert ledger_debits > 0

    # README and contacts exported from the ledger.
    readme = files["00-README.txt"].content.decode()
    assert "No prior close exists; no prior-year comparatives are included." in readme
    assert "Filing period equals the accounting year." in readme
    assert "Acme Customer Ltd" in files["07-contacts.csv"].content.decode()
    assert "Closing Journal" in files["16-closing-journal.pdf"].content.decode()
    assert "1000.00" in files["16-closing-journal.pdf"].content.decode()

    # Read services.
    listed = await YearEndPackService.list_pack_files(db, closed.id)
    assert [row.filename for row in listed] == sorted(files)
    one = await YearEndPackService.get_pack_file(db, closed.id, "00-README.txt")
    assert one.content == files["00-README.txt"].content
    zip_again = await YearEndPackService.get_pack_zip(db, closed.id)
    assert zip_again.filename == "accounts-pack.zip"
    assert zip_again.sha256 == zip_row.sha256
    meta = await YearEndPackService.get_pack_metadata(db, closed.id)
    assert meta["close_id"] == str(closed.id)
    assert meta["period"] == "year ending 2026-03-31"
    assert meta["superseded"] is False
    assert meta["manifest"] == manifest
    assert [entry["filename"] for entry in meta["files"]] == sorted(files)
    with pytest.raises(YearEndNotFoundError):
        await YearEndPackService.get_pack_file(db, closed.id, "missing.txt")
    with pytest.raises(YearEndNotFoundError):
        await YearEndPackService.list_pack_files(db, uuid.uuid4())

    # No secrets sentinel appears in any stored file, zipped member or XLSX cell.
    for filename, row in files.items():
        _assert_no_sentinels(filename, row.content, sentinels)
    with zipfile.ZipFile(io.BytesIO(zip_row.content)) as archive:
        for member in archive.namelist():
            _assert_no_sentinels(member, archive.read(member), sentinels)
    for title in workbook.sheetnames:
        for row in _sheet_values(workbook, title):
            joined = " ".join(str(cell) for cell in row if cell is not None)
            for sentinel in sentinels:
                assert sentinel not in joined


# ---------------------------------------------------------------------------
# 1b. Main P&L is nonzero after close; BS detail rows tie to payloads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_main_pl_nonzero_after_close_and_bs_detail_rows_tie(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    closed = await _closed_with_activity(db, owner, seed)
    assert closed.closing_journal_id is not None

    files = await _pack_rows(db, closed.id)

    # Filtered ledger trading activity: 100,000 revenue - 40,000 expense.
    coalesced = func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )
    filtered_stmt = (
        select(
            func.coalesce(
                func.sum(Posting.credit_amount - Posting.debit_amount), 0
            )
        )
        .select_from(Posting)
        .join(Transaction, Posting.transaction_id == Transaction.id)
        .join(Account, Posting.account_id == Account.id)
        .where(
            Transaction.entity_id == seed.entity.id,
            Transaction.status.in_(("posted", "reversed")),
            coalesced >= FY_START,
            coalesced <= FY_END,
            Account.category.in_(("Revenue", "Expense")),
            Transaction.id != closed.closing_journal_id,
        )
    )
    ledger_profit = int((await db.execute(filtered_stmt)).scalar_one() or 0)
    assert ledger_profit == 60_000

    # Main P&L PDF (stubbed seam returns HTML) shows real P&L amounts.
    pl_pdf = files["02-profit-and-loss.pdf"].content
    assert b"Sales Revenue" in pl_pdf
    assert b"Operating Expenses" in pl_pdf
    assert b'data-amount="100000"' in pl_pdf
    assert b'data-amount="40000"' in pl_pdf
    assert b'data-total="net_profit"' in pl_pdf
    assert b'data-amount="60000"' in pl_pdf

    workbook = load_workbook(
        io.BytesIO(files["17-working-papers.xlsx"].content)
    )
    pl_cells = _sheet_values(workbook, "Profit and Loss")
    revenue_row = next(
        row for row in pl_cells if row and len(row) > 3 and row[1] == "4000"
    )
    assert revenue_row[0] == "Turnover"
    assert revenue_row[2] == "Sales Revenue"
    assert revenue_row[3] == 100_000
    expense_row = next(
        row for row in pl_cells if row and len(row) > 3 and row[1] == "5000"
    )
    assert expense_row[0] == "Administrative Expenses"
    assert expense_row[2] == "Operating Expenses"
    assert expense_row[3] == 40_000
    gross_row = next(
        row
        for row in pl_cells
        if row and len(row) > 3 and row[2] == "Gross Profit"
    )
    assert gross_row[3] == 100_000
    net_row = next(
        row
        for row in pl_cells
        if row and len(row) > 3 and row[2] == "Net Profit"
    )
    assert net_row[3] == 60_000 == ledger_profit

    # Balance Sheet detail lines (XLSX + PDF) show real amounts, tie to subtotal.
    bs_cells = _sheet_values(workbook, "Balance Sheet")
    bank_row = next(
        row for row in bs_cells if row and len(row) > 3 and row[1] == "1200"
    )
    assert bank_row[0] == "Current Assets"
    assert bank_row[2] == "Bank Current Account"
    assert bank_row[3] == 60_000
    ca_subtotal = next(
        row
        for row in bs_cells
        if row
        and len(row) > 3
        and row[0] == "Current Assets"
        and "total" in str(row[2]).lower()
    )
    assert ca_subtotal[3] == bank_row[3] == 60_000
    retained_row = next(
        row for row in bs_cells if row and len(row) > 3 and row[1] == "3000"
    )
    assert retained_row[3] == 60_000

    bs_pdf = files["03-balance-sheet.pdf"].content
    assert b'data-account-code="1200"' in bs_pdf
    assert b"Bank Current Account" in bs_pdf
    assert b'data-amount="60000"' in bs_pdf


# ---------------------------------------------------------------------------
# 2. Filing period differing + CT apportionment + closing-journal exclusion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_filing_period_differs_ct_apportionment_and_closing_excluded(
    db,
) -> None:
    owner = await _make_user(db, role="owner")
    filing_start = date(2025, 10, 1)
    filing_end = date(2026, 9, 30)
    seed = await _seed_entity(
        db,
        owner,
        filing_periods=[
            (
                "uk_ct",
                filing_start,
                filing_end,
                "CT accounting period 2025-10-01 to 2026-09-30",
            )
        ],
    )
    # Outside the filing window (June 2025) but inside the accounting year.
    await _post_tx(
        db,
        seed.entity,
        date(2025, 6, 1),
        [
            (seed.accounts["1200"], 50_000, 0),
            (seed.accounts["4000"], 0, 50_000),
        ],
        description="Sale before filing window",
    )
    # Inside the filing window.
    await _post_tx(
        db,
        seed.entity,
        date(2025, 11, 15),
        [
            (seed.accounts["1200"], 100_000, 0),
            (seed.accounts["4000"], 0, 100_000),
        ],
        description="Sale in filing window",
    )
    await _post_tx(
        db,
        seed.entity,
        date(2026, 2, 10),
        [
            (seed.accounts["5000"], 40_000, 0),
            (seed.accounts["1200"], 0, 40_000),
        ],
        description="Expense in filing window",
    )

    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    await YearEndCloseService.review_period(db, close.id)
    closed = await YearEndCloseService.close_period(db, close.id, owner)

    # The closing journal is dated inside the filing window; the filing P&L
    # must exclude it.
    closing_tx = await db.get(Transaction, closed.closing_journal_id)
    assert closing_tx is not None
    assert filing_start <= closing_tx.effective_date <= filing_end

    files = await _pack_rows(db, closed.id)
    assert "18-filing-period-accounts.pdf" in files
    manifest = closed.pack_manifest
    filing = manifest["filing_period"]
    assert filing["equal_to_accounting_year"] is False
    assert filing["start_date"] == "2025-10-01"
    assert filing["end_date"] == "2026-09-30"
    assert filing["regime"] == "uk_ct"
    assert filing["provisional"] is True
    assert filing["ct_apportionment"] == [
        {
            "start": "2025-10-01",
            "end": "2026-03-31",
            "profit_minor": 60_000,
        },
        {
            "start": "2026-04-01",
            "end": "2026-09-30",
            "profit_minor": 0,
        },
    ]
    assert filing["missing_periods"] == [
        {"start": "2026-04-01", "end": "2026-09-30"}
    ]

    pdf_content = files["18-filing-period-accounts.pdf"].content
    assert b"Filing Period Accounts" in pdf_content
    assert b"PROVISIONAL" in pdf_content
    assert b"600.00" in pdf_content

    readme = files["00-README.txt"].content.decode()
    assert "Filing period differs from the accounting year." in readme
    assert "PROVISIONAL" in readme

    workbook = load_workbook(io.BytesIO(files["17-working-papers.xlsx"].content))
    assert "Filing Period Accounts" in workbook.sheetnames
    filing_cells = _sheet_values(workbook, "Filing Period Accounts")
    flat = [cell for row in filing_cells for cell in row]
    assert "Filing period differs" not in flat  # label text stays factual
    assert "CT Apportionment" in flat
    net_rows = [row for row in filing_cells if row and "Net profit" in row]
    assert net_rows, "filing P&L net profit row missing"
    # Filtered ledger: 100,000 revenue - 40,000 expense = 60,000 pence.
    net_row = net_rows[0]
    assert net_row[net_row.index("Net profit") + 1] == 60_000
    assert any(
        row and row[0] == "Balance Sheet" for row in filing_cells
    )
    # Filing-period BS detail rows render real amounts (not zeros) and tie.
    filing_bank = next(
        row
        for row in filing_cells
        if row
        and len(row) > 3
        and row[0] == "Current Assets"
        and row[1] == "1200"
    )
    assert filing_bank[2] == "Bank Current Account"
    assert filing_bank[3] == 110_000
    filing_ca_total = next(
        row
        for row in filing_cells
        if row
        and len(row) > 3
        and row[0] == "Current Assets"
        and "total" in str(row[2]).lower()
    )
    assert filing_ca_total[3] == filing_bank[3] == 110_000
    assert b"Bank Current Account" in pdf_content
    assert b"1100.00" in pdf_content


# ---------------------------------------------------------------------------
# 3. Prior-year comparatives
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prior_year_comparatives(db) -> None:
    owner = await _make_user(db, role="owner")
    fy1_start, fy1_end = date(2024, 4, 1), date(2025, 3, 31)
    seed = await _seed_entity(
        db,
        owner,
        filing_periods=[
            ("uk_ct", fy1_start, fy1_end, "CT 2024-04-01 to 2025-03-31"),
            ("uk_ct", FY_START, FY_END, "CT 2025-04-01 to 2026-03-31"),
        ],
    )
    await _post_tx(
        db,
        seed.entity,
        date(2024, 6, 15),
        [
            (seed.accounts["1200"], 80_000, 0),
            (seed.accounts["4000"], 0, 80_000),
        ],
        description="Prior-year sale",
    )
    await _post_tx(
        db,
        seed.entity,
        date(2024, 9, 1),
        [
            (seed.accounts["5000"], 30_000, 0),
            (seed.accounts["1200"], 0, 30_000),
        ],
        description="Prior-year expense",
    )
    close1 = await YearEndCloseService.open_period(db, seed.entity.id, fy1_end)
    await YearEndCloseService.review_period(db, close1.id)
    closed1 = await YearEndCloseService.close_period(db, close1.id, owner)
    assert closed1.pack_manifest["prior_close"] is None
    files1 = await _pack_rows(db, closed1.id)
    wb1 = load_workbook(io.BytesIO(files1["17-working-papers.xlsx"].content))
    assert "Prior Year Trial Balance" not in wb1.sheetnames
    assert "Prior Year Balance Sheet" not in wb1.sheetnames
    assert "No prior close exists" in files1["00-README.txt"].content.decode()

    await _post_tx(
        db,
        seed.entity,
        date(2025, 6, 15),
        [
            (seed.accounts["1200"], 120_000, 0),
            (seed.accounts["4000"], 0, 120_000),
        ],
        description="Current-year sale",
    )
    await _post_tx(
        db,
        seed.entity,
        date(2025, 9, 1),
        [
            (seed.accounts["5000"], 50_000, 0),
            (seed.accounts["1200"], 0, 50_000),
        ],
        description="Current-year expense",
    )
    close2 = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    await YearEndCloseService.review_period(db, close2.id)
    closed2 = await YearEndCloseService.close_period(db, close2.id, owner)

    manifest2 = closed2.pack_manifest
    assert manifest2["prior_close"] is not None
    assert manifest2["prior_close"]["close_id"] == str(closed1.id)
    assert manifest2["prior_close"]["end_date"] == "2025-03-31"

    files2 = await _pack_rows(db, closed2.id)
    wb2 = load_workbook(io.BytesIO(files2["17-working-papers.xlsx"].content))
    assert "Prior Year Trial Balance" in wb2.sheetnames
    assert "Prior Year Balance Sheet" in wb2.sheetnames
    prior_tb = _sheet_values(wb2, "Prior Year Trial Balance")
    totals = next(row for row in prior_tb if row[1] == "Totals")
    assert totals[3] == totals[4]
    assert totals[3] > 0
    prior_bs = _sheet_values(wb2, "Prior Year Balance Sheet")
    assert len(prior_bs) > 1
    prior_bank = next(
        row for row in prior_bs if row and len(row) > 3 and row[1] == "1200"
    )
    assert prior_bank[2] == "Bank Current Account"
    assert prior_bank[3] == 50_000
    prior_ca_total = next(
        row
        for row in prior_bs
        if row
        and len(row) > 3
        and row[0] == "Current Assets"
        and "total" in str(row[2]).lower()
    )
    assert prior_ca_total[3] == prior_bank[3] == 50_000
    assert (
        "Prior-year comparatives included"
        in files2["00-README.txt"].content.decode()
    )


# ---------------------------------------------------------------------------
# 4. Superseded labelling and immutable stored bytes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reopen_marks_pack_superseded_files_unchanged(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    closed = await _closed_with_activity(db, owner, seed)
    before = await _pack_rows(db, closed.id)
    assert before
    snapshot = {
        name: (row.id, row.sha256, row.bytes, row.content)
        for name, row in before.items()
    }
    readme_before = (await YearEndPackService.get_pack_file(
        db, closed.id, "00-README.txt"
    )).content
    zip_before = (await YearEndPackService.get_pack_zip(db, closed.id)).content

    reopened = await YearEndCloseService.reopen_period(
        db, closed.id, owner, "Correct classification"
    )
    assert reopened.pack_superseded_at is not None

    after = await _pack_rows(db, closed.id)
    assert set(after) == set(before)
    for name, row in after.items():
        original_id, original_sha, original_bytes, original_content = snapshot[name]
        assert row.id == original_id
        assert row.sha256 == original_sha
        assert row.bytes == original_bytes
        assert row.content == original_content

    meta = await YearEndPackService.get_pack_metadata(db, closed.id)
    assert meta["superseded"] is True
    assert meta["superseded_at"] is not None
    # The manifest is immutable: its build-time superseded flag stays False.
    assert meta["manifest"]["superseded"] is False

    readme_after = await YearEndPackService.get_pack_file(
        db, closed.id, "00-README.txt"
    )
    assert readme_after.content == readme_before
    zip_after = await YearEndPackService.get_pack_zip(db, closed.id)
    assert zip_after.content == zip_before


# ---------------------------------------------------------------------------
# 5. Zero-activity close still builds a pack
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_activity_close_builds_pack(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    await YearEndCloseService.review_period(db, close.id)
    closed = await YearEndCloseService.close_period(db, close.id, owner)
    assert closed.net_profit_minor == 0
    assert closed.closing_journal_id is None
    assert closed.pack_manifest is not None
    assert closed.pack_manifest["prior_close"] is None

    files = await _pack_rows(db, closed.id)
    for required in REQUIRED_PACK_FILES:
        assert required in files
    assert "No closing journal (zero activity close)" in files[
        "16-closing-journal.pdf"
    ].content.decode()
    csv_rows = list(
        csv.reader(io.StringIO(files["01-trial-balance.csv"].content.decode()))
    )
    totals = next(row for row in csv_rows if len(row) > 3 and row[1] == "Totals")
    assert _pence(totals[2]) == 0
    assert _pence(totals[3]) == 0
    wb = load_workbook(io.BytesIO(files["17-working-papers.xlsx"].content))
    assert "Closing Journal" in wb.sheetnames
    assert "Period: year ending 2026-03-31" in files[
        "00-README.txt"
    ].content.decode()
    with zipfile.ZipFile(io.BytesIO(files["accounts-pack.zip"].content)) as zf:
        assert any(name.endswith("/00-README.txt") for name in zf.namelist())


# ---------------------------------------------------------------------------
# 6. Pack failure rolls back the close atomically
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pack_failure_rolls_back_close(db, monkeypatch) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    await _seed_revenue_and_expense(db, seed)
    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    close_id = close.id
    entity_id = seed.entity.id
    await YearEndCloseService.review_period(db, close_id)

    async def _fail_build(db_session, close_row, entity=None, *, generated_at=None):
        raise RuntimeError("pack build failed")

    monkeypatch.setattr(
        YearEndPackService, "build_pack", staticmethod(_fail_build)
    )
    with pytest.raises(RuntimeError, match="pack build failed"):
        await YearEndCloseService.close_period(db, close_id, owner)

    fresh = await _fresh_close(db, close_id)
    assert fresh.status == "review"
    assert fresh.closed_at is None
    assert fresh.closing_journal_id is None
    assert fresh.pack_manifest is None
    lock = await _fresh_lock(db, entity_id)
    assert lock is None or lock.locked_through is None
    files = await _pack_rows(db, close_id)
    assert files == {}
    tx_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.entity_id == entity_id)
            )
        ).scalar_one()
    )
    assert tx_count == 2  # only the seeded sale and expense survive
