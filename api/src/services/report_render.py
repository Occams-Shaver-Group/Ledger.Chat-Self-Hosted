"""Render the report payload as a printable document (D5).

One payload, three documents: CSV, an HTML page, and a PDF produced by the
**existing** invoice renderer.  The figures are the ones ``ReportService``
already computed — this module only formats them.  Nothing here queries the
ledger or re-derives a subtotal: a printed statement that disagreed with the
JSON it came from would be worse than no statement.

The five report shapes each have their own template under
``src/templates/reports/``:

    profit_and_loss   revenue -> direct costs -> gross profit -> expenses -> net
    balance_sheet     assets -> liabilities -> equity -> the balance check
    trial_balance     code, account, debit, credit -> totals -> balanced
    aged_ar / aged_ap buckets -> outstanding lines -> total

**Multi-currency is per asset.**  When the payload carries an ``assets`` list
(one section per asset), each asset is rendered as its own statement under its
own currency, and no grand total is ever printed across assets.  A single
asset's document is the same statement it always was.

Jinja is configured with ``select_autoescape(["html"])``: company names,
account names and references are stored text from the book and a PDF is handed
back to whoever asked for it, so a hostile name must print as text, never as
markup.  PDF bytes come from :func:`src.services.invoice_service.render_pdf_bytes`
exactly once — the same SEC-F4 path invoices use, with the external-resource
fetcher refused.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.services.formatting import format_pence

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

_SHAPE_TEMPLATES = {
    "profit_and_loss": "reports/profit_and_loss.html",
    "balance_sheet": "reports/balance_sheet.html",
    "trial_balance": "reports/trial_balance.html",
    "aged_ar": "reports/aged_ar.html",
    "aged_ap": "reports/aged_ap.html",
}

_TITLES = {
    "profit_and_loss": "Profit & Loss",
    "balance_sheet": "Balance Sheet",
    "trial_balance": "Trial Balance",
    "aged_ar": "Aged Receivables",
    "aged_ap": "Aged Payables",
}

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


# ---------------------------------------------------------------------------
# formatting primitives
# ---------------------------------------------------------------------------


def _long_date(value: Any) -> str:
    """``2026-10-01`` -> ``1 October 2026``; anything else passes through."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value[:10])
        except ValueError:
            return value
    if isinstance(value, date):
        return f"{value.day} {_MONTHS[value.month - 1]} {value.year}"
    return str(value)


def _long_datetime(value: Any) -> str:
    """A generated-at stamp in the same UK presentation as the dates."""
    if value is None:
        value = datetime.now(UTC)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return f"{_long_date(value.date())} {value:%H:%M} UTC"
    return _long_date(value)


def _decimal(pence: Any) -> str:
    """Integer pence as a plain decimal string (``790000`` -> ``"7900.00"``).

    CSV amounts are strings, never floats: the exact integer is split with
    ``divmod`` so a large total cannot lose a penny to binary rounding.
    """
    if pence is None or pence == "":
        return ""
    try:
        amount = int(pence)
    except (TypeError, ValueError):
        return str(pence)
    sign = "-" if amount < 0 else ""
    whole, fraction = divmod(abs(amount), 100)
    return f"{sign}{whole}.{fraction:02d}"


def _money(value: Any, currency: str = "GBP") -> str:
    """Display money for the HTML page (symbol included)."""
    if value is None or value == "":
        return ""
    try:
        return format_pence(int(value), currency)
    except (TypeError, ValueError):
        return str(value)


def _has_amount(value: Any) -> bool:
    return value is not None and value != ""


# ---------------------------------------------------------------------------
# shape helpers
# ---------------------------------------------------------------------------


def _currency_code(value: Any, fallback: str = "GBP") -> str:
    if isinstance(value, str) and value.strip():
        return value.strip().upper()
    return fallback


def _period(report: dict[str, Any]) -> str:
    start = report.get("start_date")
    end = report.get("end_date")
    if start is not None or end is not None:
        return f"{_long_date(start)} to {_long_date(end)}"
    as_of = report.get("as_of_date")
    if as_of is not None:
        return f"As at {_long_date(as_of)}"
    return "Period not specified"


def _basis(report: dict[str, Any], payload: dict[str, Any]) -> str | None:
    basis = report.get("basis") or payload.get("basis")
    if not isinstance(basis, str) or not basis.strip():
        return None
    return basis.strip().replace("_", " ").capitalize()


