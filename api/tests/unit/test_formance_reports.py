"""Unit tests for the Formance-derived report engine (Contract F9).

Scripted fake Formance (balances + cursor-paged transactions) over a real
in-memory SQLite COA: every report computed correctly from a known ledger
state, identities enforced (violation fixtures raise ReportEngineError),
unknown codes raise, £0.01 exactness survives, posted/reversed scope
filtering, pagination followed, sign conventions for credit accounts, and
the P&L/BS/TB cross-check against the Postgres ReportService.

The static binding tests parse the F8 SKILL.md Construction rules and
assert the engine's line-item code/class tables match — the catalog stays
the spec. The binding is per-GROUP (not per-report unions): moving a code
between line-item groups (e.g. 6310 overheads -> direct_costs) fails the
suite. The P&L assembly guard is tested by misassembling a section and
asserting ReportEngineError.
"""

from __future__ import annotations

import copy
import json
import re
import uuid
from unittest.mock import AsyncMock
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config.database import Base
from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.transaction import Posting, Transaction
from src.services import formance_reports as fr
from src.services.ledger_parity import _parse_balances
from src.services.formance_reports import (
    LINE_ITEM_CLASSES,
    LINE_ITEM_CODES,
    ReportEngineError,
    build_code_class_map,
    generate_ap_aging,
    generate_ar_aging,
    generate_bs,
    generate_cash_flow,
    generate_funds,
    generate_pl,
    generate_tb,
    verify_against_postgres,
)

GBP = "GBP/2"
REPO_ROOT = Path(__file__).resolve().parents[3]
REPORTS_DIR = REPO_ROOT / "skills" / "catalog" / "reports"
COA_DIR = REPO_ROOT / "api" / "src" / "coa_templates"

