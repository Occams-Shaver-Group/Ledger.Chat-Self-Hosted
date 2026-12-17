"""Year-end accounts pack builder — immutable accountant handoff pack.

One close produces a complete, self-contained pack: a README, trial balance
CSV, P&L/balance-sheet PDFs, general-ledger/journal/COA/contacts/bank/tax
CSV exports, aged receivables/payables PDFs, closing-journal PDF, XLSX working
papers, optional filing-period accounts, a deterministic manifest with SHA-256
hashes and a ZIP of everything.  The pack is built atomically inside
``YearEndCloseService.close_period`` and its files are never rewritten: a
reopen only marks ``pack_superseded_at``.

No secrets, tokens, environment dumps or LLM configuration are ever read into
pack content.  All money arithmetic uses exact integer pence.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import importlib.metadata
import io
import json
import os
import re
import textwrap
import uuid
import zipfile
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.entity import (
    Entity,
    VALID_ACCOUNTING_BASES,
    VALID_FRAMEWORKS,
)
from src.models.transaction import Posting, Transaction
from src.models.year_end import (
    FilingPeriod,
    FiscalYearClose,
    YearEndPackFile,
)
from src.services.fiscal_year_service import FiscalYearService
from src.services.general_ledger_export_service import (
    GeneralLedgerExportService,
    _decimal,
    rows_to_csv,
)
from src.services.report_presentation import labels_for
from src.services.report_render import (
    render_report_csv,
    render_report_html,
    render_report_pdf,
)
from src.services.report_service import ReportService, ReportServiceError
from src.validators.report import ReportRunRequest
from src.services.year_end_close_service import (
    YearEndNotFoundError,
    YearEndValidationError,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PACK_VERSION = 1

NOT_STATUTORY_WARNING = (
    "This pack is an accountant handoff pack produced from the ledger; it is "
    "not statutory accounts and is not a Companies House or HMRC filing."
)

CLOSING_JOURNAL_EXCLUSION_NOTE = (
    "Closing-journal and reopen-reversal transactions are excluded from "
    "Profit and Loss statements."
)

PDF_FALLBACK_LABEL = (
    "[Lightweight text rendering — full PDF renderer unavailable]"
)

README_FILE = "00-README.txt"
TRIAL_BALANCE_CSV = "01-trial-balance.csv"
PROFIT_AND_LOSS_PDF = "02-profit-and-loss.pdf"
BALANCE_SHEET_PDF = "03-balance-sheet.pdf"
GENERAL_LEDGER_CSV = "04-general-ledger.csv"
JOURNAL_ENTRIES_CSV = "05-journal-entries.csv"
CHART_OF_ACCOUNTS_CSV = "06-chart-of-accounts.csv"
CONTACTS_CSV = "07-contacts.csv"
AGED_RECEIVABLES_PDF = "08-aged-receivables.pdf"
AGED_PAYABLES_PDF = "09-aged-payables.pdf"
BANK_RECONCILIATION_CSV = "10-bank-reconciliation.csv"
TAX_SUMMARY_CSV = "11-tax-summary.csv"
CLOSING_JOURNAL_PDF = "16-closing-journal.pdf"
WORKING_PAPERS_XLSX = "17-working-papers.xlsx"
FILING_PERIOD_ACCOUNTS_PDF = "18-filing-period-accounts.pdf"
MANIFEST_FILE = "manifest.json"
PACK_ZIP_FILE = "accounts-pack.zip"

#: Working-paper slots with no source model in this slice (12-15).
OPTIONAL_FILES_OMITTED = [
    "12-fixed-asset-register.csv",
    "13-inventory-schedule.csv",
    "14-director-loans.csv",
    "15-other-working-papers.csv",
]

_CONTENT_TYPES = {
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".json": "application/json",
    ".zip": "application/zip",
}

REQUIRED_PACK_FILES = [
    README_FILE,
    TRIAL_BALANCE_CSV,
    PROFIT_AND_LOSS_PDF,
    BALANCE_SHEET_PDF,
    GENERAL_LEDGER_CSV,
    JOURNAL_ENTRIES_CSV,
    CHART_OF_ACCOUNTS_CSV,
    CONTACTS_CSV,
    AGED_RECEIVABLES_PDF,
    AGED_PAYABLES_PDF,
    BANK_RECONCILIATION_CSV,
    TAX_SUMMARY_CSV,
    CLOSING_JOURNAL_PDF,
    WORKING_PAPERS_XLSX,
    MANIFEST_FILE,
    PACK_ZIP_FILE,
]

WORKING_PAPER_TABS = [
    "Trial Balance",
    "Profit and Loss",
    "Balance Sheet",
    "General Ledger",
    "Journals",
    "Chart of Accounts",
    "Contacts",
    "Aged Receivables",
    "Aged Payables",
    "Bank Reconciliation",
    "Tax Summary",
    "Closing Journal",
    "Filing Period Accounts",
]

FILING_PERIOD_PDF_HEADING = "Filing Period Accounts"
PROVISIONAL_HEADING = (
    "PROVISIONAL — filing period extends beyond closed accounting years"
)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def sha256_hex(data: bytes) -> str:
    """SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def content_type_for(filename: str) -> str:
    """MIME type for a pack filename."""
    _, dot, ext = filename.rpartition(".")
    key = f".{ext.lower()}" if dot else ""
    return _CONTENT_TYPES.get(key, "application/octet-stream")