def _shape_sections(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Return one entry per asset, each carrying its report and currency.

    The payload produced by ``ReportService`` has a single ``report`` and no
    asset dimension.  A caller (or a future per-asset service) may instead
    carry ``assets`` — a list of ``{"asset": "GBP", "report": {...}}`` (or a
    list of shape reports each with its own ``currency``).  They are rendered
    as separate statements; nothing is summed across them.
    """
    report = payload.get("report")
    if not isinstance(report, dict):
        report = {}
    default_currency = _currency_code(
        payload.get("currency") or report.get("currency")
    )

    raw_assets = payload.get("assets")
    if not isinstance(raw_assets, (list, dict)) or not raw_assets:
        raw_assets = report.get("assets")
    if isinstance(raw_assets, dict):
        raw_assets = [
            ({"asset": key, **value} if isinstance(value, dict) else {"asset": key})
            for key, value in raw_assets.items()
        ]

    if isinstance(raw_assets, list) and raw_assets:
        sections: list[dict[str, Any]] = []
        for index, item in enumerate(raw_assets):
            if not isinstance(item, dict):
                continue
            inner = item.get("report")
            if isinstance(inner, dict):
                shape = dict(inner)
            else:
                shape = {
                    key: value
                    for key, value in item.items()
                    if key not in {"asset", "currency", "report"}
                }
            # Dates, basis and the stamp belong to the whole run; an asset
            # section normally omits them.
            for shared in (
                "start_date",
                "end_date",
                "as_of_date",
                "basis",
                "framework",
                "generated_at",
                "report_type",
            ):
                if shape.get(shared) is None and report.get(shared) is not None:
                    shape[shared] = report.get(shared)
            label = item.get("asset") or item.get("currency") or shape.get("currency")
            currency = _currency_code(
                item.get("currency") or label or default_currency,
                fallback=default_currency,
            )
            sections.append(
                {
                    "label": str(label) if label else f"Asset {index + 1}",
                    "currency": currency,
                    "report": shape,
                }
            )
        if sections:
            return sections

    return [{"label": None, "currency": default_currency, "report": report}]


def _context(payload: dict[str, Any]) -> dict[str, Any]:
    report = payload.get("report")
    if not isinstance(report, dict):
        report = {}
    report_type = str(
        payload.get("report_type") or report.get("report_type") or "report"
    )
    sections = _shape_sections(payload)
    first = sections[0]["report"]

    entity_block = payload.get("entity")
    if isinstance(entity_block, dict):
        entity_name = (
            payload.get("entity_name")
            or report.get("entity_name")
            or entity_block.get("name")
        )
    else:
        entity_name = payload.get("entity_name") or report.get("entity_name")
    entity_name = entity_name or "Entity not specified"

    if len(sections) > 1:
        currency = ", ".join(section["currency"] for section in sections)
        currency += " (per asset)"
    else:
        currency = sections[0]["currency"]

    period_source = report if _period(report) != "Period not specified" else first
    generated_at = (
        payload.get("generated_at")
        or report.get("generated_at")
        or first.get("generated_at")
        or datetime.now(UTC)
    )

    return {
        "report_type": report_type,
        "title": _TITLES.get(report_type, report_type.replace("_", " ").title()),
        "entity_name": entity_name,
        "period": _period(period_source),
        "basis": _basis(report, payload) or _basis(first, payload),
        "currency": currency,
        "generated_at": _long_datetime(generated_at),
        "sections": sections,
    }


# ---------------------------------------------------------------------------
# HTML / PDF
# ---------------------------------------------------------------------------

_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)
_ENV.filters["money"] = _money
_ENV.filters["long_date"] = _long_date


def render_report_html(payload: dict[str, Any]) -> str:
    """The printable HTML page for a report payload."""
    context = _context(payload)
    template_name = _SHAPE_TEMPLATES.get(context["report_type"])
    if template_name is None:
        raise ValueError(
            f"no printable template for report type {context['report_type']!r}"
        )
    return _ENV.get_template(template_name).render(**context)


def render_report_pdf(payload: dict[str, Any]) -> bytes:
    """Render the printable HTML to PDF through the invoice renderer.

    There is deliberately no second HTML→PDF path: ``render_pdf_bytes`` is
    the invoice service's SEC-F4 seam (autoescape plus a refused external
    resource fetcher).  It is called exactly once, with this page.
    """
    html = render_report_html(payload)
    from src.services import invoice_service

    return invoice_service.render_pdf_bytes(html)


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def _write_meta(
    writer: Any,
    context: dict[str, Any],
) -> None:
    writer.writerow(["Entity", context["entity_name"]])
    writer.writerow(["Report", context["title"]])
    writer.writerow(["Period", context["period"]])
    if context["basis"]:
        writer.writerow(["Basis", context["basis"]])
    writer.writerow(["Currency", context["currency"]])
    writer.writerow(["Generated at", context["generated_at"]])
    writer.writerow([])


def _account_rows(section: dict[str, Any], balance_key: str) -> Iterator[list[Any]]:
    for account in section.get("accounts") or []:
        amount = account.get(balance_key)
        if amount is None:
            amount = account.get("balance", account.get("amount"))
        yield [
            account.get("account_code") or "",
            account.get("account_name") or account.get("name") or "",
            _decimal(amount),
        ]


def _section_name(section: dict[str, Any], fallback: str) -> str:
    name = section.get("section_name") if isinstance(section, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return fallback


def _csv_pl(writer: Any, sections: list[dict[str, Any]]) -> None:
    writer.writerow(["Section", "Code", "Account", "Amount"])
    for section in sections:
        if section["label"]:
            writer.writerow(["Asset", section["label"], "", ""])
        report = section["report"]
        for key, fallback in (
            ("revenue", "Revenue"),
            ("direct_costs", "Direct Costs"),
            ("expenses", "Expenses"),
        ):
            data = report.get(key)
            if not isinstance(data, dict):
                continue
            heading = _section_name(data, fallback)
            for code, name, amount in _account_rows(data, "amount"):
                writer.writerow([heading, code, name, amount])
            subtotal = data.get("subtotal")
            if subtotal is None:
                subtotal = data.get("total")
            if _has_amount(subtotal):
                writer.writerow(
                    [heading, "", f"Total {heading.lower()}", _decimal(subtotal)]
                )
        if _has_amount(report.get("gross_profit")):
            writer.writerow(
                [
                    "",
                    "",
                    report.get("gross_profit_label") or "Gross profit",
                    _decimal(report.get("gross_profit")),
                ]
            )
        if _has_amount(report.get("net_profit")):
            writer.writerow(
                [
                    "",
                    "",
                    report.get("net_profit_label") or "Net profit",
                    _decimal(report.get("net_profit")),
                ]
            )
        bridge = report.get("cash_basis")
        if isinstance(bridge, dict):
            writer.writerow([])
            writer.writerow(
                [str(bridge.get("label") or "Cash basis"), "", "", ""]
            )
            for label, part in (
                ("Accrual net profit", bridge.get("accrual")),
                ("Cash adjustment", bridge.get("adjustment")),
                ("Cash net profit", bridge.get("cash")),
            ):
                writer.writerow(
                    [
                        "Cash basis",
                        "",
                        label,
                        _decimal((part or {}).get("net_profit")),
                    ]
                )


def _csv_bs(writer: Any, sections: list[dict[str, Any]]) -> None:
    writer.writerow(["Section", "Code", "Account", "Balance"])
    for section in sections:
        if section["label"]:
            writer.writerow(["Asset", section["label"], "", ""])
        report = section["report"]
        for key, fallback in (
            ("current_assets", "Current Assets"),
            ("fixed_assets", "Fixed Assets"),
            ("current_liabilities", "Current Liabilities"),
            ("long_term_liabilities", "Long-term Liabilities"),
            ("equity", "Equity"),
        ):
            data = report.get(key)
            if not isinstance(data, dict):
                continue
            heading = _section_name(data, fallback)
            for code, name, amount in _account_rows(data, "balance"):
                writer.writerow([heading, code, name, amount])
            subtotal = data.get("subtotal")
            if subtotal is None:
                subtotal = data.get("total")
            if _has_amount(subtotal):
                writer.writerow(
                    [heading, "", f"Total {heading.lower()}", _decimal(subtotal)]
                )
        for key, label in (
            ("total_assets", "Total assets"),
            ("total_liabilities", "Total liabilities"),
            (
                "total_liabilities_and_equity",
                "Total liabilities and equity",
            ),
        ):
            if _has_amount(report.get(key)):
                writer.writerow(["", "", label, _decimal(report.get(key))])
        if report.get("balanced") is not None:
            writer.writerow(["", "", "Balanced", str(bool(report.get("balanced")))])


def _csv_tb(writer: Any, sections: list[dict[str, Any]]) -> None:
    writer.writerow(["Code", "Account", "Debit", "Credit"])
    for section in sections:
        if section["label"]:
            writer.writerow(["Asset", section["label"], "", ""])
        report = section["report"]
        for account in report.get("accounts") or []:
            writer.writerow(
                [
                    account.get("account_code") or "",
                    account.get("account_name") or "",
                    _decimal(account.get("debit_amount")) if account.get("debit_amount") else "",
                    _decimal(account.get("credit_amount")) if account.get("credit_amount") else "",
                ]
            )
        writer.writerow(
            [
                "",
                "Totals",
                _decimal(report.get("total_debits")),
                _decimal(report.get("total_credits")),
            ]
        )
        if report.get("balanced") is not None:
            writer.writerow(
                ["", "Balanced", str(bool(report.get("balanced"))), ""]
            )


def _csv_aging(
    writer: Any,
    sections: list[dict[str, Any]],
    report_type: str,
) -> None:
    writer.writerow(["Bucket", "Invoices", "Amount"])
    for section in sections:
        if section["label"]:
            writer.writerow(["Asset", section["label"], ""])
        report = section["report"]
        for bucket in report.get("buckets") or []:
            writer.writerow(
                [
                    bucket.get("bucket") or "",
                    bucket.get("count") or 0,
                    _decimal(bucket.get("total")),
                ]
            )
        writer.writerow(["Total", "", _decimal(report.get("total_outstanding"))])

    payable = report_type == "aged_ap"
    writer.writerow([])
    if payable:
        writer.writerow(["Bill", "Supplier", "Bill date", "Days", "Outstanding"])
    else:
        writer.writerow(["Invoice", "Customer", "Due", "Days", "Outstanding"])
    for section in sections:
        for line in section["report"].get("lines") or []:
            reference = (
                line.get("invoice_reference")
                or line.get("bill_reference")
                or line.get("transaction_reference")
                or line.get("invoice_id")
                or line.get("transaction_id")
                or ""
            )
            contact = line.get("contact_name") or line.get("account_name") or ""
            when = line.get("due_date") or line.get("effective_date") or ""
            writer.writerow(
                [
                    reference,
                    contact,
                    _long_date(when),
                    line.get("days_overdue") or 0,
                    _decimal(line.get("outstanding")),
                ]
            )


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CSV_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def _csv_cell(value: Any) -> Any:
    """Neutralise a spreadsheet formula without turning numbers into text.

    Account names and references are stored text. Excel treats a cell
    starting ``=``, ``+``, ``-`` or ``@`` as a formula, so a hostile account
    name must not execute when the CSV is opened. Plain numeric strings — the
    output of :func:`_decimal` — are left alone.
    """
    if (
        isinstance(value, str)
        and value.startswith(_CSV_FORMULA_PREFIXES)
        and not _CSV_NUMBER.fullmatch(value)
    ):
        return "'" + value
    return value


class _CsvWriter:
    """A ``csv.writer`` that sanitises every cell it writes."""

    def __init__(self, writer: Any) -> None:
        self._writer = writer

    def writerow(self, row: Any) -> None:
        self._writer.writerow([_csv_cell(cell) for cell in row])


def render_report_csv(payload: dict[str, Any]) -> str:
    """The same statement as CSV: same rows, same totals, decimal strings."""
    context = _context(payload)
    report_type = context["report_type"]
    buffer = io.StringIO()
    writer = _CsvWriter(csv.writer(buffer, lineterminator="\n"))
    _write_meta(writer, context)

    sections = context["sections"]
    if report_type == "profit_and_loss":
        _csv_pl(writer, sections)
    elif report_type == "balance_sheet":
        _csv_bs(writer, sections)
    elif report_type == "trial_balance":
        _csv_tb(writer, sections)
    elif report_type in ("aged_ar", "aged_ap"):
        _csv_aging(writer, sections, report_type)
    else:
        raise ValueError(f"no CSV shape for report type {report_type!r}")

    return buffer.getvalue()


# ---------------------------------------------------------------------------
# filenames
# ---------------------------------------------------------------------------


def report_filename(payload: dict[str, Any], extension: str) -> str:
    """``profit_and_loss-2026-10-01-to-2026-10-31.csv``.

    The report type and period are both in the name: a folder of downloads
    should not need opening to know which statement is which.
    """
    report = payload.get("report")
    if not isinstance(report, dict):
        report = {}
    report_type = str(
        payload.get("report_type") or report.get("report_type") or "report"
    ).strip().lower()
    report_type = re.sub(r"[^a-z0-9_]+", "_", report_type).strip("_") or "report"

    start = report.get("start_date")
    end = report.get("end_date")
    as_of = report.get("as_of_date")
    if start is not None and end is not None:
        period = f"{_iso_day(start)}-to-{_iso_day(end)}"
    elif as_of is not None:
        period = f"as-of-{_iso_day(as_of)}"
    else:
        period = "undated"

    extension = re.sub(r"[^a-z0-9]+", "", str(extension).lower()) or "txt"
    return f"{report_type}-{period}.{extension}"


def _iso_day(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return text[:10] if len(text) >= 10 else text