_SQLITE_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        code VARCHAR(10) NOT NULL UNIQUE,
        name VARCHAR(255) NOT NULL,
        category VARCHAR(20) NOT NULL,
        type VARCHAR(30) NOT NULL,
        parent_id CHAR(36),
        entity_id CHAR(36),
        vat_rate VARCHAR(10),
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        reference VARCHAR(14) UNIQUE,
        description TEXT,
        contact_id CHAR(36),
        entity_id CHAR(36),
        document_reference VARCHAR(64),
        counterparty_required BOOLEAN NOT NULL DEFAULT 0,
        total_amount INTEGER,
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        exchange_rate_e8 BIGINT,
        base_currency VARCHAR(3),
        mirror_hub_account_code VARCHAR(10),
        status VARCHAR(10) NOT NULL DEFAULT 'draft',
        effective_date DATE,
        idempotency_key CHAR(36) UNIQUE,
        recorded_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS postings (
        created_by CHAR(36),
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        transaction_id CHAR(36) NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
        account_id CHAR(36) NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
        debit_amount INTEGER NOT NULL DEFAULT 0,
        credit_amount INTEGER NOT NULL DEFAULT 0,
        description TEXT,
        asset VARCHAR(20),
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vat_lines (
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        posting_id CHAR(36) NOT NULL REFERENCES postings(id) ON DELETE CASCADE,
        vat_rate VARCHAR(10) NOT NULL,
        vat_amount INTEGER NOT NULL,
        net_amount INTEGER NOT NULL,
        vat_type VARCHAR(6) NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entities (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        name VARCHAR(255) NOT NULL,
        legal_type VARCHAR(30) NOT NULL DEFAULT 'limited_company',
        framework VARCHAR(20) NOT NULL DEFAULT 'uk-gaap',
        jurisdiction CHAR(2) NOT NULL DEFAULT 'GB',
        tax_system VARCHAR(16) NOT NULL DEFAULT 'vat',
        accounting_basis VARCHAR(8) NOT NULL DEFAULT 'accrual',
        fiscal_year_start VARCHAR(5) NOT NULL DEFAULT '04-06',
        vat_registered BOOLEAN NOT NULL DEFAULT 0,
        vat_number VARCHAR(20),
        vat_scheme VARCHAR(10),
        address_line1 VARCHAR(255),
        address_line2 VARCHAR(255),
        city VARCHAR(100),
        postcode VARCHAR(20),
        country VARCHAR(100) NOT NULL DEFAULT 'United Kingdom',
        company_number VARCHAR(20),
        email VARCHAR(255),
        phone VARCHAR(50),
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        ledger_name VARCHAR(64) NOT NULL,
        setup_state VARCHAR(16) NOT NULL DEFAULT 'none',
        created_by CHAR(36) NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # Contract F42 — the counterparty join reads this table.
    """
    CREATE TABLE IF NOT EXISTS contacts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        type VARCHAR(10) NOT NULL,
        name VARCHAR(255) NOT NULL,
        company VARCHAR(255),
        email VARCHAR(255),
        phone VARCHAR(50),
        address_line1 VARCHAR(255),
        address_line2 VARCHAR(255),
        city VARCHAR(100),
        postcode VARCHAR(10),
        country VARCHAR(2) NOT NULL DEFAULT 'GB',
        vat_number VARCHAR(20),
        payment_terms VARCHAR(50) NOT NULL DEFAULT 'Net 30',
        default_gl_account_id CHAR(36),
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        status VARCHAR(10) NOT NULL DEFAULT 'active',
        total_invoiced INTEGER NOT NULL DEFAULT 0,
        total_paid INTEGER NOT NULL DEFAULT 0,
        total_owing INTEGER NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


def _standard_coa_rows() -> list[tuple[str, str, str, str]]:
    """Build a COA covering every engine line-item code, from the tables."""
    rows: dict[str, tuple[str, str]] = {}

    def add(codes: tuple[str, ...], category: str, type_: str) -> None:
        for code in codes:
            rows.setdefault(code, (category, type_))

    pl = LINE_ITEM_CODES["profit-and-loss"]
    bs = LINE_ITEM_CODES["balance-sheet"]
    add(pl["revenue"], "Revenue", "Revenue")
    add(pl["direct_costs"], "Expense", "DirectCost")
    add(pl["overheads"], "Expense", "Expense")
    add(pl["staff_costs"], "Expense", "Expense")
    add(pl["depreciation"], "Expense", "Expense")
    add(pl["finance_costs"], "Expense", "Expense")
    add(pl["corporation_tax"], "Liability", "CurrentLiability")
    add(bs["bank"], "Asset", "Bank")
    add(bs["current_assets"], "Asset", "CurrentAsset")
    add(bs["fixed_assets"], "Asset", "FixedAsset")
    add(bs["accumulated_depreciation"], "Asset", "FixedAsset")
    add(bs["current_liabilities"], "Liability", "CurrentLiability")
    add(bs["vat"], "Liability", "CurrentLiability")
    add(bs["long_term_liabilities"], "Liability", "LongTermLiability")
    add(bs["equity"], "Equity", "Equity")
    add(bs["contra_equity"], "Equity", "Equity")
    return [
        (code, f"Account {code}", category, type_)
        for code, (category, type_) in sorted(rows.items())
    ]


async def _make_db(
    coa_rows: list[tuple[str, str, str, str]] | None = None,
) -> tuple[Any, AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        try:
            await conn.run_sync(Base.metadata.create_all)
        except SQLAlchemyError:
            for ddl in _SQLITE_SCHEMA:
                await conn.execute(text(ddl))

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    db = session_factory()
    now = datetime.now(UTC)
    for code, name, category, type_ in (coa_rows or _standard_coa_rows()):
        db.add(
            Account(
                id=uuid.uuid4(),
                code=code,
                name=name,
                category=category,
                type=type_,
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
    await db.commit()
    return engine, db


class ScriptedFormance:
    """Scripted fake Formance: cursor-paged transactions + fixed balances."""

    def __init__(self, transactions=None, balances=None, page_size=None) -> None:
        self.transactions = list(transactions or [])
        self.balances = dict(balances or {})
        self.page_size = page_size
        self.list_calls: list[dict] = []
        self.balance_calls: list[dict] = []

    async def list_transactions(self, ledger, page_size=None, after=None):
        self.list_calls.append(
            {"ledger": ledger, "page_size": page_size, "after": after}
        )
        size = (
            self.page_size
            if self.page_size is not None
            else (page_size or len(self.transactions))
        )
        txs = sorted(self.transactions, key=lambda t: t.get("txid", 0))
        if after is not None:
            txs = [t for t in txs if t.get("txid", 0) > int(after)]
        batch = txs[:size]
        rest = txs[size:]
        if rest:
            cursor = {"hasMore": True, "next": str(batch[-1]["txid"])}
        else:
            cursor = {"hasMore": False}
        return {"cursor": cursor, "data": copy.deepcopy(batch)}

    async def get_balances(self, ledger, address=None):
        self.balance_calls.append({"ledger": ledger, "address": address})
        data = []
        for addr, value in self.balances.items():
            # A dict value scripts a multi-asset account (``{asset: amount}``);
            # a bare value keeps the legacy single ``GBP/2`` shape.
            balances = (
                {asset: str(amount) for asset, amount in value.items()}
                if isinstance(value, dict)
                else {"GBP/2": str(value)}
            )
            data.append({"address": addr, "balances": balances})
        return {"data": data}


@dataclass
class World:
    db: AsyncSession
    engine: Any
    fake: ScriptedFormance
    ids: dict[str, uuid.UUID]
    period_start: date
    period_end: date

    async def close(self) -> None:
        await self.db.close()
        await self.engine.dispose()

    def id(self, key: str) -> str:
        return str(self.ids[key])


async def make_world(
    monkeypatch,
    *,
    entries=None,
    balances=None,
    coa_rows=None,
    page_size=None,
    period_start=date(2026, 1, 1),
    period_end=date(2026, 12, 31),
) -> World:
    """Real SQLite COA/scope + scripted Formance, patched into the engine.

    ``entries``: list of (key, status, timestamp, postings, metadata) where
    metadata is a dict or None (None strips the metadata key entirely).
    """
    engine, db = await _make_db(coa_rows)
    fake = ScriptedFormance(balances=balances, page_size=page_size)
    ids: dict[str, uuid.UUID] = {}
    now = datetime.now(UTC)
    for i, (key, status, timestamp, postings, metadata) in enumerate(
        entries or [], start=1
    ):
        txid = uuid.uuid4()
        ids[key] = txid
        db.add(
            Transaction(
                id=txid,
                reference=f"JE-2026-{i:04d}",
                description=key,
                currency="GBP",
                status=status,
                effective_date=period_start,
                total_amount=0,
                created_at=now,
                updated_at=now,
            )
        )
        mirror: dict = {
            "txid": i,
            "reference": f"JE-2026-{i:04d}",
            "timestamp": timestamp,
            "postings": copy.deepcopy(postings),
        }
        if metadata is not None:
            meta = dict(metadata)
            meta.setdefault("transaction_id", str(txid))
            mirror["metadata"] = meta
        fake.transactions.append(mirror)
    await db.commit()
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)
    return World(db, engine, fake, ids, period_start, period_end)


def _sale_posting(amount: str) -> dict:
    return {"source": "4000", "destination": "1100", "amount": amount, "asset": GBP}


# ---------------------------------------------------------------------------
# Canonical flow scenario: capital, sale + VAT, supplier + VAT, depreciation,
# loan drawdown, loan interest, rent — all within the 2026 period.
# ---------------------------------------------------------------------------

CANONICAL_ENTRIES = [
    ("capital", "posted", "2026-01-05T09:00:00+00:00", [
        {"source": "3000", "destination": "1000", "amount": "20000.00", "asset": GBP},
        {"source": "3000", "destination": "1320", "amount": "4000.00", "asset": GBP},
    ], {}),
    ("sale", "posted", "2026-02-10T09:00:00+00:00", [
        {"source": "4000", "destination": "1100", "amount": "1000.00", "asset": GBP},
        {"source": "2210", "destination": "1100", "amount": "200.00", "asset": GBP},
    ], {}),
    ("supplier", "posted", "2026-03-01T09:00:00+00:00", [
        {"source": "2000", "destination": "5000", "amount": "900.00", "asset": GBP},
        {"source": "2000", "destination": "2220", "amount": "180.00", "asset": GBP},
    ], {}),
    ("depreciation", "posted", "2026-04-01T09:00:00+00:00", [
        {"source": "1360", "destination": "6500", "amount": "100.00", "asset": GBP},
    ], {}),
    ("loan", "posted", "2026-05-01T09:00:00+00:00", [
        {"source": "2100", "destination": "1000", "amount": "5000.00", "asset": GBP},
    ], {}),
    ("interest", "posted", "2026-06-01T09:00:00+00:00", [
        {"source": "1000", "destination": "6410", "amount": "50.00", "asset": GBP},
    ], {}),
    ("rent", "posted", "2026-07-01T09:00:00+00:00", [
        {"source": "1000", "destination": "6000", "amount": "300.00", "asset": GBP},
    ], {}),
]

# Expected P&L over the canonical flows (integer pence).
CANONICAL_PL = {
    "revenue": 100000,
    "direct_costs": 90000,
    "overheads": 30000,
    "staff_costs": 0,
    "depreciation": 10000,
    "finance_costs": 5000,
    "corporation_tax": 0,
    "gross_profit": 10000,
    "operating_profit": -30000,
    "profit_before_tax": -35000,
    "profit": -35000,
}

# Expected cash flow / funds over the canonical flows.
CANONICAL_CF = {
    "operating": -35000,
    "investing": -400000,
    "financing": 2900000,
    "net_change": 2465000,
    "bank_opening": 0,
    "bank_closing": 2465000,
}
CANONICAL_FUNDS = {
    "sources_total": 2875000,
    "applications_total": 2875000,
    "wc_movement": 2475000,
    "ca_delta": 2585000,
    "cl_delta": 110000,
}


async def _canonical_world(monkeypatch, **kwargs) -> World:
    kwargs.setdefault("balances", {"1000": "24650.00"})
    return await make_world(monkeypatch, entries=CANONICAL_ENTRIES, **kwargs)


# ---------------------------------------------------------------------------
# build_code_class_map
# ---------------------------------------------------------------------------


def test_build_code_class_map_from_dicts_and_orm() -> None:
    dict_rows = [{"code": "1000", "category": "Asset", "type": "Bank"}]
    assert build_code_class_map(dict_rows) == {"1000": "Asset (Bank)"}

    class FakeAccount:
        code = "2000"
        category = "Liability"
        type = "CurrentLiability"

    assert build_code_class_map([FakeAccount()]) == {
        "2000": "Liability (CurrentLiability)"
    }


# ---------------------------------------------------------------------------
# P&L
# ---------------------------------------------------------------------------


async def test_pl_known_scenario_correct(monkeypatch) -> None:
    world = await _canonical_world(monkeypatch)
    try:
        report = await generate_pl(
            world.db, "main", world.period_start, world.period_end
        )
        assert report["identity_ok"] is True
        assert report["totals"] == {
            "revenue": CANONICAL_PL["revenue"],
            "direct_costs": CANONICAL_PL["direct_costs"],
            "expenses": (
                CANONICAL_PL["overheads"]
                + CANONICAL_PL["staff_costs"]
                + CANONICAL_PL["depreciation"]
                + CANONICAL_PL["finance_costs"]
            ),
            "corporation_tax": 0,
        }
        assert report["subtotals"] == {
            "gross_profit": 10000,
            "operating_profit": -30000,
            "profit_before_tax": -35000,
        }
        assert report["profit"] == -35000

        by_code = {
            line["code"]: line["amount"]
            for section in report["sections"].values()
            for line in section
        }
        assert by_code["4000"] == 100000
        assert by_code["5000"] == 90000
        assert by_code["6000"] == 30000
        assert by_code["6500"] == 10000
        assert by_code["6410"] == 5000
        assert by_code["2040"] == 0
    finally:
        await world.close()


async def test_pl_sign_conventions_revenue_positive_expenses_positive(monkeypatch) -> None:
    world = await _canonical_world(monkeypatch)
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        sections = report["sections"]
        assert all(line["amount"] >= 0 for line in sections["revenue"])
        assert all(line["amount"] >= 0 for line in sections["direct_costs"])
        assert all(line["amount"] >= 0 for line in sections["overheads"])
        assert report["profit"] == report["totals"]["revenue"] - sum(
            section_total
            for section_total in (
                report["totals"]["direct_costs"],
                report["totals"]["expenses"],
                report["totals"]["corporation_tax"],
            )
        )
    finally:
        await world.close()


async def test_pl_corporation_tax_charge_and_payment(monkeypatch) -> None:
    entries = [
        ("sale", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("1000.00")], {}),
        ("provision", "posted", "2026-01-03T00:00:00+00:00", [
            {"source": "2040", "destination": "3020", "amount": "100.00", "asset": GBP},
        ], {}),
        ("payment", "posted", "2026-01-04T00:00:00+00:00", [
            {"source": "1000", "destination": "2040", "amount": "40.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        # Charge = credit flow on 2040 (the provision). The payment is a
        # balance-sheet movement and never reduces the charge.
        assert report["totals"]["corporation_tax"] == 10000
        assert report["profit"] == 100000 - 10000
    finally:
        await world.close()


async def test_pl_guard_fires_when_section_drops_a_line(monkeypatch) -> None:
    """The assembly guard is load-bearing: a section that silently drops a
    line item must raise (assembled subtotal != independent raw flow
    total), not return a quietly wrong P&L."""
    world = await _canonical_world(monkeypatch)
    try:
        real = fr._pl_from_flows

        def misassembled(debit, credit, class_map, name_map):
            body = real(debit, credit, class_map, name_map)
            body["sections"]["overheads"] = body["sections"]["overheads"][1:]
            return body

        monkeypatch.setattr(fr, "_pl_from_flows", misassembled)
        with pytest.raises(
            ReportEngineError, match="P&L section misassembled"
        ) as info:
            await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert "overheads" in str(info.value)
    finally:
        await world.close()


async def test_pl_guard_fires_when_tax_line_dropped(monkeypatch) -> None:
    entries = [
        ("sale", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("1000.00")], {}),
        ("provision", "posted", "2026-01-03T00:00:00+00:00", [
            {"source": "2040", "destination": "3020", "amount": "100.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        real = fr._pl_from_flows

        def misassembled(debit, credit, class_map, name_map):
            body = real(debit, credit, class_map, name_map)
            body["sections"]["corporation_tax"] = []
            return body

        monkeypatch.setattr(fr, "_pl_from_flows", misassembled)
        with pytest.raises(
            ReportEngineError, match="corporation_tax"
        ) as info:
            await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert "P&L section misassembled" in str(info.value)
    finally:
        await world.close()


async def test_pl_empty_period_all_zero(monkeypatch) -> None:
    world = await make_world(monkeypatch, entries=[])
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert report["profit"] == 0
        assert report["totals"]["revenue"] == 0
        assert all(
            line["amount"] == 0
            for section in report["sections"].values()
            for line in section
        )
    finally:
        await world.close()


async def test_pl_penny_exactness(monkeypatch) -> None:
    entries = [
        ("a", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("0.01")], {}),
        ("b", "posted", "2026-01-03T00:00:00+00:00", [_sale_posting("123.45")], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert report["totals"]["revenue"] == 1 + 12345
        assert report["profit"] == 12346
    finally:
        await world.close()


async def test_pl_unparseable_amount_raises(monkeypatch) -> None:
    entries = [
        ("bad", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("abc")], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        with pytest.raises(ReportEngineError, match="unparseable posting amount"):
            await generate_pl(world.db, "main", world.period_start, world.period_end)
    finally:
        await world.close()


async def test_pl_unknown_code_raises(monkeypatch) -> None:
    entries = [
        ("bad", "posted", "2026-01-02T00:00:00+00:00", [
            {"source": "4000", "destination": "9999", "amount": "10.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        with pytest.raises(ReportEngineError, match="9999"):
            await generate_pl(world.db, "main", world.period_start, world.period_end)
    finally:
        await world.close()


async def test_flow_scope_filtering_posted_reversed_only(monkeypatch) -> None:
    foreign = uuid.uuid4()
    entries = [
        ("posted_ok", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("10.00")], {}),
        ("draft_out", "draft", "2026-01-03T00:00:00+00:00", [_sale_posting("10.00")], {}),
        ("reversed_ok", "reversed", "2026-01-04T00:00:00+00:00", [_sale_posting("10.00")], {}),
        ("no_meta", "posted", "2026-01-05T00:00:00+00:00", [_sale_posting("10.00")], None),
        ("foreign_id", "posted", "2026-01-06T00:00:00+00:00", [_sale_posting("10.00")],
         {"transaction_id": str(foreign)}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert report["totals"]["revenue"] == 2000
    finally:
        await world.close()


async def test_pagination_followed(monkeypatch) -> None:
    entries = [
        (f"t{i}", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("10.00")], {})
        for i in range(5)
    ]
    world = await make_world(monkeypatch, entries=entries, page_size=2)
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert report["totals"]["revenue"] == 5000
        afters = [call["after"] for call in world.fake.list_calls]
        assert afters == [None, "2", "4"]
        assert all(call["page_size"] == 500 for call in world.fake.list_calls)
    finally:
        await world.close()


async def test_timestamp_period_filtering(monkeypatch) -> None:
    entries = [
        ("before", "posted", "2025-12-31T23:59:59+00:00", [_sale_posting("10.00")], {}),
        ("start_edge", "posted", "2026-01-01T00:00:00+00:00", [_sale_posting("10.00")], {}),
        ("end_edge", "posted", "2026-12-31T23:59:59+00:00", [_sale_posting("10.00")], {}),
        ("after", "posted", "2027-01-01T00:00:00+00:00", [_sale_posting("10.00")], {}),
        ("no_ts", "posted", None, [_sale_posting("10.00")], {}),
        ("bad_ts", "posted", "not-a-timestamp", [_sale_posting("10.00")], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        report = await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert report["totals"]["revenue"] == 4000
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Balance sheet
# ---------------------------------------------------------------------------

BS_BALANCES = {
    "1000": "1910.00",
    "1100": "1200.00",
    "1110": "40.00",
    "1310": "500.00",
    "1320": "2500.00",
    "1360": "-500.00",
    "2000": "-1000.00",
    "2010": "-250.00",
    "2040": "-361.00",
    "2100": "-1000.00",
    "2210": "-20.00",
    "2220": "20.00",
    "3000": "-1500.00",
    "3020": "-1539.00",
}


async def _bs_world(monkeypatch, balances=None) -> World:
    return await make_world(monkeypatch, entries=[], balances=balances or BS_BALANCES)


async def test_bs_known_scenario_correct_and_signs(monkeypatch) -> None:
    world = await _bs_world(monkeypatch)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert report["totals"] == {
            "assets": 565000,
            "liabilities": 261100,
            "equity": 303900,
            "liabilities_and_equity": 565000,
        }
        sections = report["sections"]
        by_code = {
            line["code"]: line["amount"]
            for section in (
                sections["bank"],
                sections["current_assets"],
                sections["fixed_assets"],
                sections["accumulated_depreciation"],
            )
            for line in section
        }
        assert by_code["1000"] == 191000
        assert by_code["1100"] == 120000
        assert by_code["1110"] == 4000
        assert by_code["1310"] == 50000
        assert by_code["1320"] == 250000
        assert by_code["1360"] == -50000

        liab = {line["code"]: line["amount"] for line in sections["current_liabilities"]}
        assert liab["2000"] == 100000
        assert liab["2010"] == 25000
        assert liab["2040"] == 36100
        assert liab["VAT"] == 0
        lt = {line["code"]: line["amount"] for line in sections["long_term_liabilities"]}
        assert lt["2100"] == 100000
        assert lt["2110"] == 0
        eq = {line["code"]: line["amount"] for line in sections["equity"]}
        assert eq["3000"] == 150000
        assert eq["3020"] == 153900
    finally:
        await world.close()


async def test_bs_vat_net_positive_shown_as_liability(monkeypatch) -> None:
    balances = {"2210": "-200.00", "2220": "80.00", "1000": "120.00"}
    world = await _bs_world(monkeypatch, balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["vat_net"] == 12000
        vat_line = next(
            line for line in report["sections"]["current_liabilities"]
            if line["code"] == "VAT"
        )
        assert vat_line["amount"] == 12000
        assert report["totals"] == {
            "assets": 12000,
            "liabilities": 12000,
            "equity": 0,
            "liabilities_and_equity": 12000,
        }
    finally:
        await world.close()


async def test_bs_vat_net_negative_reduces_liabilities(monkeypatch) -> None:
    """F26: a negative VAT net stays a signed liability line (it is NEVER
    reclassified to a 1130 asset) so the engine matches the Postgres
    ReportService exactly."""
    balances = {"2210": "-80.00", "2220": "200.00", "1000": "120.00", "3000": "-240.00"}
    world = await _bs_world(monkeypatch, balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["vat_net"] == -12000
        recoverable = [
            line for line in report["sections"]["current_assets"]
            if line["code"] == "1130"
        ]
        # a zero-balance 1130 COA line may exist; the VAT amount must NOT
        # be reclassified onto it
        assert all(line["amount"] == 0 for line in recoverable)
        vat_line = next(
            line for line in report["sections"]["current_liabilities"]
            if line["code"] == "VAT"
        )
        assert vat_line["amount"] == -12000
        assert report["totals"]["assets"] == 12000
        assert report["totals"]["liabilities"] == -12000
        assert report["totals"]["equity"] == 24000
        assert report["totals"]["liabilities_and_equity"] == 12000
    finally:
        await world.close()


async def test_bs_identity_violation_raises(monkeypatch) -> None:
    balances = {"1000": "100.00", "3000": "-101.00"}
    world = await _bs_world(monkeypatch, balances)
    try:
        with pytest.raises(ReportEngineError, match="balance sheet identity violated") as exc_info:
            await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert "prior profit 0" in str(exc_info.value)
    finally:
        await world.close()


async def test_bs_unknown_code_raises(monkeypatch) -> None:
    world = await _bs_world(monkeypatch, {"9999": "10.00"})
    try:
        with pytest.raises(ReportEngineError, match="9999"):
            await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
    finally:
        await world.close()


async def test_bs_penny_exactness(monkeypatch) -> None:
    balances = {"1000": "0.01", "3000": "-0.01"}
    world = await _bs_world(monkeypatch, balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["totals"]["assets"] == 1
        assert report["totals"]["equity"] == 1
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Balance sheet — Contract F24: profit_for_period (flow-derived current
# profit in equity; identity assets == liabilities + equity + profit)
# ---------------------------------------------------------------------------


def _profit_line(report: dict) -> dict:
    return next(
        line
        for line in report["sections"]["equity"]
        if line["code"] == "profit_for_period"
    )


def _retained_line(report: dict) -> dict:
    return next(
        line
        for line in report["sections"]["equity"]
        if line["code"] == "retained_earnings_brought_forward"
    )


async def test_bs_current_profit_capital_plus_expense(monkeypatch) -> None:
    """A posted expense no longer breaks the identity: the equity section
    carries profit_for_period = −expense (exact pence) and the identity
    holds with assets == liabilities + equity (accounts + profit)."""
    entries = [
        ("capital", "posted", "2026-01-05T09:00:00+00:00", [
            {"source": "3000", "destination": "1000", "amount": "1000.00", "asset": GBP},
        ], {}),
        ("expense", "posted", "2026-02-01T09:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "50.00", "asset": GBP},
        ], {}),
    ]
    balances = {"1000": "950.00", "6000": "50.00", "3000": "-1000.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert _profit_line(report) == {
            "code": "profit_for_period",
            "name": "Profit for the period",
            "amount": -5000,
        }
        eq = {line["code"]: line["amount"] for line in report["sections"]["equity"]}
        assert eq["3000"] == 100000
        assert report["totals"] == {
            "assets": 95000,
            "liabilities": 0,
            "equity": 95000,
            "liabilities_and_equity": 95000,
        }
    finally:
        await world.close()


async def test_bs_current_profit_income_only(monkeypatch) -> None:
    """Income-only period: profit_for_period is positive revenue and the
    identity holds (assets == equity accounts + profit)."""
    entries = [
        ("sale", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("10.00")], {}),
    ]
    balances = {"1100": "10.00", "4000": "-10.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert _profit_line(report)["amount"] == 1000
        assert report["totals"] == {
            "assets": 1000,
            "liabilities": 0,
            "equity": 1000,
            "liabilities_and_equity": 1000,
        }
    finally:
        await world.close()


async def test_bs_current_profit_live_60_shape(monkeypatch) -> None:
    """The live £60 supplier-invoice shape: Dr 5000 5,000p expense, Dr 2220
    1,000p VAT input, Cr 2000 6,000p creditors → profit −5,000p, VAT
    recoverable 1,000p in assets, identity exact in pence."""
    entries = [
        ("supplier", "posted", "2026-10-02T09:00:00+00:00", [
            {"source": "2000", "destination": "5000", "amount": "50.00", "asset": GBP},
            {"source": "2000", "destination": "2220", "amount": "10.00", "asset": GBP},
        ], {}),
    ]
    balances = {"5000": "50.00", "2220": "10.00", "2000": "-60.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert _profit_line(report)["amount"] == -5000
        assert report["vat_net"] == -1000
        assert report["totals"] == {
            "assets": 0,
            "liabilities": 5000,
            "equity": -5000,
            "liabilities_and_equity": 0,
        }
    finally:
        await world.close()


async def test_bs_current_profit_period_start_filtering(monkeypatch) -> None:
    """Contract F40: the fiscal-window ``period_start`` splits the profit
    flows — the pre-window expense lands on
    ``retained_earnings_brought_forward`` and only the in-window flow
    stays in ``profit_for_period``. The all-time balances need NO closing
    entry (bank keeps carrying the pre-window cash effect); dropping the
    window (legacy inception semantics) lets both expenses flow into the
    single profit line and the identity still holds."""
    entries = [
        ("capital", "posted", "2026-01-05T09:00:00+00:00", [
            {"source": "3000", "destination": "1000", "amount": "1000.00", "asset": GBP},
        ], {}),
        ("expense_pre", "posted", "2026-02-01T09:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "50.00", "asset": GBP},
        ], {}),
        ("expense_in", "posted", "2026-07-01T09:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "20.00", "asset": GBP},
        ], {}),
    ]
    # All-time Formance balances: NO closing entries — the pre-window
    # expense's bank effect stays in 1000 and its P&L effect is absorbed
    # by the retained-earnings line.
    balances = {"1000": "930.00", "3000": "-1000.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(
            world.db,
            "main",
            as_at=date(2026, 12, 31),
            period_start=date(2026, 6, 1),
        )
        assert report["identity_ok"] is True
        assert _retained_line(report)["amount"] == -5000
        assert _profit_line(report)["amount"] == -2000
        assert report["totals"] == {
            "assets": 93000,
            "liabilities": 0,
            "equity": 93000,
            "liabilities_and_equity": 93000,
        }
        # Inception (no window): no prior line, both expenses flow into
        # the profit line, and the identity still holds.
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert _profit_line(report)["amount"] == -7000
        assert all(
            line["code"] != "retained_earnings_brought_forward"
            for line in report["sections"]["equity"]
        )
        assert report["totals"]["equity"] == 93000
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Balance sheet — Contract F40: retained earnings brought forward
# (prior-window profit; identity assets == liabilities + equity +
# prior profit + current profit)
# ---------------------------------------------------------------------------


async def test_bs_live_regression_prior_wages_je(monkeypatch) -> None:
    """The live 422 shape: a pre-fiscal-year wages JE (dr 6600 125,000p /
    cr 1000 91,250p / cr 2030 33,750p) whose bank/PAYE effects stay in the
    all-time balances while the P&L effect predates ``period_start``.
    Without a prior line the identity is short by exactly 125,000p; with
    it the numbers reconcile exactly:
    1,956,750 == 196,750 + 1,000,000 + (−125,000) + 885,000."""
    entries = [
        ("capital", "posted", "2025-06-01T09:00:00+00:00", [
            {"source": "3000", "destination": "1000", "amount": "10000.00", "asset": GBP},
        ], {}),
        ("wages_prior", "posted", "2025-08-31T09:00:00+00:00", [
            {"source": "1000", "destination": "6600", "amount": "912.50", "asset": GBP},
            {"source": "2030", "destination": "6600", "amount": "337.50", "asset": GBP},
        ], {}),
        ("loan", "posted", "2025-09-01T09:00:00+00:00", [
            {"source": "2100", "destination": "1000", "amount": "1630.00", "asset": GBP},
        ], {}),
        ("revenue_in", "posted", "2026-07-01T09:00:00+00:00", [
            {"source": "4000", "destination": "1100", "amount": "8900.00", "asset": GBP},
        ], {}),
        ("expense_in", "posted", "2026-08-01T09:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "50.00", "asset": GBP},
        ], {}),
    ]
    balances = {
        "1000": "10667.50",
        "1100": "8900.00",
        "2030": "-337.50",
        "2100": "-1630.00",
        "3000": "-10000.00",
        "4000": "-8900.00",
        "6000": "50.00",
        "6600": "1250.00",
    }
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(
            world.db,
            "main",
            as_at=date(2026, 12, 31),
            period_start=date(2026, 6, 4),
        )
        assert report["identity_ok"] is True
        assert _retained_line(report) == {
            "code": "retained_earnings_brought_forward",
            "name": "Retained earnings brought forward",
            "amount": -125000,
        }
        assert _profit_line(report)["amount"] == 885000
        assert report["totals"] == {
            "assets": 1956750,
            "liabilities": 196750,
            "equity": 1760000,
            "liabilities_and_equity": 1956750,
        }
    finally:
        await world.close()


async def test_bs_prior_flows_net_revenue_minus_expense(monkeypatch) -> None:
    """Pre-window flows net into the retained line: +50,000p revenue −
    20,000p expense → prior 30,000p; the identity holds with the bank
    carrying the net effect."""
    entries = [
        ("rev_prior", "posted", "2025-05-01T09:00:00+00:00", [
            {"source": "4000", "destination": "1000", "amount": "500.00", "asset": GBP},
        ], {}),
        ("exp_prior", "posted", "2025-06-01T09:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "200.00", "asset": GBP},
        ], {}),
    ]
    balances = {"1000": "300.00", "4000": "-500.00", "6000": "200.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(
            world.db,
            "main",
            as_at=date(2026, 12, 31),
            period_start=date(2026, 6, 4),
        )
        assert report["identity_ok"] is True
        assert _retained_line(report)["amount"] == 30000
        assert _profit_line(report)["amount"] == 0
        assert report["totals"] == {
            "assets": 30000,
            "liabilities": 0,
            "equity": 30000,
            "liabilities_and_equity": 30000,
        }
    finally:
        await world.close()


async def test_bs_no_prior_flows_zero_line_still_present(monkeypatch) -> None:
    """No pre-window flows: the retained line is present at zero (the
    window is set) and the identity is unchanged."""
    entries = [
        ("sale", "posted", "2026-07-01T09:00:00+00:00", [_sale_posting("10.00")], {}),
    ]
    balances = {"1100": "10.00", "4000": "-10.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(
            world.db,
            "main",
            as_at=date(2026, 12, 31),
            period_start=date(2026, 6, 4),
        )
        assert report["identity_ok"] is True
        assert _retained_line(report) == {
            "code": "retained_earnings_brought_forward",
            "name": "Retained earnings brought forward",
            "amount": 0,
        }
        assert _profit_line(report)["amount"] == 1000
        assert report["totals"]["equity"] == 1000
    finally:
        await world.close()


async def test_bs_period_start_none_keeps_legacy_identity(monkeypatch) -> None:
    """Legacy inception semantics: with no ``period_start`` there is NO
    retained line and the identity stays
    assets == liabilities + equity + current_profit."""
    entries = [
        ("capital", "posted", "2026-01-05T09:00:00+00:00", [
            {"source": "3000", "destination": "1000", "amount": "1000.00", "asset": GBP},
        ], {}),
        ("expense", "posted", "2026-02-01T09:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "50.00", "asset": GBP},
        ], {}),
    ]
    balances = {"1000": "950.00", "3000": "-1000.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert all(
            line["code"] != "retained_earnings_brought_forward"
            for line in report["sections"]["equity"]
        )
        assert _profit_line(report)["amount"] == -5000
        assert report["totals"] == {
            "assets": 95000,
            "liabilities": 0,
            "equity": 95000,
            "liabilities_and_equity": 95000,
        }
    finally:
        await world.close()


async def test_bs_boundary_timestamp_at_period_start_is_current(monkeypatch) -> None:
    """A tx timestamped EXACTLY at ``period_start`` belongs to the CURRENT
    window (inclusive start), never the prior window."""
    entries = [
        ("expense_at_start", "posted", "2026-06-04T00:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "50.00", "asset": GBP},
        ], {}),
    ]
    balances = {"1000": "-50.00", "6000": "50.00"}
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        report = await generate_bs(
            world.db,
            "main",
            as_at=date(2026, 12, 31),
            period_start=date(2026, 6, 4),
        )
        assert report["identity_ok"] is True
        assert _retained_line(report)["amount"] == 0
        assert _profit_line(report)["amount"] == -5000
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Trial balance
# ---------------------------------------------------------------------------


async def test_tb_known_scenario_two_columns_by_sign(monkeypatch) -> None:
    world = await _bs_world(monkeypatch)
    try:
        report = await generate_tb(world.db, "main", as_at=date(2026, 12, 31))
        assert report["identity_ok"] is True
        assert report["total_debits"] == 617000
        assert report["total_credits"] == 617000
        rows = {row["code"]: row for row in report["accounts"]}
        assert rows["1000"]["debit"] == 191000 and rows["1000"]["credit"] == 0
        assert rows["1360"]["debit"] == 0 and rows["1360"]["credit"] == 50000
        assert rows["2000"]["debit"] == 0 and rows["2000"]["credit"] == 100000
        assert rows["3020"]["credit"] == 153900
        assert rows["2220"]["debit"] == 2000 and rows["2220"]["credit"] == 0
        for row in report["accounts"]:
            assert row["balance"] == row["debit"] - row["credit"]
            assert row["debit"] == 0 or row["credit"] == 0
    finally:
        await world.close()


async def test_tb_identity_violation_raises(monkeypatch) -> None:
    world = await _bs_world(monkeypatch, {"1000": "100.00", "2000": "-99.00"})
    try:
        with pytest.raises(ReportEngineError, match="trial balance does not balance"):
            await generate_tb(world.db, "main", as_at=date(2026, 12, 31))
    finally:
        await world.close()


async def test_tb_unknown_code_raises(monkeypatch) -> None:
    world = await _bs_world(monkeypatch, {"9999": "10.00"})
    try:
        with pytest.raises(ReportEngineError, match="9999"):
            await generate_tb(world.db, "main", as_at=date(2026, 12, 31))
    finally:
        await world.close()


async def test_tb_penny_exactness(monkeypatch) -> None:
    world = await _bs_world(monkeypatch, {"1000": "0.01", "3000": "-0.01"})
    try:
        report = await generate_tb(world.db, "main", as_at=date(2026, 12, 31))
        assert report["total_debits"] == 1
        assert report["total_credits"] == 1
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Cash flow
# ---------------------------------------------------------------------------


async def test_cash_flow_known_scenario(monkeypatch) -> None:
    world = await _canonical_world(monkeypatch)
    try:
        report = await generate_cash_flow(
            world.db, "main", world.period_start, world.period_end
        )
        assert report["identity_ok"] is True
        assert report["subtotals"] == {
            "operating": CANONICAL_CF["operating"],
            "investing": CANONICAL_CF["investing"],
            "financing": CANONICAL_CF["financing"],
        }
        assert report["reconciliation"] == {
            "net_change_in_cash": CANONICAL_CF["net_change"],
            "bank_opening": 0,
            "bank_closing": CANONICAL_CF["bank_closing"],
        }
        operating = report["sections"]["operating"]
        assert operating[0]["amount"] == CANONICAL_PL["profit"]
        assert operating[1]["amount"] == 10000  # depreciation add-back
        by_code = {line["code"]: line["amount"] for line in operating[2:]}
        assert by_code["1100"] == -120000
        assert by_code["2000"] == 108000
        assert by_code["VAT"] == 2000
        assert report["sections"]["investing"][0]["amount"] == -400000
        financing = {
            line["code"]: line["amount"] for line in report["sections"]["financing"]
        }
        assert financing["2100"] == 500000
        assert financing["3000"] == 2400000
    finally:
        await world.close()


async def test_cash_flow_identity_violation_raises(monkeypatch) -> None:
    entries = [
        ("equity_direct", "posted", "2026-01-02T00:00:00+00:00", [
            {"source": "3020", "destination": "1000", "amount": "50.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries, balances={"1000": "50.00"})
    try:
        with pytest.raises(ReportEngineError, match="cash flow identity violated") as info:
            await generate_cash_flow(world.db, "main", world.period_start, world.period_end)
        assert "3020" in str(info.value)
    finally:
        await world.close()


async def test_cash_flow_scope_and_period_filtering(monkeypatch) -> None:
    entries = [
        ("in", "posted", "2026-01-02T00:00:00+00:00", [_sale_posting("100.00")], {}),
        ("draft", "draft", "2026-01-03T00:00:00+00:00", [_sale_posting("100.00")], {}),
        ("future", "posted", "2027-01-01T00:00:00+00:00", [_sale_posting("100.00")], {}),
    ]
    world = await make_world(monkeypatch, entries=entries, balances={"1100": "100.00"})
    try:
        report = await generate_cash_flow(
            world.db, "main", world.period_start, world.period_end
        )
        # Only the in-scope sale moves debtors: operating = profit + Δ1100.
        assert report["subtotals"]["operating"] == 10000 - 10000
        assert report["reconciliation"]["net_change_in_cash"] == 0
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Funds
# ---------------------------------------------------------------------------


async def test_funds_known_scenario(monkeypatch) -> None:
    world = await _canonical_world(monkeypatch)
    try:
        report = await generate_funds(
            world.db, "main", world.period_start, world.period_end
        )
        assert report["identity_ok"] is True
        assert report["totals"] == {
            "sources": CANONICAL_FUNDS["sources_total"],
            "applications": CANONICAL_FUNDS["applications_total"],
        }
        sources = {line["code"]: line["amount"] for line in report["sources"]}
        assert sources["PROFIT"] == CANONICAL_PL["profit"]
        assert sources["6500"] == 10000
        assert sources["2100"] == 500000
        assert sources["3000"] == 2400000
        applications = {
            line["code"]: line["amount"] for line in report["applications"]
        }
        assert applications["1300-1350"] == 400000
        assert applications["WC"] == CANONICAL_FUNDS["wc_movement"]
        assert report["working_capital_split"] == {
            "current_assets": CANONICAL_FUNDS["ca_delta"],
            "current_liabilities": CANONICAL_FUNDS["cl_delta"],
            "net": CANONICAL_FUNDS["wc_movement"],
        }
    finally:
        await world.close()


async def test_funds_working_capital_decrease_presented_as_source(monkeypatch) -> None:
    entries = [
        ("expense_paid", "posted", "2026-01-02T00:00:00+00:00", [
            {"source": "1000", "destination": "6000", "amount": "100.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        report = await generate_funds(
            world.db, "main", world.period_start, world.period_end
        )
        sources = {line["code"]: line["amount"] for line in report["sources"]}
        assert sources["PROFIT"] == -10000
        assert sources["WC"] == 10000
        assert report["totals"]["sources"] == report["totals"]["applications"] == 0
        assert report["working_capital_split"]["net"] == -10000
    finally:
        await world.close()


async def test_funds_identity_violation_raises(monkeypatch) -> None:
    entries = [
        ("equity_direct", "posted", "2026-01-02T00:00:00+00:00", [
            {"source": "3020", "destination": "1000", "amount": "50.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        with pytest.raises(ReportEngineError, match="funds identity violated"):
            await generate_funds(world.db, "main", world.period_start, world.period_end)
    finally:
        await world.close()


async def test_unknown_code_raises_for_all_flow_reports(monkeypatch) -> None:
    entries = [
        ("bad", "posted", "2026-01-02T00:00:00+00:00", [
            {"source": "4000", "destination": "9999", "amount": "10.00", "asset": GBP},
        ], {}),
    ]
    world = await make_world(monkeypatch, entries=entries)
    try:
        for generate in (generate_pl, generate_cash_flow, generate_funds):
            with pytest.raises(ReportEngineError, match="9999"):
                await generate(world.db, "main", world.period_start, world.period_end)
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# verify_against_postgres — cross-check against the Postgres ReportService
# ---------------------------------------------------------------------------

VERIFY_ENTRIES = [
    ("sale", "posted", "2026-01-02T00:00:00+00:00", [
        {"source": "4000", "destination": "1100", "amount": "1000.00", "asset": GBP},
    ], {}),
    ("costs", "posted", "2026-01-03T00:00:00+00:00", [
        {"source": "1000", "destination": "5000", "amount": "900.00", "asset": GBP},
    ], {}),
    ("depreciation", "posted", "2026-01-04T00:00:00+00:00", [
        {"source": "1360", "destination": "6500", "amount": "100.00", "asset": GBP},
    ], {}),
]

VERIFY_BALANCES = {
    "1100": "1000.00",
    "1000": "-900.00",
    "1360": "-100.00",
    "4000": "-1000.00",
    "5000": "900.00",
    "6500": "100.00",
}


async def _verify_world(monkeypatch, *, entries=None, balances=None) -> World:
    """Mirror the flows into real Posting rows so the Postgres ReportService
    sees the same ledger the scripted Formance serves."""
    world = await make_world(
        monkeypatch,
        entries=entries if entries is not None else VERIFY_ENTRIES,
        balances=balances if balances is not None else VERIFY_BALANCES,
    )
    result = await world.db.execute(select(Account))
    accounts = {a.code: a for a in result.scalars().all()}
    for key, _, _, postings, _ in (
        entries if entries is not None else VERIFY_ENTRIES
    ):
        txid = world.ids[key]
        for posting in postings:
            amount = int(Decimal(posting["amount"]) * 100)
            world.db.add(
                Posting(
                    transaction_id=txid,
                    account_id=accounts[posting["destination"]].id,
                    debit_amount=amount,
                    credit_amount=0,
                )
            )
            world.db.add(
                Posting(
                    transaction_id=txid,
                    account_id=accounts[posting["source"]].id,
                    debit_amount=0,
                    credit_amount=amount,
                )
            )
    await world.db.commit()
    return world


async def test_verify_against_postgres_empty_when_matching(monkeypatch) -> None:
    world = await _verify_world(monkeypatch)
    try:
        pl = await generate_pl(world.db, "main", world.period_start, world.period_end)
        assert await verify_against_postgres(world.db, pl, "pl") == []

        bs = await generate_bs(world.db, "main", as_at=world.period_end)
        assert await verify_against_postgres(world.db, bs, "bs") == []

        tb = await generate_tb(world.db, "main", as_at=world.period_end)
        assert await verify_against_postgres(world.db, tb, "tb") == []
    finally:
        await world.close()


async def test_verify_against_postgres_detects_drift(monkeypatch) -> None:
    world = await _verify_world(monkeypatch)
    try:
        # Sabotage the sale mirror: £1,000.00 -> £1,001.00.
        world.fake.transactions[0]["postings"][0]["amount"] = "1001.00"

        pl = await generate_pl(world.db, "main", world.period_start, world.period_end)
        diffs = await verify_against_postgres(world.db, pl, "pl")
        assert diffs
        lines = {d["line"]: d for d in diffs}
        assert lines["revenue"]["engine"] == 100100
        assert lines["revenue"]["postgres"] == 100000
        assert lines["net_profit"]["delta"] == 100
    finally:
        await world.close()


async def test_verify_cash_flow_funds_have_no_postgres_equivalent(monkeypatch) -> None:
    world = await _verify_world(monkeypatch)
    try:
        cf = await generate_cash_flow(
            world.db, "main", world.period_start, world.period_end
        )
        assert await verify_against_postgres(world.db, cf, "cash_flow") == []
        funds = await generate_funds(
            world.db, "main", world.period_start, world.period_end
        )
        assert await verify_against_postgres(world.db, funds, "funds") == []
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Static binding — engine tables must match the F8 SKILL.md Construction
# rules (the catalog stays the spec).
# ---------------------------------------------------------------------------

SECTION_RE = re.compile(
    r"^## Construction rules\s*$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL
)
CODE_RE = re.compile(r"`(\d{4})`")
RANGE_RE = re.compile(r"`(\d{4})`\s*[–—-]\s*`(\d{4})`")
CLASS_CELL_RE = re.compile(r"`([A-Z][A-Za-z]+)\s+\(([A-Za-z]+)\)`")

REPORT_IDS = (
    "profit-and-loss",
    "balance-sheet",
    "trial-balance",
    "cash-flow-statement",
    "funds-statement",
)


def _construction_text(report_id: str) -> str:
    text = (REPORTS_DIR / report_id / "SKILL.md").read_text(encoding="utf-8")
    match = SECTION_RE.search(text)
    assert match is not None, f"{report_id}: missing Construction rules section"
    return match.group(1)


def _template_codes() -> set[str]:
    codes: set[str] = set()
    for path in COA_DIR.glob("*.json"):
        for account in json.loads(path.read_text(encoding="utf-8")):
            codes.add(str(account["code"]))
    return codes


def _parsed_codes(report_id: str) -> set[str]:
    text = _construction_text(report_id)
    codes: set[str] = set()
    template_codes = _template_codes()
    # Ranges like `1300`–`1350` expand to the COA template's codes within
    # the range (the templates use the intervals-of-10 convention).
    for match in RANGE_RE.finditer(text):
        start, end = int(match.group(1)), int(match.group(2))
        expansion = {c for c in template_codes if start <= int(c) <= end}
        codes.update(expansion or {str(start), str(end)})
    codes.update(CODE_RE.findall(text))
    return codes


def _parsed_classes(report_id: str) -> set[str]:
    text = _construction_text(report_id)
    return {f"{m.group(1)} ({m.group(2)})" for m in CLASS_CELL_RE.finditer(text)}


def _engine_codes(report_id: str) -> set[str]:
    return {
        code
        for group in LINE_ITEM_CODES[report_id].values()
        for code in group
    }


def test_static_line_item_code_tables_keyed_by_skill_id() -> None:
    assert set(LINE_ITEM_CODES) == set(REPORT_IDS)
    for report_id in REPORT_IDS:
        assert isinstance(LINE_ITEM_CODES[report_id], dict)


def test_static_binding_line_item_codes_match_construction_rules() -> None:
    # Codes the SKILL mentions in identity/verification prose but which are
    # not line items themselves.
    context_codes = {
        "profit-and-loss": {"3020", "3030"},
        "cash-flow-statement": {"3020"},
    }
    # Codes the engine must additionally cover so the identities hold for
    # any client ledger (F8 lists the common cases only).
    allowed_extra = {
        "cash-flow-statement": {"1120", "1130", "1200", "1210", "2110"},
        "funds-statement": {"2110", "2200", "2230"},
    }
    for report_id in (
        "profit-and-loss",
        "balance-sheet",
        "cash-flow-statement",
        "funds-statement",
    ):
        engine = _engine_codes(report_id)
        parsed = _parsed_codes(report_id)
        ctx = context_codes.get(report_id, set())
        extra = allowed_extra.get(report_id, set())
        uncovered = (parsed - ctx) - engine
        assert not uncovered, (
            f"{report_id}: SKILL.md Construction rule codes not covered by "
            f"the engine: {uncovered}"
        )
        only_engine = engine - parsed
        assert only_engine <= extra, (
            f"{report_id}: unexpected engine-only codes {only_engine} "
            f"(allowed extras: {extra})"
        )


def test_static_binding_classes_match_construction_rules() -> None:
    for report_id in ("profit-and-loss", "balance-sheet", "trial-balance"):
        engine = {
            cls
            for group in LINE_ITEM_CLASSES[report_id].values()
            for cls in group
        }
        parsed = _parsed_classes(report_id)
        assert parsed == engine, (
            f"{report_id}: engine classes {engine} must match the SKILL.md "
            f"Construction rules classes {parsed}"
        )


# ---------------------------------------------------------------------------
# Static binding at GROUP level — each Construction-rules bullet that
# enumerates codes per line item must equal (or be a documented superset
# of) the engine's per-group table. Moving a code between groups — the
# 6310 overheads -> direct_costs mutation — fails this test.
# ---------------------------------------------------------------------------

# report -> group -> tuple of (anchor, keep, slice_end, take_before)
# specs. For every bullet segment containing ``anchor``, the window after
# (or, when ``take_before``, before) the anchor — truncated at
# ``slice_end`` — is scanned for 4-digit codes; ``keep`` restricts the
# codes kept from that window.
GROUP_BINDINGS = {
    "profit-and-loss": {
        "revenue": (("Revenue —", None, None, False),),
        "direct_costs": (("Direct costs —", None, None, False),),
        "overheads": (("Overheads —", None, None, False),),
        "staff_costs": (("Staff costs —", None, None, False),),
        "depreciation": (("Depreciation —", None, None, False),),
        "finance_costs": (("Finance costs —", None, None, False),),
        "corporation_tax": (("Corporation tax —", None, None, False),),
    },
    "balance-sheet": {
        "bank": (("`Asset (Bank)`: ", None, None, False),),
        "current_assets": (("`Asset (CurrentAsset)`: ", None, None, False),),
        "fixed_assets": (("`Asset (FixedAsset)` at cost: ", None, None, False),),
        "accumulated_depreciation": (("Contra-asset: ", None, None, False),),
        "current_liabilities": (
            ("`Liability (CurrentLiability)`: ", None, None, False),
        ),
        "vat": (("VAT net: ", None, None, False),),
        "long_term_liabilities": (
            ("`Liability (LongTermLiability)`: ", None, None, False),
        ),
        "equity": (
            ("`Equity (Equity)`: ", None, None, False),
            ("must equal cumulative profit", None, None, True),
        ),
        "contra_equity": (
            ("is contra-equity", frozenset({"3030"}), None, True),
        ),
    },
    "cash-flow-statement": {
        "depreciation_addback": (("Add back non-cash:", None, None, False),),
        "working_capital_assets": (
            ("Δ`1100`", None, None, False),
            ("Δ`1110`", None, None, False),
        ),
        "working_capital_liabilities": (
            ("Δ`2000`", None, None, False),
            ("Δ`2010`", None, None, False),
            ("Δ`2020`", None, None, False),
            ("Δ`2040`", None, None, False),
            ("Δ`2030`", None, None, False),
        ),
        "vat": (("VAT (`2210`", None, None, False),),
        "fixed_asset_purchases": (("4. Investing:", None, None, False),),
        "borrowings": (("5. Financing:", frozenset({"2100"}), None, False),),
        "capital_introduced": (("5. Financing:", frozenset({"3000"}), None, False),),
        "dividends_drawings": (
            ("5. Financing:", frozenset({"3010", "3030"}), None, False),
        ),
        "bank": (("6. Reconciliation:", None, None, False),),
    },
    "funds-statement": {
        "depreciation": (("`6500` Depreciation", None, None, False),),
        "borrowings": (("long-term borrowings:", None, None, False),),
        "capital_introduced": (("capital introduced:", None, None, False),),
        "fixed_asset_purchases": (("fixed asset purchases:", None, None, False),),
        "loan_repayments": (("loan repayments:", None, None, False),),
        "dividends_drawings": (("drawings / dividends:", None, None, False),),
        "working_capital_assets": (
            ("current assets are ", None, " and current liabilities are", False),
        ),
        "working_capital_liabilities": (
            ("current liabilities are ", None, None, False),
        ),
    },
}

# Codes that appear in a group's bullet as cross-references (e.g. the 3020
# equity leg of the tax provision) rather than line items of that group.
GROUP_CONTEXT = {
    "profit-and-loss": {"corporation_tax": {"3020"}},
    "cash-flow-statement": {"working_capital_liabilities": {"3020"}},
    "balance-sheet": {"vat": {"1130"}},
}

# Engine-only codes per group that the SKILL bullet does not enumerate but
# the engine must cover so the identities hold for any client ledger.
GROUP_ALLOWED_EXTRA = {
    "cash-flow-statement": {"borrowings": {"2110"}},
    "funds-statement": {
        "borrowings": {"2110"},
        "loan_repayments": {"2110"},
        "working_capital_liabilities": {"2200", "2230"},
    },
}


def _bullet_segments(text: str) -> list[str]:
    """Split Construction-rules text into bullet segments; wrapped
    continuation lines are joined onto their bullet."""
    segments: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if re.match(r"^\s*-\s", line):
            if current:
                segments.append(" ".join(current))
            current = [line.strip()]
        elif line.strip():
            if current:
                current.append(line.strip())
        elif current:
            segments.append(" ".join(current))
            current = []
    if current:
        segments.append(" ".join(current))
    return segments


def _codes_in_window(window: str) -> set[str]:
    codes = set(CODE_RE.findall(window))
    template_codes = _template_codes()
    for match in RANGE_RE.finditer(window):
        start, end = int(match.group(1)), int(match.group(2))
        expansion = {c for c in template_codes if start <= int(c) <= end}
        codes.update(expansion or {str(start), str(end)})
    return codes


def _parsed_group_codes(report_id: str, group: str) -> set[str]:
    text = _construction_text(report_id)
    segments = _bullet_segments(text)
    parsed: set[str] = set()
    for anchor, keep, slice_end, take_before in GROUP_BINDINGS[report_id][group]:
        for segment in segments:
            idx = segment.find(anchor)
            if idx < 0:
                continue
            if take_before:
                window = segment[:idx]
            else:
                # Scan from the anchor start so codes embedded in the
                # anchor itself (e.g. Δ`1100`) are captured.
                window = segment[idx:]
                if slice_end is not None:
                    end_idx = window.find(slice_end)
                    if end_idx >= 0:
                        window = window[:end_idx]
            codes = _codes_in_window(window)
            if keep is not None:
                codes = {c for c in codes if c in keep}
            parsed |= codes
    return parsed - GROUP_CONTEXT.get(report_id, {}).get(group, set())


def test_static_binding_line_item_groups_match_construction_rules() -> None:
    """Bind at GROUP level: the engine's per-group code table must equal —
    or be a documented superset of — the codes its SKILL.md Construction
    bullet enumerates. Moving a code between groups (6310 overheads ->
    direct_costs) breaks this even though the per-report union is intact."""
    for report_id, groups in GROUP_BINDINGS.items():
        engine = LINE_ITEM_CODES[report_id]
        for group in groups:
            assert group in engine, f"{report_id}: engine has no {group!r} group"
            parsed = _parsed_group_codes(report_id, group)
            engine_codes = set(engine[group])
            missing = parsed - engine_codes
            assert not missing, (
                f"{report_id}/{group}: SKILL.md codes missing from the engine "
                f"group: {sorted(missing)}"
            )
            extra = engine_codes - parsed
            allowed = GROUP_ALLOWED_EXTRA.get(report_id, {}).get(group, set())
            assert extra <= allowed, (
                f"{report_id}/{group}: undocumented engine-only codes "
                f"{sorted(extra)} (documented extras: {sorted(allowed)})"
            )


# ---------------------------------------------------------------------------
# verify_against_postgres — entity scope pass-through (Contract F20)
# ---------------------------------------------------------------------------


class _ScopeProbe:
    """Stub ReportService output — subtotals/profits as plain ints."""

    def __init__(self, **values) -> None:
        self._values = values

    def __getattr__(self, name):
        if name in self._values:
            return self._values[name]
        raise AttributeError(name)


async def test_verify_against_postgres_passes_entity_scope_to_postgres_engine(
    monkeypatch,
) -> None:
    """Every cross-check call forwards the resolved entity_id to the
    Postgres ReportService (and stamps the ReportRunRequest) — the two
    engines read the SAME entity's rows."""
    from unittest.mock import AsyncMock, patch

    entity_id = uuid.uuid4()
    db = AsyncMock()

    class _Subtotal(_ScopeProbe):
        subtotal = 0

    pg_pl = _ScopeProbe(
        revenue=_Subtotal(),
        direct_costs=_Subtotal(),
        expenses=_Subtotal(),
        net_profit=0,
    )
    pg_bs = _ScopeProbe(
        current_assets=_Subtotal(),
        fixed_assets=_Subtotal(),
        current_liabilities=_Subtotal(),
        long_term_liabilities=_Subtotal(),
        equity=_Subtotal(),
        total_assets=0,
        total_liabilities=0,
    )
    pg_tb = _ScopeProbe(accounts=[])

    pl = {
        "report": "profit_and_loss",
        "period": {"start": date(2026, 1, 1), "end": date(2026, 12, 31)},
        "totals": {"revenue": 0, "direct_costs": 0, "expenses": 0},
        "profit": 0,
    }
    bs = {
        "report": "balance_sheet",
        "as_at": date(2026, 12, 31),
        "sections": {
            "bank": [],
            "current_assets": [],
            "fixed_assets": [],
            "accumulated_depreciation": [],
            "current_liabilities": [],
            "long_term_liabilities": [],
            "equity": [],
        },
        "totals": {"assets": 0, "liabilities": 0},
    }
    tb = {
        "report": "trial_balance",
        "as_at": date(2026, 12, 31),
        "accounts": [],
    }

    with (
        patch(
            "src.services.report_service.ReportService.run_pl",
            new_callable=AsyncMock,
            return_value=pg_pl,
        ) as run_pl,
        patch(
            "src.services.report_service.ReportService.run_bs",
            new_callable=AsyncMock,
            return_value=pg_bs,
        ) as run_bs,
        patch(
            "src.services.report_service.ReportService.run_tb",
            new_callable=AsyncMock,
            return_value=pg_tb,
        ) as run_tb,
    ):
        assert await verify_against_postgres(db, pl, "pl", entity_id=entity_id) == []
        assert await verify_against_postgres(db, bs, "bs", entity_id=entity_id) == []
        assert await verify_against_postgres(db, tb, "tb", entity_id=entity_id) == []

    run_pl.assert_awaited_once()
    assert run_pl.await_args.kwargs["entity_id"] == entity_id
    assert run_pl.await_args.args[1].entity_id == entity_id
    run_bs.assert_awaited_once()
    assert run_bs.await_args.kwargs["entity_id"] == entity_id
    run_tb.assert_awaited_once()
    assert run_tb.await_args.kwargs["entity_id"] == entity_id


async def test_verify_against_postgres_null_scope_keeps_legacy_engine(monkeypatch) -> None:
    """entity_id=None keeps the legacy global cross-check — the Postgres
    engine is called WITHOUT an entity scope."""
    from unittest.mock import AsyncMock, patch

    db = AsyncMock()

    class _Subtotal(_ScopeProbe):
        subtotal = 0

    pg_tb = _ScopeProbe(accounts=[])
    tb = {
        "report": "trial_balance",
        "as_at": date(2026, 12, 31),
        "accounts": [],
    }

    with patch(
        "src.services.report_service.ReportService.run_tb",
        new_callable=AsyncMock,
        return_value=pg_tb,
    ) as run_tb:
        assert await verify_against_postgres(db, tb, "tb") == []

    run_tb.assert_awaited_once()
    assert run_tb.await_args.kwargs["entity_id"] is None
    assert run_tb.await_args.args[1].entity_id is None


async def test_verify_bs_retained_earnings_brought_forward_reconciliation(
    monkeypatch,
) -> None:
    """Contract F41: on the live regression fixture the balance-sheet
    cross-check returns [] — the Postgres ``run_bs`` gains the flow-derived
    retained-earnings line, so engine equity (accounts + retained) matches
    ``pg.equity.subtotal`` (875,000p) exactly."""
    entries = [
        ("capital", "posted", "2025-06-01T09:00:00+00:00", [
            {"source": "3000", "destination": "1000", "amount": "10000.00", "asset": GBP},
        ], {}),
        ("wages_prior", "posted", "2025-08-31T09:00:00+00:00", [
            {"source": "1000", "destination": "6600", "amount": "912.50", "asset": GBP},
            {"source": "2030", "destination": "6600", "amount": "337.50", "asset": GBP},
        ], {}),
    ]
    balances = {
        "1000": "9087.50",
        "2030": "-337.50",
        "3000": "-10000.00",
        "6600": "1250.00",
    }
    world = await make_world(monkeypatch, entries=entries, balances=balances)
    try:
        now = datetime.now(UTC)
        entity = Entity(
            id=uuid.uuid4(),
            name="Test Holdings Ltd",
            legal_type="limited_company",
            framework="uk-gaap",
            fiscal_year_start="04-06",
            vat_registered=False,
            currency="GBP",
            ledger_name="entity-test-holdings",
            setup_state="complete",
            created_by=uuid.uuid4(),
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        world.db.add(entity)
        result = await world.db.execute(select(Account))
        accounts = {a.code: a for a in result.scalars().all()}
        effective_dates = {
            "capital": date(2025, 6, 1),
            "wages_prior": date(2025, 8, 31),
        }
        postings_by_key = {key: postings for key, _, _, postings, _ in entries}
        # Scope the rows to the entity and stamp the real effective dates
        # via Core UPDATE (never an ORM load — loading Transaction here
        # would eagerly fetch its empty ``postings`` collection into the
        # identity map and starve ``ReportService``'s later selectinload).
        for key in ("capital", "wages_prior"):
            await world.db.execute(
                update(Transaction)
                .where(Transaction.id == world.ids[key])
                .values(
                    entity_id=entity.id,
                    effective_date=effective_dates[key],
                )
            )
        for key, _, _, postings, _ in entries:
            txid = world.ids[key]
            for posting in postings:
                amount = int(Decimal(posting["amount"]) * 100)
                world.db.add(Posting(
                    transaction_id=txid,
                    account_id=accounts[posting["destination"]].id,
                    debit_amount=amount,
                    credit_amount=0,
                ))
                world.db.add(Posting(
                    transaction_id=txid,
                    account_id=accounts[posting["source"]].id,
                    debit_amount=0,
                    credit_amount=amount,
                ))
        await world.db.commit()

        report = await generate_bs(
            world.db,
            "main",
            as_at=date(2026, 10, 11),
            period_start=date(2026, 4, 6),
        )
        assert report["identity_ok"] is True
        assert _retained_line(report)["amount"] == -125000
        assert await verify_against_postgres(
            world.db, report, "bs", entity_id=entity.id
        ) == []
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Contract F37 — ledger-derived AR/AP aging
# ---------------------------------------------------------------------------

# (key, status, effective_date, postings [(code, debit_pence, credit_pence)])
AGING_INVOICES = [
    ("invoice-1", "posted", date(2026, 1, 10), [("1100", 120000, 0), ("4000", 0, 120000)]),
    ("invoice-2", "posted", date(2026, 2, 10), [("1100", 80000, 0), ("4000", 0, 80000)]),
    ("receipt-1", "posted", date(2026, 3, 1), [("1000", 100000, 0), ("1100", 0, 100000)]),
]
AGING_BALANCES = {
    "1100": 100000,
    "1000": -75000,
    "4000": -200000,
}


async def _aging_world(
    monkeypatch,
    entries,
    balances,
    *,
    entity_id=None,
):
    """Aging world: real Postgres Transactions/Postings + scripted balances.

    ``balances`` is ``code -> pence``; it is served as the exact
    major-unit decimal string Formance returns.  The aging engine reads
    ONLY Postgres transactions and the Formance balance read, so the fake
    exposes ``get_balances`` (all other reads would be a bug — the fake
    has no ``list_transactions``).
    """
    rows = [
        ("1000", "Bank Current Account", "Asset", "Bank"),
        ("1100", "Trade Debtors", "Asset", "CurrentAsset"),
        ("2000", "Trade Creditors", "Liability", "CurrentLiability"),
        ("4000", "Sales - Standard Rated", "Revenue", "Revenue"),
        ("5000", "Cost of Sales", "Expense", "DirectCost"),
    ]
    engine, db = await _make_db(rows)
    result = await db.execute(select(Account))
    accounts = {a.code: a for a in result.scalars().all()}
    if entity_id is not None:
        for account in accounts.values():
            account.entity_id = entity_id

    fake = ScriptedFormance(
        balances={code: str(Decimal(pence).scaleb(-2)) for code, pence in balances.items()}
    )
    now = datetime.now(UTC)
    ids: dict[str, uuid.UUID] = {}
    for i, (key, status, day, legs) in enumerate(entries, start=1):
        txid = uuid.uuid4()
        ids[key] = txid
        db.add(
            Transaction(
                id=txid,
                reference=f"JE-2026-{i:04d}",
                description=key,
                entity_id=entity_id,
                currency="GBP",
                status=status,
                effective_date=day,
                total_amount=0,
                created_at=now,
                updated_at=now,
            )
        )
        for code, debit, credit in legs:
            db.add(
                Posting(
                    transaction_id=txid,
                    account_id=accounts[code].id,
                    debit_amount=debit,
                    credit_amount=credit,
                )
            )
    await db.commit()
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)
    return db, engine, ids


def test_aging_generators_exported() -> None:
    assert "generate_ar_aging" in fr.__all__
    assert "generate_ap_aging" in fr.__all__


async def test_ar_aging_fifo_partial_allocations_exact_pence(monkeypatch) -> None:
    db, engine, _ = await _aging_world(monkeypatch, AGING_INVOICES, AGING_BALANCES)
    try:
        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert report["report"] == "aged_receivables"
    assert report["as_at"] == date(2026, 3, 31)
    assert report["reconciled"] is True
    assert report["total_outstanding_pence"] == 100000
    assert report["ledger_balance"] == {
        "code": "1100",
        "name": "Trade Debtors",
        "balance_pence": 100000,
    }
    assert [(i["ref"], i["original_pence"], i["paid_pence"], i["outstanding_pence"])
            for i in report["items"]] == [
        ("JE-2026-0001", 120000, 100000, 20000),
        ("JE-2026-0002", 80000, 0, 80000),
    ]
    assert report["items"][0]["days_overdue"] == (date(2026, 3, 31) - date(2026, 1, 10)).days
    assert report["items"][1]["days_overdue"] == (date(2026, 3, 31) - date(2026, 2, 10)).days
    assert report["buckets"] == [
        {"bucket": "0-30", "count": 0, "total_pence": 0},
        {"bucket": "31-60", "count": 1, "total_pence": 80000},
        {"bucket": "61-90", "count": 1, "total_pence": 20000},
        {"bucket": "90+", "count": 0, "total_pence": 0},
    ]
    assert "1100" in report["note"] and "ledger" in report["note"].lower()


async def test_aging_items_carry_contact_name(monkeypatch) -> None:
    """Contract F42: every aging item names the counterparty (or None).

    The contact is joined from the item transaction's ``contact_id``;
    unstamped and dangling links degrade to None instead of failing.
    """
    db, engine, ids = await _aging_world(monkeypatch, AGING_INVOICES, AGING_BALANCES)
    try:
        zephyr = Contact(id=uuid.uuid4(), type="customer", name="Zephyr Ltd")
        db.add(zephyr)
        await db.execute(
            text("UPDATE transactions SET contact_id = :cid WHERE id = :tid"),
            {"cid": zephyr.id.hex, "tid": ids["invoice-1"].hex},
        )
        await db.execute(
            text("UPDATE transactions SET contact_id = :cid WHERE id = :tid"),
            {"cid": uuid.uuid4().hex, "tid": ids["invoice-2"].hex},
        )
        await db.commit()

        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert [(i["ref"], i["contact_name"]) for i in report["items"]] == [
        ("JE-2026-0001", "Zephyr Ltd"),
        ("JE-2026-0002", None),
    ]
    assert all("contact_name" in item for item in report["items"])


async def test_ap_aging_items_carry_contact_name(monkeypatch) -> None:
    """Contract F42: the AP mirror carries the supplier name per item."""
    entries = [
        ("bill-1", "posted", date(2026, 1, 20), [("5000", 60000, 0), ("2000", 0, 60000)]),
    ]
    db, engine, ids = await _aging_world(
        monkeypatch, entries, {"2000": -60000, "5000": 60000}
    )
    try:
        jost = Contact(id=uuid.uuid4(), type="supplier", name="Jost Supplies")
        db.add(jost)
        await db.execute(
            text("UPDATE transactions SET contact_id = :cid WHERE id = :tid"),
            {"cid": jost.id.hex, "tid": ids["bill-1"].hex},
        )
        await db.commit()

        report = await generate_ap_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert [i["contact_name"] for i in report["items"]] == ["Jost Supplies"]


async def test_ar_aging_penny_exact_fifo_partial(monkeypatch) -> None:
    """Odd-penny invoices/receipts allocate exactly — no float drift."""
    entries = [
        ("invoice-1", "posted", date(2026, 1, 5), [("1100", 100001, 0), ("4000", 0, 100001)]),
        ("invoice-2", "posted", date(2026, 2, 5), [("1100", 60000, 0), ("4000", 0, 60000)]),
        ("receipt-1", "posted", date(2026, 3, 5), [("1000", 50001, 0), ("1100", 0, 50001)]),
    ]
    balances = {"1100": 110000, "1000": -50001, "4000": -160001}
    db, engine, _ = await _aging_world(monkeypatch, entries, balances)
    try:
        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert [(i["paid_pence"], i["outstanding_pence"]) for i in report["items"]] == [
        (50001, 50000),
        (0, 60000),
    ]
    assert report["total_outstanding_pence"] == 110000


async def test_ar_aging_buckets_span_0_30_to_90plus(monkeypatch) -> None:
    as_at = date(2026, 6, 30)
    entries = [
        ("inv-10d", "posted", date(2026, 6, 20), [("1100", 100000, 0), ("4000", 0, 100000)]),
        ("inv-45d", "posted", date(2026, 5, 16), [("1100", 200000, 0), ("4000", 0, 200000)]),
        ("inv-75d", "posted", date(2026, 4, 16), [("1100", 300000, 0), ("4000", 0, 300000)]),
        ("inv-120d", "posted", date(2026, 3, 2), [("1100", 400000, 0), ("4000", 0, 400000)]),
    ]
    balances = {"1100": 1000000, "4000": -1000000}
    db, engine, _ = await _aging_world(monkeypatch, entries, balances)
    try:
        report = await generate_ar_aging(db, "main", as_at=as_at)
    finally:
        await db.close()
        await engine.dispose()

    assert [i["days_overdue"] for i in report["items"]] == [120, 75, 45, 10]
    assert report["buckets"] == [
        {"bucket": "0-30", "count": 1, "total_pence": 100000},
        {"bucket": "31-60", "count": 1, "total_pence": 200000},
        {"bucket": "61-90", "count": 1, "total_pence": 300000},
        {"bucket": "90+", "count": 1, "total_pence": 400000},
    ]
    assert report["total_outstanding_pence"] == 1000000


async def test_ar_aging_fully_paid_item_kept_with_zero_outstanding(monkeypatch) -> None:
    entries = [
        ("invoice", "posted", date(2026, 1, 10), [("1100", 120000, 0), ("4000", 0, 120000)]),
        ("receipt", "posted", date(2026, 2, 10), [("1000", 120000, 0), ("1100", 0, 120000)]),
    ]
    balances = {"1100": 0, "1000": -120000, "4000": -120000}
    db, engine, _ = await _aging_world(monkeypatch, entries, balances)
    try:
        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert len(report["items"]) == 1
    item = report["items"][0]
    assert (item["original_pence"], item["paid_pence"], item["outstanding_pence"]) == (
        120000,
        120000,
        0,
    )
    assert report["total_outstanding_pence"] == 0
    assert all(bucket["count"] == 0 for bucket in report["buckets"])
    assert report["reconciled"] is True


async def test_ar_aging_reversal_cancels_the_item(monkeypatch) -> None:
    """A reversed invoice (original 'reversed' + posted reversal) nets out."""
    entries = [
        ("invoice", "reversed", date(2026, 1, 10), [("1100", 120000, 0), ("4000", 0, 120000)]),
        ("reversal", "posted", date(2026, 2, 10), [("1100", 0, 120000), ("4000", 120000, 0)]),
    ]
    balances = {"1100": 0, "4000": 0}
    db, engine, _ = await _aging_world(monkeypatch, entries, balances)
    try:
        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert report["items"][0]["outstanding_pence"] == 0
    assert report["total_outstanding_pence"] == 0


async def test_ar_aging_ignores_draft_transactions(monkeypatch) -> None:
    entries = AGING_INVOICES + [
        ("draft-invoice", "draft", date(2026, 2, 20), [("1100", 55555, 0), ("4000", 0, 55555)]),
    ]
    db, engine, _ = await _aging_world(monkeypatch, entries, AGING_BALANCES)
    try:
        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert [i["ref"] for i in report["items"]] == ["JE-2026-0001", "JE-2026-0002"]
    assert report["total_outstanding_pence"] == 100000


async def test_ar_aging_entity_scope_filters_transactions(monkeypatch) -> None:
    entity = uuid.uuid4()
    entries = [
        ("mine", "posted", date(2026, 1, 10), [("1100", 100000, 0), ("4000", 0, 100000)]),
        ("theirs", "posted", date(2026, 1, 11), [("1100", 90000, 0), ("4000", 0, 90000)]),
    ]
    db, engine, _ = await _aging_world(
        monkeypatch, entries, {"1100": 100000, "4000": -100000}, entity_id=entity
    )
    try:
        # Transactions not stamped with the entity are outside its scope.
        await db.execute(
            text("UPDATE transactions SET entity_id = NULL WHERE reference = 'JE-2026-0002'")
        )
        await db.commit()
        report = await generate_ar_aging(db, "main", as_at=date(2026, 3, 31), entity_id=entity)
    finally:
        await db.close()
        await engine.dispose()

    assert [i["ref"] for i in report["items"]] == ["JE-2026-0001"]
    assert report["total_outstanding_pence"] == 100000
    assert report["reconciled"] is True


async def test_ap_aging_mirror(monkeypatch) -> None:
    entries = [
        ("supplier-invoice", "posted", date(2026, 2, 1), [("5000", 108000, 0), ("2000", 0, 108000)]),
        ("supplier-payment", "posted", date(2026, 3, 1), [("2000", 40000, 0), ("1000", 0, 40000)]),
    ]
    balances = {"2000": -68000, "5000": 108000, "1000": -40000}
    db, engine, _ = await _aging_world(monkeypatch, entries, balances)
    try:
        report = await generate_ap_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert report["report"] == "aged_payables"
    assert report["reconciled"] is True
    assert report["total_outstanding_pence"] == 68000
    assert report["ledger_balance"] == {
        "code": "2000",
        "name": "Trade Creditors",
        "balance_pence": -68000,
    }
    item = report["items"][0]
    assert (item["ref"], item["date"], item["original_pence"], item["paid_pence"],
            item["outstanding_pence"]) == (
        "JE-2026-0001",
        date(2026, 2, 1),
        108000,
        40000,
        68000,
    )
    assert report["buckets"][1] == {"bucket": "31-60", "count": 1, "total_pence": 68000}


async def test_aging_tb_equality_sabotage_raises(monkeypatch) -> None:
    """If the FIFO total does not equal the absolute TB balance, the engine
    raises instead of returning a quietly wrong aging."""
    balances = dict(AGING_BALANCES)
    balances["1100"] = 100100  # one penny of drift
    db, engine, _ = await _aging_world(monkeypatch, AGING_INVOICES, balances)
    try:
        with pytest.raises(ReportEngineError) as excinfo:
            await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    message = str(excinfo.value)
    assert "does not reconcile to the trial balance" in message
    assert "100000" in message and "100100" in message


async def test_aging_sign_mismatch_raises(monkeypatch) -> None:
    """A credit balance on the receivables account (overpayment/credit
    note) is NOT an aged-receivable report — the sign guard raises
    instead of abs() papering over the mismatch (verifier fix-list)."""
    balances = dict(AGING_BALANCES)
    balances["1100"] = -100000  # flipped: net credit
    db, engine, _ = await _aging_world(monkeypatch, AGING_INVOICES, balances)
    try:
        with pytest.raises(ReportEngineError) as excinfo:
            await generate_ar_aging(db, "main", as_at=date(2026, 3, 31))
    finally:
        await db.close()
        await engine.dispose()

    assert "sign mismatch" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Finding 25 — as_at must be a HISTORICAL snapshot, not today's balances
# ---------------------------------------------------------------------------

# Current balances as Formance returns them: capital £100.00 (Jan) plus a
# £50.00 sale (Jun). A 31-Mar report must show only the capital.
AS_AT_BALANCES = {
    "1000": "100.00",
    "1100": "50.00",
    "3000": "-100.00",
    "4000": "-50.00",
}
AS_AT_ENTRIES = [
    ("capital", "posted", "2026-01-05T09:00:00+00:00", [
        {"source": "3000", "destination": "1000", "amount": "100.00", "asset": GBP},
    ], {}),
    ("sale", "posted", "2026-06-01T09:00:00+00:00", [
        {"source": "4000", "destination": "1100", "amount": "50.00", "asset": GBP},
    ], {}),
]


async def _as_at_world(monkeypatch, entries=None, balances=None) -> World:
    return await make_world(
        monkeypatch,
        entries=AS_AT_ENTRIES if entries is None else entries,
        balances=AS_AT_BALANCES if balances is None else balances,
    )


async def test_bs_as_at_is_a_historical_snapshot(monkeypatch) -> None:
    """A past-dated BS reflects the ledger BEFORE the later postings.

    Regression for Finding 25: the balance side used to read current
    balances, so 31-Mar showed the June sale under a March label.
    """
    world = await _as_at_world(monkeypatch)
    try:
        early = await generate_bs(world.db, "main", as_at=date(2026, 3, 31))
        assert early["identity_ok"] is True
        assert early["totals"]["assets"] == 10000
        assert early["totals"]["liabilities_and_equity"] == 10000
        current_assets = {
            line["code"]: line["amount"]
            for line in early["sections"]["current_assets"]
        }
        assert current_assets["1100"] == 0  # the June sale is not in March
        profit_line = {
            line["code"]: line["amount"] for line in early["sections"]["equity"]
        }
        assert profit_line["profit_for_period"] == 0

        late = await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
        assert late["totals"]["assets"] == 15000
        assert late["totals"]["liabilities_and_equity"] == 15000
        late_assets = {
            line["code"]: line["amount"] for line in late["sections"]["current_assets"]
        }
        assert late_assets["1100"] == 5000
        late_profit = {
            line["code"]: line["amount"] for line in late["sections"]["equity"]
        }
        assert late_profit["profit_for_period"] == 5000
    finally:
        await world.close()


async def test_tb_as_at_is_a_historical_snapshot(monkeypatch) -> None:
    """TB honours as_at: the June sale is absent from the March trial balance."""
    world = await _as_at_world(monkeypatch)
    try:
        early = await generate_tb(world.db, "main", as_at=date(2026, 3, 31))
        balances = {row["code"]: row["balance"] for row in early["accounts"]}
        assert balances == {"1000": 10000, "1100": 0, "3000": -10000, "4000": 0}
        assert early["total_debits"] == early["total_credits"] == 10000

        late = await generate_tb(world.db, "main", as_at=date(2026, 12, 31))
        late_balances = {row["code"]: row["balance"] for row in late["accounts"]}
        assert late_balances == {
            "1000": 10000,
            "1100": 5000,
            "3000": -10000,
            "4000": -5000,
        }
        assert late["total_debits"] == late["total_credits"] == 15000
    finally:
        await world.close()


async def test_as_at_future_date_keeps_current_balances(monkeypatch) -> None:
    """A cutoff past the newest posting subtracts nothing — no clock involved.

    This is what keeps a default (today) report and a far-future report
    identical, and it holds whatever the wall clock says.
    """
    world = await _as_at_world(monkeypatch)
    try:
        far = await generate_bs(world.db, "main", as_at=date(2099, 12, 31))
        assert far["totals"]["assets"] == 15000
        assert far["totals"]["liabilities_and_equity"] == 15000
    finally:
        await world.close()


async def test_as_at_keeps_unparseable_timestamps_in_the_snapshot(monkeypatch) -> None:
    """A posting with no usable timestamp is never silently dropped.

    ``_period_flows`` treats a missing/unparseable timestamp as in-scope,
    and the as-at snapshot follows the same convention: such a posting
    cannot be proven to be after the cutoff, so it stays in the balance.
    """
    world = await _as_at_world(
        monkeypatch,
        entries=[("no_ts", "posted", None, [
            {"source": "3000", "destination": "1000", "amount": "100.00", "asset": GBP},
        ], {})],
        balances={"1000": "100.00", "3000": "-100.00"},
    )
    try:
        report = await generate_bs(world.db, "main", as_at=date(2026, 3, 31))
        assert report["totals"]["assets"] == 10000
        assert report["totals"]["equity"] == 10000
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Unlike assets are never netted: balances are read PER (code, asset)
# ---------------------------------------------------------------------------

# The refactor keeps the single-asset arithmetic IDENTICAL: the result is the
# same tolerant pence fold the engine always used. A code holding two assets
# has no single figure, so the engine refuses it by name instead of inventing
# a total (see Contract — parity and reports must not sum unlike assets).


async def test_ledger_balances_single_asset_is_byte_identical(monkeypatch) -> None:
    """Every existing book (one asset per code) reports exactly as before.

    Locks the refactor to a pure fold: ``_ledger_balances`` must equal
    ``dict(_parse_balances(raw))`` — the very expression the old
    implementation returned — for a single-asset ledger.
    """
    raw = {
        "data": [
            {"address": "1000", "balances": {GBP: "100.00"}},
            {"address": "3000", "balances": {GBP: "-100.00"}},
        ]
    }
    fake = ScriptedFormance(balances={"1000": "100.00", "3000": "-100.00"})
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)
    class_map = {"1000": "Asset (Bank)", "3000": "Equity (Equity)"}

    balances = await fr._ledger_balances("main", class_map)

    assert balances == {("1000", GBP): 10000, ("3000", GBP): -10000}
    # P12: the fold is still the byte-identical single-asset figure.
    assert fr.fold_single_asset(balances) == {"1000": 10000, "3000": -10000}
    assert fr.fold_single_asset(balances) == dict(_parse_balances(raw))


async def test_ledger_balances_as_at_single_asset_unchanged(monkeypatch) -> None:
    """The as-at adjustment keeps the old per-code pence values exactly."""
    fake = ScriptedFormance(
        transactions=[
            {
                "txid": 1,
                "timestamp": "2026-06-01T09:00:00+00:00",
                "postings": [
                    {
                        "source": "4000",
                        "destination": "1100",
                        "amount": "50.00",
                        "asset": GBP,
                    }
                ],
            }
        ],
        balances={
            "1000": "100.00",
            "1100": "50.00",
            "3000": "-100.00",
            "4000": "-50.00",
        },
    )
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)
    class_map = {
        "1000": "Asset (Bank)",
        "1100": "Asset (CurrentAsset)",
        "3000": "Equity (Equity)",
        "4000": "Revenue (Revenue)",
    }

    balances = await fr._ledger_balances(
        "main", class_map, as_at=date(2026, 3, 31)
    )

    # The June sale is subtracted from the March snapshot, per (code, asset)
    # pence — the fold is the same numbers generate_bs/generate_tb always
    # produced.
    assert balances == {
        ("1000", GBP): 10000,
        ("1100", GBP): 0,
        ("3000", GBP): -10000,
        ("4000", GBP): 0,
    }
    assert fr.fold_single_asset(balances) == {
        "1000": 10000,
        "1100": 0,
        "3000": -10000,
        "4000": 0,
    }


async def test_ledger_balances_keeps_a_code_holding_two_assets_apart(
    monkeypatch,
) -> None:
    """P12: GBP pence and USD cents stay separate; the fold refuses by name."""
    fake = ScriptedFormance(
        balances={"1000": {GBP: "100.00", "USD/2": "50.00"}}
    )
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)

    balances = await fr._ledger_balances("main", {"1000": "Asset (Bank)"})

    assert balances == {("1000", GBP): 10000, ("1000", "USD/2"): 5000}
    assert fr.fold_single_asset(balances, GBP) == {"1000": 10000}
    assert fr.fold_single_asset(balances, "USD/2") == {"1000": 5000}
    with pytest.raises(ReportEngineError) as excinfo:
        fr.fold_single_asset(balances)

    message = str(excinfo.value)
    assert "1000" in message
    assert GBP in message
    assert "USD/2" in message


