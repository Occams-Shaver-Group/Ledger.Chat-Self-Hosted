"""General ledger / journal / working-paper CSV exports for the year-end pack.

Every export is deterministic and uses exact integer pence arithmetic: money
values are held as ``int`` pence and formatted as decimal strings with
``divmod`` (never floats).  The row-returning methods feed the XLSX working
papers so the CSV and spreadsheet figures come from one query and one set of
totals.  Nothing here reads configuration, secrets, tokens or LLM settings.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import date, datetime
from typing import Any, Iterable, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.bank_account import BankAccount
from src.models.contact import Contact
from src.models.reconciliation import ReconciliationSession
from src.models.transaction import Posting, Transaction, VATLine

# ---------------------------------------------------------------------------
# Formatting primitives
# ---------------------------------------------------------------------------

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CSV_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _decimal(pence: Any) -> str:
    """Integer pence as a plain decimal string (``790000`` -> ``"7900.00"``)."""
    if pence is None or pence == "":
        return ""
    try:
        amount = int(pence)
    except (TypeError, ValueError):
        return str(pence)
    sign = "-" if amount < 0 else ""
    whole, fraction = divmod(abs(amount), 100)
    return f"{sign}{whole}.{fraction:02d}"


def _csv_cell(value: Any) -> Any:
    """Neutralise a spreadsheet formula without turning numbers into text."""
    if (
        isinstance(value, str)
        and value.startswith(_CSV_FORMULA_PREFIXES)
        and not _CSV_NUMBER.fullmatch(value)
    ):
        return "'" + value
    return value


def _text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def rows_to_csv(
    header: Iterable[Any],
    rows: Iterable[Iterable[Any]],
    money_columns: Iterable[int] = (),
) -> str:
    """Render a header + row lists as CSV (LF line endings, decimal money)."""
    money = set(money_columns)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([_csv_cell(_text_value(cell)) for cell in header])
    for row in rows:
        cells: list[Any] = []
        for index, value in enumerate(row):
            if index in money and value is not None and value != "":
                cells.append(_csv_cell(_decimal(value)))
            else:
                cells.append(_csv_cell(_text_value(value)))
        writer.writerow(cells)
    return buffer.getvalue()


def _coalesced_date():
    return func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class GeneralLedgerExportService:
    """Async exports over the posted/reversed ledger, scoped to one entity."""

    # ------------------------------------------------------------------
    # General ledger
    # ------------------------------------------------------------------

    @staticmethod
    async def general_ledger_rows(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> tuple[list[str], list[list[Any]]]:
        """Posted/reversed postings in the period with a per-account running balance.

        The running balance is debit-positive and carries the account's opening
        balance (movements strictly before ``start_date``) into the period, so
        every row shows the true account balance after that posting.
        """
        coalesced = _coalesced_date()
        header = [
            "account_code",
            "account_name",
            "date",
            "reference",
            "description",
            "debit",
            "credit",
            "running_balance",
        ]

        # Opening balances (debit-positive) per account before the window.
        opening_stmt = (
            select(
                Posting.account_id,
                func.sum(Posting.debit_amount - Posting.credit_amount),
            )
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced < start_date,
            )
            .group_by(Posting.account_id)
        )
        opening = {
            account_id: int(total or 0)
            for account_id, total in (await db.execute(opening_stmt)).all()
        }

        stmt = (
            select(
                Posting.id,
                Posting.account_id,
                Account.code,
                Account.name,
                coalesced.label("txn_date"),
                Transaction.reference,
                Transaction.description,
                Posting.description,
                Posting.debit_amount,
                Posting.credit_amount,
            )
            .select_from(Posting)
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .join(Account, Posting.account_id == Account.id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced >= start_date,
                coalesced <= end_date,
            )
            .order_by(
                Account.code,
                coalesced,
                Transaction.reference,
                Posting.id,
            )
        )
        rows_out: list[list[Any]] = []
        running = dict(opening)
        for (
            _posting_id,
            account_id,
            account_code,
            account_name,
            txn_date,
            reference,
            txn_description,
            posting_description,
            debit,
            credit,
        ) in (await db.execute(stmt)).all():
            balance = running.get(account_id, 0) + int(debit) - int(credit)
            running[account_id] = balance
            rows_out.append(
                [
                    account_code,
                    account_name,
                    _text_value(txn_date),
                    reference or "",
                    posting_description or txn_description or "",
                    int(debit),
                    int(credit),
                    balance,
                ]
            )
        return header, rows_out

    @staticmethod
    async def export_general_ledger_csv(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> str:
        header, rows = await GeneralLedgerExportService.general_ledger_rows(
            db, entity_id, start_date, end_date
        )
        return rows_to_csv(header, rows, money_columns=(5, 6, 7))

    # ------------------------------------------------------------------
    # Journal entries
    # ------------------------------------------------------------------

    @staticmethod
    async def journal_entries_rows(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> tuple[list[str], list[list[Any]]]:
        """One row per posting, ordered by date, reference, journal/posting order."""
        coalesced = _coalesced_date()
        header = [
            "journal_id",
            "reference",
            "date",
            "journal_description",
            "account_code",
            "account_name",
            "posting_description",
            "debit",
            "credit",
        ]
        stmt = (
            select(
                Transaction.id,
                Transaction.reference,
                coalesced.label("txn_date"),
                Transaction.description,
                Account.code,
                Account.name,
                Posting.description,
                Posting.debit_amount,
                Posting.credit_amount,
            )
            .select_from(Posting)
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .join(Account, Posting.account_id == Account.id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced >= start_date,
                coalesced <= end_date,
            )
            .order_by(
                coalesced,
                Transaction.reference,
                Transaction.id,
                Posting.created_at,
                Posting.id,
            )
        )
        rows_out: list[list[Any]] = []
        for (
            journal_id,
            reference,
            txn_date,
            journal_description,
            account_code,
            account_name,
            posting_description,
            debit,
            credit,
        ) in (await db.execute(stmt)).all():
            rows_out.append(
                [
                    str(journal_id),
                    reference or "",
                    _text_value(txn_date),
                    journal_description or "",
                    account_code,
                    account_name,
                    posting_description or "",
                    int(debit),
                    int(credit),
                ]
            )
        return header, rows_out

    @staticmethod
    async def export_journal_entries_csv(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> str:
        header, rows = await GeneralLedgerExportService.journal_entries_rows(
            db, entity_id, start_date, end_date
        )
        return rows_to_csv(header, rows, money_columns=(7, 8))

    # ------------------------------------------------------------------
    # Chart of accounts
    # ------------------------------------------------------------------

    @staticmethod
    async def chart_of_accounts_rows(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> tuple[list[str], list[list[Any]]]:
        header = ["code", "name", "type", "category", "vat_rate", "is_active"]
        stmt = (
            select(
                Account.code,
                Account.name,
                Account.type,
                Account.category,
                Account.vat_rate,
                Account.is_active,
            )
            .where(Account.entity_id == entity_id)
            .order_by(Account.code)
        )
        rows_out = [
            [
                code,
                name,
                type_,
                category,
                vat_rate or "",
                bool(is_active),
            ]
            for code, name, type_, category, vat_rate, is_active in (
                await db.execute(stmt)
            ).all()
        ]
        return header, rows_out

    @staticmethod
    async def export_chart_of_accounts_csv(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> str:
        header, rows = await GeneralLedgerExportService.chart_of_accounts_rows(
            db, entity_id
        )
        return rows_to_csv(header, rows)

    # ------------------------------------------------------------------
    # Contacts
    # ------------------------------------------------------------------

    @staticmethod
    async def contacts_rows(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[str], list[list[Any]]]:
        header = [
            "name",
            "type",
            "company",
            "email",
            "phone",
            "address_line1",
            "address_line2",
            "city",
            "postcode",
            "country",
            "vat_number",
            "payment_terms",
            "status",
        ]
        stmt = select(Contact)
        if entity_id is not None:
            stmt = stmt.where(Contact.entity_id == entity_id)
        stmt = stmt.order_by(Contact.name, Contact.id)
        rows_out = [
            [
                contact.name,
                contact.type,
                contact.company or "",
                contact.email or "",
                contact.phone or "",
                contact.address_line1 or "",
                contact.address_line2 or "",
                contact.city or "",
                contact.postcode or "",
                contact.country or "",
                contact.vat_number or "",
                contact.payment_terms or "",
                contact.status,
            ]
            for contact in (await db.execute(stmt)).scalars().all()
        ]
        return header, rows_out

    @staticmethod
    async def export_contacts_csv(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID] = None,
    ) -> str:
        header, rows = await GeneralLedgerExportService.contacts_rows(
            db, entity_id
        )
        return rows_to_csv(header, rows)

    # ------------------------------------------------------------------
    # Bank reconciliation
    # ------------------------------------------------------------------

    @staticmethod
    async def bank_reconciliation_rows(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> tuple[list[str], list[list[Any]]]:
        header = [
            "bank_account",
            "start_date",
            "end_date",
            "status",
            "opening_balance",
            "closing_balance",
            "matched_count",
            "unmatched_count",
            "total_bank_lines",
        ]
        stmt = (
            select(ReconciliationSession, BankAccount.name)
            .join(
                BankAccount,
                ReconciliationSession.bank_account_id == BankAccount.id,
            )
            .where(
                BankAccount.entity_id == entity_id,
                ReconciliationSession.start_date <= end_date,
                ReconciliationSession.end_date >= start_date,
            )
            .order_by(
                BankAccount.name,
                ReconciliationSession.start_date,
                ReconciliationSession.id,
            )
        )
        rows_out = [
            [
                bank_name,
                _text_value(session.start_date),
                _text_value(session.end_date),
                session.status,
                int(session.opening_balance),
                int(session.closing_balance),
                int(session.matched_count),
                int(session.unmatched_count),
                int(session.total_bank_lines),
            ]
            for session, bank_name in (await db.execute(stmt)).all()
        ]
        return header, rows_out

    @staticmethod
    async def export_bank_reconciliation_csv(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> str:
        header, rows = await GeneralLedgerExportService.bank_reconciliation_rows(
            db, entity_id, start_date, end_date
        )
        return rows_to_csv(header, rows, money_columns=(4, 5))

    # ------------------------------------------------------------------
    # Tax summary
    # ------------------------------------------------------------------

    @staticmethod
    async def tax_summary_rows(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> tuple[list[str], list[list[Any]]]:
        """VAT summary grouped by direction/rate with a zero-safe TOTAL row."""
        coalesced = _coalesced_date()
        header = ["vat_type", "vat_rate", "net_amount", "vat_amount", "line_count"]
        stmt = (
            select(
                VATLine.vat_type,
                VATLine.vat_rate,
                func.coalesce(func.sum(VATLine.net_amount), 0),
                func.coalesce(func.sum(VATLine.vat_amount), 0),
                func.count(VATLine.id),
            )
            .select_from(VATLine)
            .join(Posting, VATLine.posting_id == Posting.id)
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced >= start_date,
                coalesced <= end_date,
            )
            .group_by(VATLine.vat_type, VATLine.vat_rate)
            .order_by(VATLine.vat_type, VATLine.vat_rate)
        )
        rows_out: list[list[Any]] = []
        total_net = 0
        total_vat = 0
        total_lines = 0
        for vat_type, vat_rate, net_amount, vat_amount, line_count in (
            await db.execute(stmt)
        ).all():
            net = int(net_amount or 0)
            vat = int(vat_amount or 0)
            count = int(line_count or 0)
            total_net += net
            total_vat += vat
            total_lines += count
            rows_out.append([vat_type, vat_rate, net, vat, count])
        rows_out.append(["TOTAL", "", total_net, total_vat, total_lines])
        return header, rows_out

    @staticmethod
    async def export_tax_summary_csv(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        start_date: date,
        end_date: date,
    ) -> str:
        header, rows = await GeneralLedgerExportService.tax_summary_rows(
            db, entity_id, start_date, end_date
        )
        return rows_to_csv(header, rows, money_columns=(2, 3))
