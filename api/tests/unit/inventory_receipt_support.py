"""Shared SQLite harness pieces for a stock receipt's purchase journal.

A receipt now posts Dr Inventory (+ input tax) / Cr Accounts Payable or Bank
in the same transaction as the movement, so every stock harness needs the
accounting tables as well as the two stock tables. The DDL lives here once
(the same hand-written shape the invoice-approval harness uses) so the
ledger, invoice-COGS and credit-note worlds cannot drift apart, and so a
change to a posting column is made in one place.

The seeded chart carries the classes the receipt resolves by NAME: stock is
Asset/CurrentAsset, the bank is Asset/Bank, AP and input VAT are
Liability/CurrentLiability. ``4000`` is Revenue on purpose — it is what the
wrong-class refusal tests point an item's inventory code at.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account

#: The bank account every cash receipt in the existing tests pays from.
BANK_ACCOUNT_CODE = "1010"

ACCOUNTING_TABLES: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        code VARCHAR(10) NOT NULL,
        name VARCHAR(255) NOT NULL,
        category VARCHAR(20) NOT NULL,
        type VARCHAR(30) NOT NULL,
        parent_id CHAR(36),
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
        entity_id CHAR(36),
        reference VARCHAR(14) UNIQUE,
        description TEXT,
        contact_id CHAR(36),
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
        transaction_id CHAR(36) NOT NULL,
        account_id CHAR(36) NOT NULL,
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
        posting_id CHAR(36) NOT NULL,
        vat_rate VARCHAR(10) NOT NULL,
        vat_amount INTEGER NOT NULL,
        net_amount INTEGER NOT NULL,
        vat_type VARCHAR(6) NOT NULL
    )
    """,
]

#: code -> (name, category, type) — one chart every receipt world seeds.
DEFAULT_CHART: dict[str, tuple[str, str, str]] = {
    "1010": ("Bank Current Account", "Asset", "Bank"),
    "1200": ("Stock", "Asset", "CurrentAsset"),
    "2000": ("Accounts Payable", "Liability", "CurrentLiability"),
    "2220": ("Input VAT", "Liability", "CurrentLiability"),
    "4000": ("Sales", "Revenue", "Revenue"),
    "5000": ("Cost of Sales", "Expense", "DirectCost"),
}


async def seed_accounts(
    db: AsyncSession,
    entity_id: uuid.UUID | None = None,
    *,
    chart: dict[str, tuple[str, str, str]] | None = None,
) -> dict[str, Account]:
    """Insert the default chart (or ``chart``) for one entity scope, once.

    Returns the rows keyed by code so a test can assert against their ids.
    The caller owns the commit; a harness commits before yielding.
    """
    rows = chart if chart is not None else DEFAULT_CHART
    accounts = {
        code: Account(
            id=uuid.uuid4(),
            entity_id=entity_id,
            code=code,
            name=name,
            category=category,
            type=account_type,
            is_active=True,
        )
        for code, (name, category, account_type) in rows.items()
    }
    db.add_all(accounts.values())
    await db.commit()
    return accounts