async def test_ledger_balances_allows_two_assets_on_different_codes(
    monkeypatch,
) -> None:
    """A multi-asset ledger is fine while each CODE holds one asset."""
    fake = ScriptedFormance(
        balances={"1000": {GBP: "100.00"}, "1100": {"USD/2": "50.00"}}
    )
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)
    class_map = {"1000": "Asset (Bank)", "1100": "Asset (CurrentAsset)"}

    balances = await fr._ledger_balances("main", class_map)

    assert balances == {("1000", GBP): 10000, ("1100", "USD/2"): 5000}
    assert fr.fold_single_asset(balances) == {"1000": 10000, "1100": 5000}


def test_post_cutoff_flows_are_keyed_per_code_and_asset() -> None:
    """The as-at adjustment never folds a GBP flow with a USD flow."""
    cutoff = datetime(2026, 3, 31, 23, 59, 59, 999999, tzinfo=UTC)
    rows = [
        {
            "timestamp": "2026-06-01T09:00:00+00:00",
            "postings": [
                {
                    "source": "3000",
                    "destination": "1000",
                    "amount": "10.00",
                    "asset": GBP,
                }
            ],
        },
        {
            "timestamp": "2026-06-01T09:00:00+00:00",
            "postings": [
                {
                    "source": "3000",
                    "destination": "1100",
                    "amount": "5.00",
                    "asset": "USD/2",
                }
            ],
        },
    ]

    assert fr._post_cutoff_flows(rows, cutoff) == {
        ("3000", GBP): -1000,
        ("1000", GBP): 1000,
        ("3000", "USD/2"): -500,
        ("1100", "USD/2"): 500,
    }