def _source_revision() -> str:
    """Best-effort source revision from safe deploy markers (never secrets)."""
    for key in ("APP_REVISION", "GIT_COMMIT"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    try:
        version = importlib.metadata.version("agentic-accounting")
    except importlib.metadata.PackageNotFoundError:
        version = ""
    return version or "unknown"


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return "" if value is None else str(value)


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "entity"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def build_manifest(
    close: Any,
    entity: Any,
    files: dict[str, bytes],
    filing_snapshot: dict[str, Any],
    prior_snapshot: Optional[dict[str, Any]],
    generated_at: datetime,
    *,
    optional_files_omitted: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Deterministic manifest for the content files (before manifest/zip)."""
    file_entries = [
        {
            "filename": filename,
            "content_type": content_type_for(filename),
            "bytes": len(data),
            "sha256": sha256_hex(data),
        }
        for filename, data in sorted(files.items())
    ]
    start = getattr(close, "fiscal_year_start", None)
    end = getattr(close, "fiscal_year_end", None)
    pack_version = getattr(close, "pack_version", None) or PACK_VERSION
    if optional_files_omitted is None:
        optional_files_omitted = OPTIONAL_FILES_OMITTED
    return {
        "close_id": str(getattr(close, "id", "")),
        "entity_id": str(getattr(close, "entity_id", "")),
        "entity_name": getattr(entity, "name", "") or "",
        "period": f"year ending {_iso(end)}",
        "start_date": _iso(start),
        "end_date": _iso(end),
        "pack_version": int(pack_version),
        "superseded": False,
        "generated_at": generated_at.isoformat(),
        "files": file_entries,
        "filing_period": filing_snapshot,
        "prior_close": prior_snapshot,
        "source_revision": _source_revision(),
        "warning": NOT_STATUTORY_WARNING,
        "pl_exclusion_note": CLOSING_JOURNAL_EXCLUSION_NOTE,
        "optional_files_omitted": list(optional_files_omitted),
    }


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """Deterministic JSON encoding of a manifest."""
    return json.dumps(
        manifest,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _cell_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (int, float, bool, str)):
        return value
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def build_working_papers_xlsx(sheets: dict[str, list[list[Any]]]) -> bytes:
    """Build the XLSX working papers: one tab per key, rows in order.

    Money cells are written as integer pence so the totals tie exactly to the
    report payloads and CSV exports without binary rounding.
    """
    workbook = Workbook()
    default = workbook.active
    first = True
    bold = Font(bold=True)
    for title, rows in sheets.items():
        if first:
            ws = default
            ws.title = title[:31]
            first = False
        else:
            ws = workbook.create_sheet(title=title[:31])
        for row_index, row in enumerate(rows, start=1):
            for col_index, value in enumerate(row, start=1):
                cell = ws.cell(
                    row=row_index,
                    column=col_index,
                    value=_cell_value(value),
                )
                if row_index == 1:
                    cell.font = bold
        for col_index in range(1, max((len(r) for r in rows), default=0) + 1):
            ws.column_dimensions[get_column_letter(col_index)].width = 20
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def build_zip(folder_name: str, files: dict[str, bytes]) -> bytes:
    """ZIP every file under ``folder_name/`` (deterministic order)."""
    folder = (folder_name or "pack").strip("/") or "pack"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, data in sorted(files.items()):
            archive.writestr(f"{folder}/{filename}", data)
    return buffer.getvalue()


def select_filing_period(
    filing_periods: Iterable[Any],
    fiscal_year_start: date,
    fiscal_year_end: date,
) -> Optional[Any]:
    """Pick the filing period that belongs to an accounting year.

    Exact match first; else the latest period ending within the accounting
    year; else the latest overlapping period; else ``None``.
    """
    periods = list(filing_periods)
    exact = [
        p
        for p in periods
        if p.start_date == fiscal_year_start and p.end_date == fiscal_year_end
    ]
    if exact:
        return max(
            exact,
            key=lambda p: (
                p.end_date,
                p.start_date,
                str(getattr(p, "id", "")),
            ),
        )
    within = [
        p
        for p in periods
        if fiscal_year_start <= p.end_date <= fiscal_year_end
    ]
    if within:
        return max(
            within,
            key=lambda p: (
                p.end_date,
                p.start_date,
                str(getattr(p, "id", "")),
            ),
        )
    overlapping = [
        p
        for p in periods
        if p.start_date <= fiscal_year_end and p.end_date >= fiscal_year_start
    ]
    if overlapping:
        return max(
            overlapping,
            key=lambda p: (
                p.end_date,
                p.start_date,
                str(getattr(p, "id", "")),
            ),
        )
    return None


def filing_accounts_status(
    filing_end: date,
    closed_ends: Iterable[date],
) -> bool:
    """True (provisional) when no closed close ends on/after ``filing_end``."""
    return not any(end >= filing_end for end in closed_ends)


def ct_apportionment(
    regime: str,
    start_date: date,
    end_date: date,
    pl_activity: Iterable[Any],
) -> list[dict[str, Any]]:
    """Split filing-period P&L activity at 31 March for ``uk_ct`` periods.

    ``pl_activity`` entries are dicts (or objects) carrying a date
    (``date`` / ``effective_date``) and a credit-positive profit amount
    (``profit_minor`` / ``amount``).  Non-CT regimes and periods not crossing
    31 March return an empty list.
    """
    if (regime or "").strip().lower() != "uk_ct":
        return []
    if not FiscalYearService.crosses_31_march(start_date, end_date):
        return []
    splits = FiscalYearService.ct_apportionment_splits(start_date, end_date)
    totals = [0 for _ in splits]

    def _field(entry: Any, *keys: str) -> Any:
        if isinstance(entry, dict):
            for key in keys:
                if key in entry:
                    return entry[key]
            return None
        for key in keys:
            if hasattr(entry, key):
                return getattr(entry, key)
        return None

    for entry in pl_activity:
        raw_date = _field(entry, "date", "effective_date", "posting_date")
        if isinstance(raw_date, str):
            try:
                when = date.fromisoformat(raw_date[:10])
            except ValueError:
                continue
        elif isinstance(raw_date, datetime):
            when = raw_date.date()
        elif isinstance(raw_date, date):
            when = raw_date
        else:
            continue
        amount = _field(entry, "profit_minor", "amount")
        try:
            value = int(amount or 0)
        except (TypeError, ValueError):
            value = 0
        for index, (split_start, split_end) in enumerate(splits):
            if split_start <= when <= split_end:
                totals[index] += value
                break
    return [
        {
            "start": split_start.isoformat(),
            "end": split_end.isoformat(),
            "profit_minor": totals[index],
        }
        for index, (split_start, split_end) in enumerate(splits)
    ]


def _missing_periods(
    filing_start: date,
    filing_end: date,
    closed_ranges: Iterable[tuple[date, date]],
) -> list[dict[str, str]]:
    """Portions of the filing window not covered by any closed fiscal year."""
    clipped: list[tuple[date, date]] = []
    for start, end in closed_ranges:
        s = max(start, filing_start)
        e = min(end, filing_end)
        if s <= e:
            clipped.append((s, e))
    clipped.sort()
    merged: list[tuple[date, date]] = []
    for start, end in clipped:
        if merged and start.toordinal() <= merged[-1][1].toordinal() + 1:
            prev_start, prev_end = merged[-1]
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    missing: list[dict[str, str]] = []
    cursor = filing_start
    for start, end in merged:
        if start > cursor:
            missing.append(
                {
                    "start": cursor.isoformat(),
                    "end": date.fromordinal(start.toordinal() - 1).isoformat(),
                }
            )
        next_cursor = date.fromordinal(end.toordinal() + 1)
        cursor = max(cursor, next_cursor)
        if cursor > filing_end:
            break
    if cursor <= filing_end:
        missing.append({"start": cursor.isoformat(), "end": filing_end.isoformat()})
    return missing


def build_readme(
    *,
    entity_name: str,
    start_date: date,
    end_date: date,
    pack_version: int,
    generated_at: datetime,
    filing_snapshot: dict[str, Any],
    prior_snapshot: Optional[dict[str, Any]],
    included_files: Iterable[str],
    optional_files_omitted: Iterable[str],
    omitted_notes: Iterable[str] = (),
) -> str:
    """Human-readable README for the pack (no secrets or config dumps)."""
    lines: list[str] = [
        "Year-end accounts pack",
        "======================",
        f"Entity: {entity_name}",
        f"Period: year ending {_iso(end_date)} ({_iso(start_date)} to {_iso(end_date)})",
        f"Pack version: {pack_version}",
        f"Generated at: {generated_at.isoformat()}",
        "",
        f"Warning: {NOT_STATUTORY_WARNING}",
        "",
        "Profit and Loss presentation",
        "----------------------------",
        CLOSING_JOURNAL_EXCLUSION_NOTE,
        "",
        "Filing period",
        "-------------",
        f"Regime: {filing_snapshot.get('regime', '')}",
        f"Label: {filing_snapshot.get('label', '')}",
        (
            "Period: "
            f"{filing_snapshot.get('start_date', '')} to "
            f"{filing_snapshot.get('end_date', '')}"
        ),
    ]
    if filing_snapshot.get("equal_to_accounting_year"):
        lines.append("Filing period equals the accounting year.")
    else:
        lines.append("Filing period differs from the accounting year.")
        lines.append(
            "Filing-period accounts are included in "
            f"{FILING_PERIOD_ACCOUNTS_PDF} and the Filing Period Accounts tab."
        )
    if filing_snapshot.get("provisional"):
        lines.append(PROVISIONAL_HEADING)
    missing = filing_snapshot.get("missing_periods") or []
    if missing:
        spans = ", ".join(
            f"{item.get('start', '')} to {item.get('end', '')}"
            for item in missing
            if isinstance(item, dict)
        )
        if spans:
            lines.append(f"Missing closed accounting periods: {spans}")
    apportionment = filing_snapshot.get("ct_apportionment") or []
    if apportionment:
        lines.append("CT apportionment:")
        for split in apportionment:
            if isinstance(split, dict):
                lines.append(
                    "  "
                    f"{split.get('start', '')} to {split.get('end', '')}: "
                    f"profit {_decimal(split.get('profit_minor', 0))}"
                )
    lines.extend(["", "Prior-year comparatives", "-----------------------"])
    if prior_snapshot:
        lines.append(
            "Prior-year comparatives included from prior close "
            f"{prior_snapshot.get('close_id', '')} (year ended "
            f"{prior_snapshot.get('end_date', '')})."
        )
    else:
        lines.append(
            "No prior close exists; no prior-year comparatives are included."
        )
    notes = list(omitted_notes)
    if notes:
        lines.extend(["", "Omissions", "---------"])
        lines.extend(f"- {note}" for note in notes)
    lines.extend(["", "Files in this pack", "------------------"])
    lines.extend(f"- {name}" for name in included_files)
    lines.extend(["", "Optional files omitted", "----------------------"])
    lines.extend(f"- {name}" for name in optional_files_omitted)
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Working-paper sheet builders (pure; shared by tests and build_pack)
# ---------------------------------------------------------------------------


def trial_balance_sheet_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = [
        ["Code", "Account", "Category", "Debit", "Credit", "Net"]
    ]
    for account in report.get("accounts") or []:
        rows.append(
            [
                account.get("account_code", ""),
                account.get("account_name", ""),
                account.get("category", ""),
                int(account.get("debit_amount") or 0),
                int(account.get("credit_amount") or 0),
                int(account.get("net_amount") or 0),
            ]
        )
    rows.append(
        [
            "",
            "Totals",
            "",
            int(report.get("total_debits") or 0),
            int(report.get("total_credits") or 0),
            int(report.get("difference") or 0),
        ]
    )
    rows.append(
        [
            "",
            "Balanced",
            "",
            "true" if report.get("balanced") else "false",
            "",
            "",
        ]
    )
    return rows


def profit_and_loss_sheet_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = [["Section", "Code", "Account", "Amount"]]
    for key, fallback in (
        ("revenue", "Revenue"),
        ("direct_costs", "Direct Costs"),
        ("expenses", "Expenses"),
    ):
        section = report.get(key)
        if not isinstance(section, dict):
            continue
        heading = section.get("section_name") or fallback
        for account in section.get("accounts") or []:
            rows.append(
                [
                    heading,
                    account.get("account_code", ""),
                    account.get("account_name", ""),
                    int(account.get("amount") or 0),
                ]
            )
        subtotal = section.get("subtotal")
        if subtotal is not None:
            rows.append([heading, "", f"Total {heading.lower()}", int(subtotal)])
        if key == "direct_costs" and report.get("gross_profit") is not None:
            rows.append(
                [
                    "",
                    "",
                    report.get("gross_profit_label") or "Gross profit",
                    int(report.get("gross_profit") or 0),
                ]
            )
    if report.get("net_profit") is not None:
        rows.append(
            [
                "",
                "",
                report.get("net_profit_label") or "Net profit",
                int(report.get("net_profit") or 0),
            ]
        )
    return rows


def balance_sheet_sheet_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = [["Section", "Code", "Account", "Balance"]]
    for key, fallback in (
        ("current_assets", "Current Assets"),
        ("fixed_assets", "Fixed Assets"),
        ("current_liabilities", "Current Liabilities"),
        ("long_term_liabilities", "Long-term Liabilities"),
        ("equity", "Equity"),
    ):
        section = report.get(key)
        if not isinstance(section, dict):
            continue
        heading = section.get("section_name") or fallback
        for account in section.get("accounts") or []:
            amount = account.get("amount")
            if amount is None:
                amount = account.get("balance")
            rows.append(
                [
                    heading,
                    account.get("account_code", ""),
                    account.get("account_name", ""),
                    int(amount or 0),
                ]
            )
        subtotal = section.get("subtotal")
        if subtotal is not None:
            rows.append([heading, "", f"Total {heading.lower()}", int(subtotal)])
    for key, label in (
        ("total_assets", "Total assets"),
        ("total_liabilities", "Total liabilities"),
        ("total_liabilities_and_equity", "Total liabilities and equity"),
    ):
        if report.get(key) is not None:
            rows.append(
                ["", "", label, int(report.get(key) or 0)]
            )
    if report.get("balanced") is not None:
        rows.append(
            ["", "", "Balanced", "true" if report.get("balanced") else "false"]
        )
    return rows


def aged_sheet_rows(report: dict[str, Any], kind: str) -> list[list[Any]]:
    rows: list[list[Any]] = [["Bucket", "Count", "Total"]]
    for bucket in report.get("buckets") or []:
        rows.append(
            [
                bucket.get("bucket", ""),
                int(bucket.get("count") or 0),
                int(bucket.get("total") or 0),
            ]
        )
    rows.append(["Total", "", int(report.get("total_outstanding") or 0)])
    rows.append([])
    if kind == "aged_ap":
        rows.append(["Bill", "Supplier", "Bill date", "Days", "Outstanding"])
        for line in report.get("lines") or []:
            reference = (
                line.get("bill_reference")
                or line.get("transaction_reference")
                or line.get("transaction_id")
                or ""
            )
            contact = line.get("contact_name") or line.get("account_name") or ""
            when = line.get("due_date") or line.get("effective_date") or ""
            rows.append(
                [
                    reference,
                    contact,
                    _iso(when),
                    int(line.get("days_overdue") or 0),
                    int(line.get("outstanding") or 0),
                ]
            )
    else:
        rows.append(["Invoice", "Customer", "Due", "Days", "Outstanding"])
        for line in report.get("lines") or []:
            reference = (
                line.get("invoice_reference")
                or line.get("invoice_id")
                or ""
            )
            contact = line.get("contact_name") or ""
            when = line.get("due_date") or ""
            rows.append(
                [
                    reference,
                    contact,
                    _iso(when),
                    int(line.get("days_overdue") or 0),
                    int(line.get("outstanding") or 0),
                ]
            )
    return rows


# ---------------------------------------------------------------------------
# Ledger-derived P&L (closing/reversal journal artifacts excluded)
# ---------------------------------------------------------------------------


def _presentation_facts(entity: Any) -> tuple[str, str]:
    """Return ``(framework, basis)`` matching ReportService's legacy defaults."""
    framework = getattr(entity, "framework", None)
    if not isinstance(framework, str) or framework not in VALID_FRAMEWORKS:
        framework = "uk-gaap"
    basis = getattr(entity, "accounting_basis", None)
    if not isinstance(basis, str) or basis not in VALID_ACCOUNTING_BASES:
        basis = "accrual"
    return framework, basis


async def _journal_artifact_ids(
    db: AsyncSession, entity_id: uuid.UUID
) -> set[uuid.UUID]:
    """Closing-journal and reopen-reversal transaction ids for the entity."""
    stmt = select(
        FiscalYearClose.closing_journal_id,
        FiscalYearClose.reversal_journal_id,
    ).where(FiscalYearClose.entity_id == entity_id)
    return {
        journal_id
        for row in (await db.execute(stmt)).all()
        for journal_id in row
        if journal_id is not None
    }


async def _filtered_pl_totals(
    db: AsyncSession,
    entity_id: uuid.UUID,
    start_date: date,
    end_date: date,
    *,
    exclude_transaction_ids: set[uuid.UUID],
) -> tuple[dict[uuid.UUID, tuple[dict[str, Any], int]], list[dict[str, Any]]]:
    """Revenue/expense signed totals from postings, excluding close artifacts."""
    coalesced = func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )
    stmt = (
        select(
            Account.id,
            Account.code,
            Account.name,
            Account.category,
            Account.type,
            coalesced.label("txn_date"),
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
            Account.category.in_(("Revenue", "Expense")),
        )
        .order_by(coalesced, Posting.id)
    )
    if exclude_transaction_ids:
        stmt = stmt.where(Transaction.id.notin_(exclude_transaction_ids))

    account_totals: dict[uuid.UUID, tuple[dict[str, Any], int]] = {}
    pl_activity: list[dict[str, Any]] = []
    for (
        account_id,
        account_code,
        account_name,
        account_category,
        account_type,
        txn_date,
        debit,
        credit,
    ) in (await db.execute(stmt)).all():
        signed = int(credit) - int(debit)
        pl_activity.append({"date": txn_date, "profit_minor": signed})
        existing = account_totals.get(account_id)
        if existing is None:
            account_totals[account_id] = (
                {
                    "code": account_code,
                    "name": account_name,
                    "category": account_category,
                    "type": account_type,
                },
                signed,
            )
        else:
            account_totals[account_id] = (
                existing[0],
                existing[1] + signed,
            )
    return account_totals, pl_activity


def _assemble_pl_dict(
    account_totals: dict[uuid.UUID, tuple[dict[str, Any], int]],
    *,
    start_date: date,
    end_date: date,
    framework: str,
    basis: str,
    generated_at: datetime,
) -> dict[str, Any]:
    """Shape filtered ledger totals like ``ProfitAndLossReport.model_dump()``."""
    labels = labels_for(framework)

    def _line(
        account_id: uuid.UUID, info: dict[str, Any], amount: int
    ) -> dict[str, Any]:
        return {
            "account_id": str(account_id),
            "account_code": info["code"],
            "account_name": info["name"],
            "amount": amount,
            "previous_amount": None,
        }

    revenue_lines: list[dict[str, Any]] = []
    direct_cost_lines: list[dict[str, Any]] = []
    expense_lines: list[dict[str, Any]] = []
    for account_id, (info, signed) in sorted(
        account_totals.items(), key=lambda kv: kv[1][0]["code"]
    ):
        if info["category"] == "Revenue":
            revenue_lines.append(_line(account_id, info, signed))
        elif info["category"] == "Expense" and info["type"] == "DirectCost":
            direct_cost_lines.append(_line(account_id, info, -signed))
        elif info["category"] == "Expense":
            expense_lines.append(_line(account_id, info, -signed))

    revenue_total = sum(line["amount"] for line in revenue_lines)
    direct_costs_total = sum(line["amount"] for line in direct_cost_lines)
    expenses_total = sum(line["amount"] for line in expense_lines)
    gross_profit = revenue_total - direct_costs_total
    net_profit = gross_profit - expenses_total

    return {
        "report_type": "profit_and_loss",
        "start_date": start_date,
        "end_date": end_date,
        "comparison": False,
        "revenue": {
            "section_name": labels["revenue"],
            "accounts": revenue_lines,
            "subtotal": revenue_total,
            "previous_subtotal": None,
        },
        "direct_costs": {
            "section_name": labels["direct_costs"],
            "accounts": direct_cost_lines,
            "subtotal": direct_costs_total,
            "previous_subtotal": None,
        },
        "gross_profit": gross_profit,
        "gross_profit_label": labels["gross_profit"],
        "previous_gross_profit": None,
        "expenses": {
            "section_name": labels["expenses"],
            "accounts": expense_lines,
            "subtotal": expenses_total,
            "previous_subtotal": None,
        },
        "net_profit": net_profit,
        "net_profit_label": labels["net_profit"],
        "previous_net_profit": None,
        "basis": basis,
        "cash_basis": None,
        "framework": framework,
        "generated_at": generated_at,
    }


async def _ledger_pl_report(
    db: AsyncSession,
    entity: Any,
    entity_id: uuid.UUID,
    start_date: date,
    end_date: date,
    generated_at: datetime,
    *,
    exclude_transaction_ids: set[uuid.UUID],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    account_totals, pl_activity = await _filtered_pl_totals(
        db,
        entity_id,
        start_date,
        end_date,
        exclude_transaction_ids=exclude_transaction_ids,
    )
    framework, basis = _presentation_facts(entity)
    report = _assemble_pl_dict(
        account_totals,
        start_date=start_date,
        end_date=end_date,
        framework=framework,
        basis=basis,
        generated_at=generated_at,
    )
    return report, pl_activity


# ---------------------------------------------------------------------------
# HTML / PDF rendering (all text escaped)
# ---------------------------------------------------------------------------


def _html_document(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<title>{html_lib.escape(title)}</title>"
        "<style>"
        "body{font-family:Helvetica,Arial,sans-serif;font-size:10pt;}"
        "table{border-collapse:collapse;width:100%;margin-bottom:12px;}"
        "th,td{border:1px solid #999;padding:4px;text-align:left;}"
        ".provisional{color:#b00020;}"
        "</style></head><body>"
        f"{body}</body></html>"
    )


def _html_cell(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return html_lib.escape(_decimal(value))
    return html_lib.escape("" if value is None else str(value))


def _html_table(rows: Iterable[list[Any]]) -> str:
    parts = ["<table>"]
    for row_index, row in enumerate(rows):
        if not row:
            continue
        tag = "th" if row_index == 0 else "td"
        cells = "".join(
            f"<{tag}>{_html_cell(cell)}</{tag}>" for cell in row
        )
        parts.append(f"<tr>{cells}</tr>")
    parts.append("</table>")
    return "".join(parts)


def render_closing_journal_html(
    *,
    entity_name: str,
    start_date: date,
    end_date: date,
    journal_description: str,
    journal_lines: list[list[Any]],
) -> str:
    """Escaped HTML for the closing-journal PDF."""
    esc = html_lib.escape
    body = (
        f"<h1>{esc(entity_name)}</h1>"
        "<h2>Closing Journal</h2>"
        f"<p>Period: year ending {esc(_iso(end_date))} "
        f"({esc(_iso(start_date))} to {esc(_iso(end_date))})</p>"
        f"<p>Description: {esc(journal_description)}</p>"
    )
    if not journal_lines:
        body += "<p>No closing journal (zero activity close)</p>"
    else:
        body += _html_table(
            [
                [
                    "Date",
                    "Account code",
                    "Account name",
                    "Debit",
                    "Credit",
                    "Description",
                ],
                *journal_lines,
            ]
        )
    return _html_document("Closing Journal", body)


def render_filing_period_html(
    *,
    entity_name: str,
    label: str,
    regime: str,
    start_date: str,
    end_date: str,
    provisional: bool,
    tb_rows: list[list[Any]],
    pl_rows: list[list[Any]],
    bs_rows: Optional[list[list[Any]]],
    ct_apportionment_rows: list[dict[str, Any]],
    missing_periods: list[dict[str, str]],
) -> str:
    """Escaped HTML for the filing-period accounts PDF."""
    esc = html_lib.escape
    body = (
        f"<h1>{esc(entity_name)}</h1>"
        f"<h2>{esc(FILING_PERIOD_PDF_HEADING)}</h2>"
        f"<p>Regime: {esc(regime)}</p>"
        f"<p>Label: {esc(label)}</p>"
        f"<p>Period: {esc(start_date)} to {esc(end_date)}</p>"
    )
    if provisional:
        body += f"<h2 class=\"provisional\">{esc(PROVISIONAL_HEADING)}</h2>"
    if missing_periods:
        spans = ", ".join(
            f"{item.get('start', '')} to {item.get('end', '')}"
            for item in missing_periods
        )
        body += f"<p>Missing closed accounting periods: {esc(spans)}</p>"
    body += "<h3>Trial Balance</h3>" + _html_table(tb_rows)
    body += "<h3>Profit and Loss</h3>" + _html_table(pl_rows)
    if bs_rows is None:
        body += (
            "<h3>Balance Sheet</h3>"
            "<p>Balance sheet is not available for this entity's basis.</p>"
        )
    else:
        body += "<h3>Balance Sheet</h3>" + _html_table(bs_rows)
    if ct_apportionment_rows:
        body += "<h3>CT Apportionment</h3>"
        body += _html_table(
            [
                ["Start", "End", "Profit"],
                *[
                    [
                        split.get("start", ""),
                        split.get("end", ""),
                        int(split.get("profit_minor") or 0),
                    ]
                    for split in ct_apportionment_rows
                ],
            ]
        )
    return _html_document(FILING_PERIOD_PDF_HEADING, body)


_BLOCK_TAG_PATTERN = (
    r"address|article|aside|blockquote|dd|div|dl|dt|fieldset|figcaption|"
    r"figure|footer|form|h[1-6]|header|hr|li|main|nav|ol|p|pre|section|"
    r"table|tbody|td|tfoot|th|thead|tr|ul"
)
_PDF_LINE_WIDTH = 100
_PDF_LINES_PER_PAGE = 56


def _html_to_text_lines(source: str) -> list[str]:
    """Convert escaped report HTML to wrapped, whitespace-normalised lines.

    ``<head>``, ``<style>`` and ``<script>`` blocks are discarded entirely so
    CSS/JS never leaks into the fallback PDF as visible text.  Block elements
    and ``<br>`` become line breaks; entities are unescaped; long lines wrap.
    """
    text = source or ""
    text = re.sub(r"(?s)<!--.*?-->", " ", text)
    text = re.sub(r"(?is)<head\b[^>]*>.*?</head\s*>", "\n", text)
    text = re.sub(r"(?is)<style\b[^>]*>.*?</style\s*>", "\n", text)
    text = re.sub(r"(?is)<script\b[^>]*>.*?</script\s*>", "\n", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(
        rf"(?i)</?(?:{_BLOCK_TAG_PATTERN})\b[^>]*>", "\n", text
    )
    text = re.sub(r"<[^>]*>", " ", text)
    text = html_lib.unescape(text)

    lines: list[str] = []
    previous_blank = False
    for raw_line in text.splitlines():
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", raw_line).strip()
        if not cleaned:
            if lines and not previous_blank:
                lines.append("")
                previous_blank = True
            continue
        previous_blank = False
        wrapped = textwrap.wrap(
            cleaned,
            width=_PDF_LINE_WIDTH,
            break_long_words=True,
            break_on_hyphens=False,
        )
        lines.extend(wrapped or [""])
    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _minimal_pdf_bytes(source: str) -> bytes:
    """Minimal valid PDF fallback when WeasyPrint native libs are absent.

    Production uses WeasyPrint through ``invoice_service.render_pdf_bytes``;
    this only activates on an import/shared-library failure so the close and
    its pack still complete in stripped-down environments.  All content is
    rendered (paginated across pages) with a visible fallback label; nothing
    is silently truncated.
    """
    content_lines = _html_to_text_lines(source)
    lines = [PDF_FALLBACK_LABEL]
    if content_lines:
        lines.extend(["", *content_lines])
    pages = [
        lines[i : i + _PDF_LINES_PER_PAGE]
        for i in range(0, len(lines), _PDF_LINES_PER_PAGE)
    ] or [[""]]

    def _escape_pdf(value: str) -> str:
        return (
            value.replace("\\", "\\\\")
            .replace("(", "\\(")
            .replace(")", "\\)")
        )

    page_streams: list[bytes] = []
    for page_lines in pages:
        stream_lines = ["BT", "/F1 9 Tf", "50 790 Td"]
        for index, line in enumerate(page_lines):
            if index:
                stream_lines.append("0 -13 Td")
            stream_lines.append(f"({_escape_pdf(line)}) Tj")
        stream_lines.append("ET")
        page_streams.append(
            "\n".join(stream_lines).encode("cp1252", "replace")
        )

    page_count = len(page_streams)
    kids = " ".join(f"{4 + index * 2} 0 R" for index in range(page_count))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode(),
        (
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding >>"
        ),
    ]
    for index, stream in enumerate(page_streams):
        content_number = 5 + index * 2
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                "/Resources << /Font << /F1 3 0 R >> >> "
                f"/Contents {content_number} 0 R >>"
            ).encode()
        )
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode()
            + stream
            + b"\nendstream"
        )

    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_position = len(output)
    output += f"xref\n0 {len(objects) + 1}\n".encode()
    output += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        output += f"{offset:010d} 00000 n \n".encode()
    output += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_position}\n%%EOF\n"
    ).encode()
    return bytes(output)