async def test_ledger_balances_refuses_multi_asset_as_at_flows(
    monkeypatch,
) -> None:
    """A post-cutoff FLOW in two assets for one code is unexpressible too.

    The current balances here hold one asset per code; only the as-at
    adjustment carries GBP and USD for 1000.  The refusal must come from
    the flow, not the balance read.
    """
    fake = ScriptedFormance(
        transactions=[
            {
                "txid": 1,
                "timestamp": "2026-06-01T09:00:00+00:00",
                "postings": [
                    {
                        "source": "3000",
                        "destination": "1000",
                        "amount": "10.00",
                        "asset": GBP,
                    }
                ],
            },
            {
                "txid": 2,
                "timestamp": "2026-06-01T09:00:00+00:00",
                "postings": [
                    {
                        "source": "4000",
                        "destination": "1000",
                        "amount": "5.00",
                        "asset": "USD/2",
                    }
                ],
            },
        ],
        balances={
            "1000": {GBP: "100.00"},
            "3000": {GBP: "-100.00"},
            "4000": {"USD/2": "-500.00"},
        },
    )
    monkeypatch.setattr("src.services.formance_reports.formance_client", fake)
    class_map = {
        "1000": "Asset (Bank)",
        "3000": "Equity (Equity)",
        "4000": "Revenue (Revenue)",
    }

    balances = await fr._ledger_balances(
        "main", class_map, as_at=date(2026, 3, 31)
    )

    # P12: both assets survive the as-at adjustment, still kept apart.
    assert ("1000", GBP) in balances
    assert ("1000", "USD/2") in balances
    with pytest.raises(ReportEngineError) as excinfo:
        fr.fold_single_asset(balances)

    message = str(excinfo.value)
    assert "1000" in message
    assert GBP in message
    assert "USD/2" in message