def _render_report_pdf_safe(payload: dict[str, Any]) -> bytes:
    try:
        return render_report_pdf(payload)
    except (ImportError, OSError):
        return _minimal_pdf_bytes(render_report_html(payload))


def _render_invoice_pdf_safe(html_text: str) -> bytes:
    from src.services import invoice_service

    try:
        return invoice_service.render_pdf_bytes(html_text)
    except (ImportError, OSError):
        return _minimal_pdf_bytes(html_text)


# ---------------------------------------------------------------------------
# Pack service
# ---------------------------------------------------------------------------


class YearEndPackService:
    """Build, persist and read immutable year-end accounts packs."""

    @staticmethod
    def _report_request(
        template_name: str,
        start_date: date,
        end_date: date,
        entity_id: uuid.UUID,
    ) -> ReportRunRequest:
        return ReportRunRequest(
            template_name=template_name,
            start_date=start_date,
            end_date=end_date,
            entity_id=entity_id,
        )

    @staticmethod
    def _report_payload(
        report_type: str,
        report: Any,
        entity: Any,
        generated_at: datetime,
    ) -> dict[str, Any]:
        data = (
            report.model_dump()
            if hasattr(report, "model_dump")
            else dict(report)
        )
        return {
            "report_type": report_type,
            "report": data,
            "entity_name": getattr(entity, "name", "") or "",
            "currency": getattr(entity, "currency", None) or "GBP",
            "generated_at": generated_at.isoformat(),
        }

    @staticmethod
    async def build_pack(
        db: AsyncSession,
        close: FiscalYearClose,
        entity: Any = None,
        *,
        generated_at: Optional[datetime] = None,
    ) -> list[YearEndPackFile]:
        """Build and persist the full pack for a closed fiscal year.

        Adds ``YearEndPackFile`` rows and sets ``close.pack_manifest``; flushes
        but never commits (the caller commits the close and its pack atomically).
        """
        if generated_at is None:
            generated_at = _now_utc()
        if entity is None:
            entity = await db.get(Entity, close.entity_id)
        if entity is None:
            raise YearEndValidationError(
                f"entity {close.entity_id} for close {close.id} not found"
            )
        entity_name = getattr(entity, "name", "") or ""
        entity_id = close.entity_id
        fy_start = close.fiscal_year_start
        fy_end = close.fiscal_year_end

        # ---- Filing period ----
        filing_periods = list(
            (
                await db.execute(
                    select(FilingPeriod).where(
                        FilingPeriod.entity_id == entity_id
                    )
                )
            )
            .scalars()
            .all()
        )
        filing_period = select_filing_period(
            filing_periods, fy_start, fy_end
        )
        if filing_period is None:
            raise YearEndValidationError(
                f"No filing period found for entity {entity_id} accounting "
                f"year {fy_start.isoformat()} to {fy_end.isoformat()}"
            )

        # ---- Prior close (comparatives) ----
        prior = (
            await db.execute(
                select(FiscalYearClose)
                .where(
                    FiscalYearClose.entity_id == entity_id,
                    FiscalYearClose.status == "closed",
                    FiscalYearClose.fiscal_year_end < fy_end,
                )
                .order_by(FiscalYearClose.fiscal_year_end.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        prior_snapshot: Optional[dict[str, Any]] = None
        if prior is not None:
            prior_snapshot = {
                "close_id": str(prior.id),
                "start_date": prior.fiscal_year_start.isoformat(),
                "end_date": prior.fiscal_year_end.isoformat(),
                "net_profit_minor": prior.net_profit_minor,
                "closed_at": (
                    prior.closed_at.isoformat()
                    if prior.closed_at is not None
                    else None
                ),
            }

        files: dict[str, bytes] = {}
        omitted_notes: list[str] = []
        optional_omitted: list[str] = list(OPTIONAL_FILES_OMITTED)
        artifact_ids = await _journal_artifact_ids(db, entity_id)

        # ---- Standard reports ----
        request = YearEndPackService._report_request
        payload = YearEndPackService._report_payload

        tb = await ReportService.run_tb(
            db,
            request("trial_balance", fy_start, fy_end, entity_id),
            entity_id=entity_id,
        )
        tb_dict = tb.model_dump()
        tb_payload = payload("trial_balance", tb, entity, generated_at)
        files[TRIAL_BALANCE_CSV] = render_report_csv(tb_payload).encode("utf-8")

        pl_dict, _main_pl_activity = await _ledger_pl_report(
            db,
            entity,
            entity_id,
            fy_start,
            fy_end,
            generated_at,
            exclude_transaction_ids=artifact_ids,
        )
        pl_payload = payload("profit_and_loss", pl_dict, entity, generated_at)
        files[PROFIT_AND_LOSS_PDF] = _render_report_pdf_safe(pl_payload)

        bs_dict: Optional[dict[str, Any]] = None
        try:
            bs = await ReportService.run_bs(
                db,
                request("balance_sheet", fy_start, fy_end, entity_id),
                entity_id=entity_id,
            )
            bs_dict = bs.model_dump()
            bs_payload = payload("balance_sheet", bs, entity, generated_at)
            files[BALANCE_SHEET_PDF] = _render_report_pdf_safe(bs_payload)
        except ReportServiceError as exc:
            optional_omitted.append(BALANCE_SHEET_PDF)
            omitted_notes.append(
                f"{BALANCE_SHEET_PDF} omitted: cash-basis entity has no "
                f"balance sheet ({exc.message})"
            )

        ar_dict: Optional[dict[str, Any]] = None
        try:
            ar = await ReportService.run_ar_aging(
                db,
                request("aged_ar", fy_start, fy_end, entity_id),
                entity_id=entity_id,
            )
            ar_dict = ar.model_dump()
            ar_payload = payload("aged_ar", ar, entity, generated_at)
            files[AGED_RECEIVABLES_PDF] = _render_report_pdf_safe(ar_payload)
        except ReportServiceError as exc:
            optional_omitted.append(AGED_RECEIVABLES_PDF)
            omitted_notes.append(
                f"{AGED_RECEIVABLES_PDF} omitted: cash-basis entity has no "
                f"aged receivables report ({exc.message})"
            )

        ap_dict: Optional[dict[str, Any]] = None
        try:
            ap = await ReportService.run_ap_aging(
                db,
                request("aged_ap", fy_start, fy_end, entity_id),
                entity_id=entity_id,
            )
            ap_dict = ap.model_dump()
            ap_payload = payload("aged_ap", ap, entity, generated_at)
            files[AGED_PAYABLES_PDF] = _render_report_pdf_safe(ap_payload)
        except ReportServiceError as exc:
            optional_omitted.append(AGED_PAYABLES_PDF)
            omitted_notes.append(
                f"{AGED_PAYABLES_PDF} omitted: cash-basis entity has no "
                f"aged payables report ({exc.message})"
            )

        # ---- CSV exports (one query per export; same rows feed the XLSX) ----
        gl_header, gl_rows = await GeneralLedgerExportService.general_ledger_rows(
            db, entity_id, fy_start, fy_end
        )
        files[GENERAL_LEDGER_CSV] = rows_to_csv(
            gl_header, gl_rows, money_columns=(5, 6, 7)
        ).encode("utf-8")

        journal_header, journal_rows = (
            await GeneralLedgerExportService.journal_entries_rows(
                db, entity_id, fy_start, fy_end
            )
        )
        files[JOURNAL_ENTRIES_CSV] = rows_to_csv(
            journal_header, journal_rows, money_columns=(7, 8)
        ).encode("utf-8")

        coa_header, coa_rows = (
            await GeneralLedgerExportService.chart_of_accounts_rows(
                db, entity_id
            )
        )
        files[CHART_OF_ACCOUNTS_CSV] = rows_to_csv(
            coa_header, coa_rows
        ).encode("utf-8")

        contacts_header, contacts_rows = (
            await GeneralLedgerExportService.contacts_rows(db, entity_id)
        )
        files[CONTACTS_CSV] = rows_to_csv(
            contacts_header, contacts_rows
        ).encode("utf-8")

        bank_header, bank_rows = (
            await GeneralLedgerExportService.bank_reconciliation_rows(
                db, entity_id, fy_start, fy_end
            )
        )
        files[BANK_RECONCILIATION_CSV] = rows_to_csv(
            bank_header, bank_rows, money_columns=(4, 5)
        ).encode("utf-8")

        tax_header, tax_rows = (
            await GeneralLedgerExportService.tax_summary_rows(
                db, entity_id, fy_start, fy_end
            )
        )
        files[TAX_SUMMARY_CSV] = rows_to_csv(
            tax_header, tax_rows, money_columns=(2, 3)
        ).encode("utf-8")

        # ---- Closing journal ----
        closing_rows: list[list[Any]] = []
        closing_description = "No closing journal (zero activity close)"
        if close.closing_journal_id is not None:
            coalesced = func.coalesce(
                Transaction.effective_date, func.date(Transaction.recorded_at)
            )
            closing_stmt = (
                select(
                    coalesced,
                    Transaction.description,
                    Account.code,
                    Account.name,
                    Posting.debit_amount,
                    Posting.credit_amount,
                    Posting.description,
                )
                .select_from(Posting)
                .join(Transaction, Posting.transaction_id == Transaction.id)
                .join(Account, Posting.account_id == Account.id)
                .where(
                    Transaction.id == close.closing_journal_id,
                    Transaction.entity_id == entity_id,
                )
                .order_by(Account.code, Posting.id)
            )
            for (
                txn_date,
                journal_description,
                account_code,
                account_name,
                debit,
                credit,
                posting_description,
            ) in (await db.execute(closing_stmt)).all():
                if journal_description:
                    closing_description = journal_description
                closing_rows.append(
                    [
                        _iso(txn_date) if txn_date is not None else "",
                        account_code,
                        account_name,
                        int(debit),
                        int(credit),
                        posting_description or "",
                    ]
                )
            if closing_description == "No closing journal (zero activity close)":
                closing_description = (
                    "Year-end close "
                    f"{fy_start.isoformat()} to {fy_end.isoformat()}"
                )
        closing_html = render_closing_journal_html(
            entity_name=entity_name,
            start_date=fy_start,
            end_date=fy_end,
            journal_description=closing_description,
            journal_lines=closing_rows,
        )
        files[CLOSING_JOURNAL_PDF] = _render_invoice_pdf_safe(closing_html)

        closing_sheet_rows: list[list[Any]] = [
            ["Date", "Account code", "Account name", "Debit", "Credit", "Description"]
        ]
        if closing_rows:
            closing_sheet_rows.extend(closing_rows)
        else:
            closing_sheet_rows.append(
                ["No closing journal (zero activity close)"]
            )

        # ---- Closed fiscal years and filing period status ----
        closed_rows = (
            await db.execute(
                select(
                    FiscalYearClose.fiscal_year_start,
                    FiscalYearClose.fiscal_year_end,
                ).where(
                    FiscalYearClose.entity_id == entity_id,
                    FiscalYearClose.status == "closed",
                )
            )
        ).all()
        closed_ranges = [
            (row[0], row[1]) for row in closed_rows if row[0] and row[1]
        ]
        closed_ends = [row[1] for row in closed_rows if row[1] is not None]
        provisional = filing_accounts_status(
            filing_period.end_date, closed_ends
        )
        filing_start = filing_period.start_date
        filing_end = filing_period.end_date
        equal_to_accounting_year = (
            filing_start == fy_start and filing_end == fy_end
        )

        filing_tab_rows: list[list[Any]] = []
        if equal_to_accounting_year:
            filing_snapshot: dict[str, Any] = {
                "regime": filing_period.regime,
                "label": filing_period.label,
                "start_date": filing_start.isoformat(),
                "end_date": filing_end.isoformat(),
                "equal_to_accounting_year": True,
                "provisional": provisional,
                "missing_periods": [],
                "ct_apportionment": [],
            }
            filing_tab_rows = [
                ["Note", "Filing period equals the accounting year"],
                ["Regime", filing_period.regime],
                ["Label", filing_period.label],
                ["Start date", filing_start.isoformat()],
                ["End date", filing_end.isoformat()],
            ]
        else:
            missing = _missing_periods(
                filing_start, filing_end, closed_ranges
            )
            account_totals, pl_activity = await _filtered_pl_totals(
                db,
                entity_id,
                filing_start,
                filing_end,
                exclude_transaction_ids=artifact_ids,
            )

            revenue_total = 0
            direct_total = 0
            expense_total = 0
            pl_rows: list[list[Any]] = [
                ["Section", "Code", "Account", "Amount"]
            ]
            for _aid, (info, signed) in sorted(
                account_totals.items(), key=lambda kv: kv[1][0]["code"]
            ):
                if info["category"] == "Revenue":
                    amount = signed
                    revenue_total += amount
                    pl_rows.append(
                        ["Revenue", info["code"], info["name"], amount]
                    )
                elif info["category"] == "Expense":
                    amount = -signed
                    if info["type"] == "DirectCost":
                        direct_total += amount
                        section = "Direct Costs"
                    else:
                        expense_total += amount
                        section = "Expenses"
                    pl_rows.append(
                        [section, info["code"], info["name"], amount]
                    )
            gross_profit = revenue_total - direct_total
            net_profit = gross_profit - expense_total
            pl_rows.append(["", "", "Total revenue", revenue_total])
            pl_rows.append(["", "", "Total direct costs", direct_total])
            pl_rows.append(["", "", "Gross profit", gross_profit])
            pl_rows.append(["", "", "Total expenses", expense_total])
            pl_rows.append(["", "", "Net profit", net_profit])

            filing_tb = await ReportService.run_tb(
                db,
                request("trial_balance", filing_start, filing_end, entity_id),
                entity_id=entity_id,
            )
            filing_tb_dict = filing_tb.model_dump()
            filing_tb_rows = trial_balance_sheet_rows(filing_tb_dict)

            filing_bs_rows: Optional[list[list[Any]]] = None
            try:
                filing_bs = await ReportService.run_bs(
                    db,
                    request("balance_sheet", filing_start, filing_end, entity_id),
                    entity_id=entity_id,
                )
                filing_bs_rows = balance_sheet_sheet_rows(
                    filing_bs.model_dump()
                )
            except ReportServiceError as exc:
                omitted_notes.append(
                    "Filing-period balance sheet unavailable: " + exc.message
                )

            ct_rows = ct_apportionment(
                filing_period.regime,
                filing_start,
                filing_end,
                pl_activity,
            )
            filing_snapshot = {
                "regime": filing_period.regime,
                "label": filing_period.label,
                "start_date": filing_start.isoformat(),
                "end_date": filing_end.isoformat(),
                "equal_to_accounting_year": False,
                "provisional": provisional,
                "missing_periods": missing,
                "ct_apportionment": ct_rows,
            }
            filing_tab_rows = [
                ["Filing period", filing_period.label],
                ["Regime", filing_period.regime],
                ["Start date", filing_start.isoformat()],
                ["End date", filing_end.isoformat()],
                ["Equal to accounting year", "false"],
                ["Provisional", "true" if provisional else "false"],
                [],
                ["Trial Balance"],
                *filing_tb_rows,
                [],
                ["Profit and Loss (excluding closing/reversal journals)"],
                *pl_rows,
                [],
                ["Balance Sheet"],
                *(
                    filing_bs_rows
                    if filing_bs_rows is not None
                    else [["Balance sheet not available"]]
                ),
            ]
            if ct_rows:
                filing_tab_rows.extend(
                    [
                        [],
                        ["CT Apportionment"],
                        ["Start", "End", "Profit"],
                        *[
                            [
                                split["start"],
                                split["end"],
                                int(split["profit_minor"]),
                            ]
                            for split in ct_rows
                        ],
                    ]
                )
            filing_html = render_filing_period_html(
                entity_name=entity_name,
                label=filing_period.label,
                regime=filing_period.regime,
                start_date=filing_start.isoformat(),
                end_date=filing_end.isoformat(),
                provisional=provisional,
                tb_rows=filing_tb_rows,
                pl_rows=pl_rows,
                bs_rows=filing_bs_rows,
                ct_apportionment_rows=ct_rows,
                missing_periods=missing,
            )
            files[FILING_PERIOD_ACCOUNTS_PDF] = _render_invoice_pdf_safe(
                filing_html
            )

        # ---- Prior-year comparative reports ----
        prior_sheets: dict[str, list[list[Any]]] = {}
        if prior is not None:
            prior_tb = await ReportService.run_tb(
                db,
                request(
                    "trial_balance",
                    prior.fiscal_year_start,
                    prior.fiscal_year_end,
                    entity_id,
                ),
                entity_id=entity_id,
            )
            prior_sheets["Prior Year Trial Balance"] = (
                trial_balance_sheet_rows(prior_tb.model_dump())
            )
            try:
                prior_bs = await ReportService.run_bs(
                    db,
                    request(
                        "balance_sheet",
                        prior.fiscal_year_start,
                        prior.fiscal_year_end,
                        entity_id,
                    ),
                    entity_id=entity_id,
                )
                prior_sheets["Prior Year Balance Sheet"] = (
                    balance_sheet_sheet_rows(prior_bs.model_dump())
                )
            except ReportServiceError as exc:
                prior_sheets["Prior Year Balance Sheet"] = [
                    ["Prior-year balance sheet unavailable: " + exc.message]
                ]

        # ---- Working papers XLSX ----
        sheets: dict[str, list[list[Any]]] = {
            "Trial Balance": trial_balance_sheet_rows(tb_dict),
            "Profit and Loss": profit_and_loss_sheet_rows(pl_dict),
            "Balance Sheet": (
                balance_sheet_sheet_rows(bs_dict)
                if bs_dict is not None
                else [["Balance sheet not available for this entity's basis"]]
            ),
            "General Ledger": [gl_header, *gl_rows],
            "Journals": [journal_header, *journal_rows],
            "Chart of Accounts": [coa_header, *coa_rows],
            "Contacts": [contacts_header, *contacts_rows],
            "Aged Receivables": (
                aged_sheet_rows(ar_dict, "aged_ar")
                if ar_dict is not None
                else [["Aged receivables not available for this entity's basis"]]
            ),
            "Aged Payables": (
                aged_sheet_rows(ap_dict, "aged_ap")
                if ap_dict is not None
                else [["Aged payables not available for this entity's basis"]]
            ),
            "Bank Reconciliation": [bank_header, *bank_rows],
            "Tax Summary": [tax_header, *tax_rows],
            "Closing Journal": closing_sheet_rows,
            "Filing Period Accounts": filing_tab_rows,
        }
        sheets.update(prior_sheets)
        files[WORKING_PAPERS_XLSX] = build_working_papers_xlsx(sheets)

        # ---- README ----
        included = [README_FILE, *sorted(files.keys()), MANIFEST_FILE, PACK_ZIP_FILE]
        readme = build_readme(
            entity_name=entity_name,
            start_date=fy_start,
            end_date=fy_end,
            pack_version=int(getattr(close, "pack_version", None) or PACK_VERSION),
            generated_at=generated_at,
            filing_snapshot=filing_snapshot,
            prior_snapshot=prior_snapshot,
            included_files=included,
            optional_files_omitted=optional_omitted,
            omitted_notes=omitted_notes,
        )
        files[README_FILE] = readme.encode("utf-8")
        ordered_files = {name: files[name] for name in sorted(files)}

        # ---- Manifest, ZIP, persistence ----
        manifest = build_manifest(
            close,
            entity,
            ordered_files,
            filing_snapshot,
            prior_snapshot,
            generated_at,
            optional_files_omitted=optional_omitted,
        )
        manifest_content = manifest_bytes(manifest)
        zip_content = build_zip(
            f"{_slug(entity_name)}-{fy_end.isoformat()}",
            {**ordered_files, MANIFEST_FILE: manifest_content},
        )
        all_files: dict[str, bytes] = dict(ordered_files)
        all_files[MANIFEST_FILE] = manifest_content
        all_files[PACK_ZIP_FILE] = zip_content

        created: list[YearEndPackFile] = []
        for filename in sorted(all_files):
            data = all_files[filename]
            row = YearEndPackFile(
                id=uuid.uuid4(),
                close_id=close.id,
                filename=filename,
                content_type=content_type_for(filename),
                bytes=len(data),
                sha256=sha256_hex(data),
                content=data,
                object_key=None,
            )
            db.add(row)
            created.append(row)
        close.pack_manifest = manifest
        await db.flush()
        return created

    # ------------------------------------------------------------------
    # Read services
    # ------------------------------------------------------------------

    @staticmethod
    async def list_pack_files(
        db: AsyncSession, close_id: uuid.UUID
    ) -> list[YearEndPackFile]:
        close = await db.get(FiscalYearClose, close_id)
        if close is None:
            raise YearEndNotFoundError(
                f"fiscal year close {close_id} not found"
            )
        stmt = (
            select(YearEndPackFile)
            .where(YearEndPackFile.close_id == close_id)
            .order_by(YearEndPackFile.filename)
        )
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def get_pack_file(
        db: AsyncSession, close_id: uuid.UUID, filename: str
    ) -> YearEndPackFile:
        close = await db.get(FiscalYearClose, close_id)
        if close is None:
            raise YearEndNotFoundError(
                f"fiscal year close {close_id} not found"
            )
        stmt = (
            select(YearEndPackFile)
            .where(
                YearEndPackFile.close_id == close_id,
                YearEndPackFile.filename == filename,
            )
            .limit(1)
        )
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is None:
            raise YearEndNotFoundError(
                f"pack file {filename!r} not found for close {close_id}"
            )
        return row

    @staticmethod
    async def get_pack_zip(
        db: AsyncSession, close_id: uuid.UUID
    ) -> YearEndPackFile:
        return await YearEndPackService.get_pack_file(
            db, close_id, PACK_ZIP_FILE
        )

    @staticmethod
    async def get_pack_metadata(
        db: AsyncSession, close_id: uuid.UUID
    ) -> dict[str, Any]:
        close = await db.get(FiscalYearClose, close_id)
        if close is None:
            raise YearEndNotFoundError(
                f"fiscal year close {close_id} not found"
            )
        files = await YearEndPackService.list_pack_files(db, close_id)
        return {
            "close_id": str(close.id),
            "entity_id": str(close.entity_id),
            "period": f"year ending {close.fiscal_year_end.isoformat()}",
            "start_date": close.fiscal_year_start.isoformat(),
            "end_date": close.fiscal_year_end.isoformat(),
            "pack_version": close.pack_version,
            "superseded": close.pack_superseded_at is not None,
            "superseded_at": (
                close.pack_superseded_at.isoformat()
                if close.pack_superseded_at is not None
                else None
            ),
            "manifest": close.pack_manifest,
            "files": [
                {
                    "filename": row.filename,
                    "content_type": row.content_type,
                    "bytes": row.bytes,
                    "sha256": row.sha256,
                }
                for row in files
            ],
        }