async def test_period_flows_single_asset_values_unchanged() -> None:
    """The P&L flow fold is byte-identical for a single-asset book."""
    rows = [
        {
            "metadata": {"transaction_id": "t1"},
            "timestamp": "2026-06-01T09:00:00+00:00",
            "postings": [
                {
                    "source": "4000",
                    "destination": "1000",
                    "amount": "10.00",
                    "asset": GBP,
                }
            ],
        }
    ]

    debit, credit = await fr._period_flows(
        "main", {"t1"}, None, None, transactions=rows
    )

    assert debit == {"1000": 1000}
    assert credit == {"4000": 1000}


async def test_period_flows_refuses_a_code_with_flows_in_two_assets() -> None:
    """A P&L line cannot be pence plus cents: refuse, naming code + assets."""
    rows = [
        {
            "metadata": {"transaction_id": "t1"},
            "timestamp": "2026-06-01T09:00:00+00:00",
            "postings": [
                {
                    "source": "4000",
                    "destination": "1000",
                    "amount": "10.00",
                    "asset": GBP,
                },
                {
                    "source": "4000",
                    "destination": "1000",
                    "amount": "5.00",
                    "asset": "USD/2",
                },
            ],
        }
    ]

    with pytest.raises(ReportEngineError) as excinfo:
        await fr._period_flows("main", {"t1"}, None, None, transactions=rows)

    message = str(excinfo.value)
    assert "4000" in message
    assert "1000" in message
    assert GBP in message
    assert "USD/2" in message


async def test_ledger_balances_legacy_plain_amount_shape_unchanged(
    monkeypatch,
) -> None:
    """The older plain-amount balance payload still reads as pence.

    A plain amount has no asset key; it is the historical two-decimal mirror
    row, so it books to ``GBP/2`` and an as-at GBP flow adjusts it (rather
    than looking like a second asset and tripping the refusal).
    """

    class _LegacyFormance:
        async def get_balances(self, ledger, address=None):
            return {"data": {"1000": "1.00", "3000": "-1.00"}}

        async def list_transactions(self, ledger, page_size=None, after=None):
            return {
                "cursor": {"hasMore": False},
                "data": [
                    {
                        "txid": 1,
                        "timestamp": "2026-06-01T09:00:00+00:00",
                        "postings": [
                            {
                                "source": "3000",
                                "destination": "1000",
                                "amount": "0.50",
                            }
                        ],
                    }
                ],
            }

    monkeypatch.setattr(
        "src.services.formance_reports.formance_client", _LegacyFormance()
    )
    class_map = {"1000": "Asset (Bank)", "3000": "Equity (Equity)"}

    balances = await fr._ledger_balances("main", class_map)
    assert balances == {("1000", GBP): 100, ("3000", GBP): -100}
    assert fr.fold_single_asset(balances) == {"1000": 100, "3000": -100}
    as_at_balances = await fr._ledger_balances(
        "main", class_map, as_at=date(2026, 3, 31)
    )
    assert as_at_balances == {("1000", GBP): 50, ("3000", GBP): -50}



# ---------------------------------------------------------------------------
# P12 — per-asset report presentation
# ---------------------------------------------------------------------------

USD = "USD/2"

# Two assets held on DIFFERENT codes (bank 1000 in GBP, bank 1010 in USD) —
# the case that silently summed pence and cents before P12. The same revenue
# and VAT codes carry both assets, so a per-asset statement must separate
# them too.
MULTI_ASSET_ENTRIES = [
    (
        "gbp-sale",
        "posted",
        "2026-02-10T09:00:00+00:00",
        [
            {"source": "4000", "destination": "1000", "amount": "100.00", "asset": GBP},
            {"source": "2210", "destination": "1000", "amount": "20.00", "asset": GBP},
        ],
        {},
    ),
    (
        "usd-sale",
        "posted",
        "2026-02-11T09:00:00+00:00",
        [
            {"source": "4000", "destination": "1010", "amount": "50.00", "asset": USD},
            {"source": "2210", "destination": "1010", "amount": "10.00", "asset": USD},
        ],
        {},
    ),
]

MULTI_ASSET_BALANCES = {
    "1000": {GBP: "120.00"},
    "1010": {USD: "60.00"},
    "4000": {GBP: "-100.00", USD: "-50.00"},
    "2210": {GBP: "-20.00", USD: "-10.00"},
}


async def _multi_asset_world(monkeypatch):
    return await make_world(
        monkeypatch,
        entries=MULTI_ASSET_ENTRIES,
        balances=MULTI_ASSET_BALANCES,
    )


async def test_discover_assets_finds_assets_on_different_codes(
    monkeypatch,
) -> None:
    """P12: discovery sees both the balance and the flow asset sets."""
    world = await _multi_asset_world(monkeypatch)
    try:
        assert await fr.discover_assets(world.db, "main") == [GBP, USD]
        assert await fr.discover_assets(
            world.db,
            "main",
            period_start=world.period_start,
            period_end=world.period_end,
        ) == [GBP, USD]
    finally:
        await world.close()


async def test_balance_sheet_per_asset_never_sums_two_assets(
    monkeypatch,
) -> None:
    """The case that used to sum silently: GBP on 1000, USD on 1010."""
    world = await _multi_asset_world(monkeypatch)
    try:
        gbp = await generate_bs(
            world.db, "main", as_at=date(2026, 12, 31), asset=GBP
        )
        usd = await generate_bs(
            world.db, "main", as_at=date(2026, 12, 31), asset=USD
        )

        assert gbp["totals"]["assets"] == 12000
        assert usd["totals"]["assets"] == 6000
        # The summed total that used to appear (18000) is now nowhere.
        assert gbp["totals"]["assets"] + usd["totals"]["assets"] == 18000
        assert gbp["identity_ok"] is True
        assert usd["identity_ok"] is True
        assert gbp["totals"]["assets"] != 18000
        assert usd["totals"]["assets"] != 18000

        with pytest.raises(ReportEngineError):
            await generate_bs(world.db, "main", as_at=date(2026, 12, 31))
    finally:
        await world.close()


async def test_pl_per_asset_filters_before_subtotals(monkeypatch) -> None:
    """P12: each P&L subtotal is computed inside ONE asset."""
    world = await _multi_asset_world(monkeypatch)
    try:
        gbp = await generate_pl(
            world.db,
            "main",
            world.period_start,
            world.period_end,
            asset=GBP,
        )
        usd = await generate_pl(
            world.db,
            "main",
            world.period_start,
            world.period_end,
            asset=USD,
        )

        assert gbp["totals"]["revenue"] == 10000
        assert usd["totals"]["revenue"] == 5000
        assert gbp["profit"] == 10000
        assert usd["profit"] == 5000
        assert gbp["profit"] != 15000

        with pytest.raises(ReportEngineError):
            await generate_pl(
                world.db, "main", world.period_start, world.period_end
            )
    finally:
        await world.close()


async def test_trial_balance_per_asset_balances(monkeypatch) -> None:
    """P12: the TB identity holds separately in each asset."""
    world = await _multi_asset_world(monkeypatch)
    try:
        gbp = await generate_tb(
            world.db, "main", as_at=date(2026, 12, 31), asset=GBP
        )
        usd = await generate_tb(
            world.db, "main", as_at=date(2026, 12, 31), asset=USD
        )

        assert gbp["total_debits"] == gbp["total_credits"] == 12000
        assert usd["total_debits"] == usd["total_credits"] == 6000
        assert [a["code"] for a in gbp["accounts"]] == ["1000", "2210", "4000"]
        assert [a["code"] for a in usd["accounts"]] == ["1010", "2210", "4000"]
    finally:
        await world.close()


async def test_route_multi_asset_envelope_has_no_summed_total(
    monkeypatch,
) -> None:
    """P12: no asset= on a multi-asset book -> one report per asset."""
    from src.routes import formance_reports as frr

    world = await _multi_asset_world(monkeypatch)
    try:
        monkeypatch.setattr(
            frr, "_resolve_scope", AsyncMock(return_value=(None, "main"))
        )
        monkeypatch.setattr(
            frr, "verify_against_postgres", AsyncMock(return_value=[])
        )
        response = await frr.formance_report(
            "balance-sheet",
            period_start=None,
            period_end=None,
            as_at=date(2026, 12, 31),
            entity_id=None,
            asset=None,
            db=world.db,
        )
        body = json.loads(response.body)

        assert response.status_code == 200
        assert body["multi_asset"] is True
        assert body["asset"] is None
        assert body["assets"] == [GBP, USD]
        assert set(body["reports"]) == {GBP, USD}
        assert body["reports"][GBP]["totals"]["assets"] == 12000
        assert body["reports"][USD]["totals"]["assets"] == 6000
        assert body["cross_check"]["ok"] is None
        assert "no asset dimension" in body["cross_check"]["note"]
    finally:
        await world.close()


async def test_route_asset_selects_one_statement(monkeypatch) -> None:
    """P12: ?asset=GBP/2 returns the GBP-only statement, identity intact."""
    from src.routes import formance_reports as frr

    world = await _multi_asset_world(monkeypatch)
    try:
        monkeypatch.setattr(
            frr, "_resolve_scope", AsyncMock(return_value=(None, "main"))
        )
        monkeypatch.setattr(
            frr, "verify_against_postgres", AsyncMock(return_value=[])
        )
        response = await frr.formance_report(
            "balance-sheet",
            period_start=None,
            period_end=None,
            as_at=date(2026, 12, 31),
            entity_id=None,
            asset=GBP,
            db=world.db,
        )
        body = json.loads(response.body)

        assert response.status_code == 200
        assert "multi_asset" not in body
        assert body["report"]["totals"]["assets"] == 12000
        assert body["report"]["identity_ok"] is True
        assert "base-currency Postgres total" in body["cross_check"]["note"]
    finally:
        await world.close()


async def test_route_unknown_asset_names_present_assets(monkeypatch) -> None:
    """P12: an absent asset is a 422 naming the valid assets."""
    from src.routes import formance_reports as frr

    world = await _multi_asset_world(monkeypatch)
    try:
        monkeypatch.setattr(
            frr, "_resolve_scope", AsyncMock(return_value=(None, "main"))
        )
        response = await frr.formance_report(
            "balance-sheet",
            period_start=None,
            period_end=None,
            as_at=date(2026, 12, 31),
            entity_id=None,
            asset="JPY/0",
            db=world.db,
        )
        body = json.loads(response.body)

        assert response.status_code == 422
        assert body["type"] == "invalid_asset"
        assert GBP in body["message"]
        assert USD in body["message"]
    finally:
        await world.close()


async def test_route_malformed_asset_is_422(monkeypatch) -> None:
    """P12: the asset grammar is enforced at the route."""
    from src.routes import formance_reports as frr

    world = await _multi_asset_world(monkeypatch)
    try:
        response = await frr.formance_report(
            "balance-sheet",
            period_start=None,
            period_end=None,
            as_at=date(2026, 12, 31),
            entity_id=None,
            asset="gbp",
            db=world.db,
        )
        body = json.loads(response.body)

        assert response.status_code == 422
        assert body["type"] == "invalid_asset"
        assert "CODE>/<precision" in body["message"]
    finally:
        await world.close()


async def test_route_single_asset_book_is_unchanged(monkeypatch) -> None:
    """P12: a single-asset book with no asset keeps the legacy response."""
    from src.routes import formance_reports as frr

    world = await make_world(
        monkeypatch,
        entries=[
            (
                "capital",
                "posted",
                "2026-01-05T09:00:00+00:00",
                [
                    {
                        "source": "3000",
                        "destination": "1000",
                        "amount": "100.00",
                        "asset": GBP,
                    }
                ],
                {},
            )
        ],
        balances={"1000": {GBP: "100.00"}, "3000": {GBP: "-100.00"}},
    )
    try:
        monkeypatch.setattr(
            frr, "_resolve_scope", AsyncMock(return_value=(None, "main"))
        )
        monkeypatch.setattr(
            frr, "verify_against_postgres", AsyncMock(return_value=[])
        )
        response = await frr.formance_report(
            "balance-sheet",
            period_start=None,
            period_end=None,
            as_at=date(2026, 12, 31),
            entity_id=None,
            asset=None,
            db=world.db,
        )
        body = json.loads(response.body)

        assert response.status_code == 200
        assert "multi_asset" not in body
        assert "reports" not in body
        assert body["report"]["totals"]["assets"] == 10000
        assert body["report"]["identity_ok"] is True
    finally:
        await world.close()


async def test_route_coa_refuses_multi_asset_and_names_assets(
    monkeypatch,
) -> None:
    """P12: the CoA report names the assets and tells the caller to pass one."""
    from src.routes import formance_reports as frr

    world = await _multi_asset_world(monkeypatch)
    try:
        monkeypatch.setattr(
            frr, "_resolve_scope", AsyncMock(return_value=(None, "main"))
        )
        monkeypatch.setattr(frr, "formance_client", world.fake)
        response = await frr.formance_report(
            "chart-of-accounts",
            period_start=None,
            period_end=None,
            as_at=date(2026, 12, 31),
            entity_id=None,
            asset=None,
            db=world.db,
        )
        body = json.loads(response.body)

        assert response.status_code == 422
        assert body["type"] == "report_engine_error"
        assert GBP in body["message"]
        assert USD in body["message"]
        assert "pass asset=" in body["message"]
    finally:
        await world.close()
