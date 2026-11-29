"""Render a report as a financial statement, for email.

The first version walked the payload generically and printed whatever it
found — `Section Name: Revenue` under a heading REVENUE, an ACCOUNTS
sub-heading, a Previous Amount column of dashes. It was the data, laid out;
it was not a P&L.

Financial statements have accepted shapes, so this module renders each one in
its own shape:

    Profit & Loss      revenue → cost of sales → gross profit → expenses → net
    Balance Sheet      assets → liabilities → equity → the balance check
    Trial Balance      code, account, debit, credit → totals → balanced
    Aged AR / AP       buckets summary → the outstanding lines → total

UK presentation: dates as `1 October 2026`, amounts as `7,900.00` under a
symbol column, totals on their own line under a rule, negatives in brackets.
An unknown report type still falls back to the generic walker, so a sixth
report degrades to "readable", not to "broken".

**Currency (F63-5): the module-context mechanism, not parameter threading.**
``render_text`` and ``render_html`` set the module-level ``_CURRENCY`` from
``payload["currency"]`` before any row is built, and ``_amount`` /
``_html_money`` / the HTML column headers read it. Chosen because the
renderer is one synchronous pass over a payload: threading a currency
argument through ~40 ``_row``/``_section``/``_total_row`` call sites would
add a parameter that can only ever have one value per render, and a missed
call site would silently print pounds. A payload without ``currency`` is
GBP, exactly as before, and GBP keeps the bracket convention the existing
statements use; any other currency prints its own sign and symbol
(``-$5.00``, never ``$-5.00``).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable, Optional

from src.services.currency import currency_for, symbol_for
from src.services.formatting import format_pence

_AMOUNT_WIDTH = 12
_CODE_WIDTH = 6

#: The currency the current render is printing. Set by ``render_text`` /
#: ``render_html`` from the payload; GBP until then (the legacy book).
_CURRENCY = "GBP"


# ---------------------------------------------------------------------------
# primitives
# ---------------------------------------------------------------------------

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


def _long_date(value: Any) -> str:
    """`2026-10-01` → `1 October 2026`; anything else passes through."""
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


def _set_currency(payload: dict[str, Any]) -> None:
    """Point the module context at this payload's currency (default GBP)."""
    global _CURRENCY
    code = payload.get("currency")
    _CURRENCY = code if isinstance(code, str) and code.strip() else "GBP"


def _amount(pence: Optional[int]) -> str:
    """A money cell in the render's currency.

    **GBP is the legacy statement, byte for byte:** the cell carries the
    number only (the column heading carries the symbol), negatives in
    brackets as accountants read them. **Any other currency names itself in
    the cell** — the bare-number convention was built for a pounds column,
    and a USD email that printed ``7,900.00`` with no marker would be no
    better than the old ``£``. Its sign comes before the symbol, so a credit
    reads ``-$5.00`` and never ``$-5.00``.
    """
    if pence is None:
        return ""
    legacy_gbp = currency_for(_CURRENCY).code == "GBP"
    money = format_pence(abs(pence), _CURRENCY)
    symbol = symbol_for(_CURRENCY)
    inner = money[len(symbol):] if money.startswith(symbol) else money
    if pence < 0:
        if legacy_gbp:
            return f"({inner})"
        return f"-{money}"
    return inner if legacy_gbp else money


def _money_symbol() -> str:
    """The column-header symbol for the render's currency."""
    return symbol_for(_CURRENCY)


def _rule(width: int = 58) -> str:
    return "\u2500" * width


_LABEL_WIDTH = 46


def _row(left: str, amount: Optional[int], *, width: int = _AMOUNT_WIDTH) -> str:
    """A fixed-width row: the amount column must line up down the page."""
    return f"{left[: _LABEL_WIDTH]:<{_LABEL_WIDTH}}{_amount(amount):>{width}}"


def _total_row(label: str, amount: Optional[int], width: int = _AMOUNT_WIDTH) -> list[str]:
    return [_rule(), _row(label, amount, width=width)]


def _code(account: dict[str, Any]) -> str:
    """A display code, or "" for the synthetic equity lines.

    `retained_earnings_brought_forward` is an account CODE in the payload and
    a sentence in a statement; printing it ran into the account name.
    """
    code = str(account.get("account_code") or "").strip()
    return code if len(code) <= 8 else ""


def _account_lines(
    accounts: Iterable[dict[str, Any]], *, balance_key: str = "amount"
) -> list[str]:
    lines = []
    for account in accounts or []:
        code = _code(account)
        name = str(account.get("account_name") or account.get("name") or "").strip()
        amount = account.get(balance_key)
        if amount is None:
            amount = account.get("balance", account.get("amount"))
        label = f"  {code:<{_CODE_WIDTH}}{name}"
        lines.append(_row(label[:58], amount))
    return lines


def _section(title: str, section: dict[str, Any], *, balance_key: str = "amount") -> list[str]:
    """A statement section: its account rows, a rule and its subtotal."""
    if not section:
        return []
    accounts = section.get("accounts") or []
    subtotal = section.get("subtotal")
    if subtotal is None:
        subtotal = section.get("total")
    if not accounts and not subtotal:
        return []
    out = ["", title]
    out.extend(_account_lines(accounts, balance_key=balance_key))
    out.extend(_total_row(f"Total {title.lower()}", subtotal))
    return out


def _label(section: Any, fallback: str) -> str:
    """The payload's own name for a statement line, else the legacy wording.

    The service writes ``section_name`` on every section and
    ``gross_profit_label`` / ``net_profit_label`` on the totals (F63-6 A), so
    a uk-gaap email says Turnover and Net Profit, an IFRS one says Profit for
    the Period, and a us-gaap one says Net Income. A payload that predates
    the labels still renders words, never a blank.
    """
    if isinstance(section, dict):
        name = section.get("section_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if isinstance(section, str) and section.strip():
        return section.strip()
    return fallback


def _comparison_on(payload: dict[str, Any]) -> bool:
    report = payload.get("report") or {}
    return bool(report.get("comparison"))


# ---------------------------------------------------------------------------
# statements
# ---------------------------------------------------------------------------

def _pl_text(payload: dict[str, Any]) -> list[str]:
    report = payload.get("report") or {}
    start = _long_date(report.get("start_date", ""))
    end = _long_date(report.get("end_date", ""))
    lines = ["Profit & Loss", f"{start} to {end}", _rule()]

    revenue = report.get("revenue")
    direct_costs = report.get("direct_costs")
    expenses = report.get("expenses")
    lines.extend(_section(_label(revenue, "Revenue"), revenue))
    lines.extend(_section(_label(direct_costs, "Cost of sales"), direct_costs))
    if report.get("gross_profit") is not None:
        lines.append(_rule())
        lines.append(
            _row(
                _label(report.get("gross_profit_label"), "Gross profit"),
                report.get("gross_profit"),
            )
        )

    lines.extend(_section(_label(expenses, "Expenses"), expenses))
    if report.get("net_profit") is not None:
        lines.append(_rule())
        lines.append(
            _row(
                _label(report.get("net_profit_label"), "Net profit"),
                report.get("net_profit"),
            )
        )

    if _comparison_on(payload):
        lines.append("")
        lines.append(
            "Comparison: prior-period figures are in the attached report."
        )
    lines.extend(_cash_basis_text(report))
    return lines


def _cash_basis_text(report: dict[str, Any]) -> list[str]:
    """The basis line and the accrual-to-cash bridge (F64-1 C4).

    A cash P&L is a *timing* view, and an emailed statement a reader cannot
    reconcile is worse than no statement — so the bridge travels with it.
    """
    if report.get("basis") != "cash":
        return []
    bridge = report.get("cash_basis")
    if not isinstance(bridge, dict):
        return []
    accrual = bridge.get("accrual") or {}
    adjustment = bridge.get("adjustment") or {}
    cash = bridge.get("cash") or {}
    lines = [
        _rule(),
        str(bridge.get("label") or "Cash basis — settlement view"),
    ]
    if accrual.get("net_profit") is not None:
        lines.append(_row("Accrual net profit", accrual.get("net_profit")))
        lines.append(_row("Cash adjustment", adjustment.get("net_profit")))
        lines.append(_row("Cash net profit", cash.get("net_profit")))
    if bridge.get("complete") is False:
        lines.append(
            "INCOMPLETE: some rows could not be classified — see the report payload."
        )
    return lines


def _bs_text(payload: dict[str, Any]) -> list[str]:
    report = payload.get("report") or {}
    lines = [
        "Balance Sheet",
        f"As at {_long_date(report.get('as_of_date', ''))}",
        _rule(),
    ]
    lines.extend(
        _section("Current assets", report.get("current_assets"), balance_key="balance")
    )
    lines.extend(
        _section("Fixed assets", report.get("fixed_assets"), balance_key="balance")
    )
    if report.get("total_assets") is not None:
        lines.append(_rule())
        lines.append(_row("Total assets", report.get("total_assets")))

    lines.extend(
        _section(
            "Current liabilities",
            report.get("current_liabilities"),
            balance_key="balance",
        )
    )
    lines.extend(
        _section(
            "Long-term liabilities",
            report.get("long_term_liabilities"),
            balance_key="balance",
        )
    )
    if report.get("total_liabilities") is not None:
        lines.append(_rule())
        lines.append(_row("Total liabilities", report.get("total_liabilities")))

    lines.extend(_section("Equity", report.get("equity"), balance_key="balance"))
    # The section subtotal already reads "Total equity"; a second line with
    # the same label adds nothing.

    total_le = report.get("total_liabilities_and_equity")
    if total_le is not None:
        lines.append(_rule())
        lines.append(_row("Total liabilities and equity", total_le))
        lines.append(_rule())
        assets = report.get("total_assets")
        if assets is not None:
            lines.append(
                "Balanced: yes"
                if assets == total_le
                else f"OUT OF BALANCE by {_amount(assets - total_le)}"
            )
    return lines


def _tb_text(payload: dict[str, Any]) -> list[str]:
    report = payload.get("report") or {}
    start = _long_date(report.get("start_date", ""))
    end = _long_date(report.get("end_date", ""))
    lines = ["Trial Balance", f"{start} to {end}", _rule()]

    header = f"  {'Code':<6}{'Account':<30}{'Debit':>11}{'Credit':>12}"
    lines.append(header)
    lines.append("  " + "-" * (len(header) - 2))
    for account in report.get("accounts") or []:
        code = str(account.get("account_code") or "")
        name = str(account.get("account_name") or "")[:28]
        debit = account.get("debit_amount") or 0
        credit = account.get("credit_amount") or 0
        lines.append(
            f"  {code:<6}{name:<30}"
            f"{_amount(debit) if debit else '':>11}"
            f"{_amount(credit) if credit else '':>12}"
        )
    lines.append("  " + "-" * (len(header) - 2))
    lines.append(
        f"  {'':<6}{'Totals':<30}"
        f"{_amount(report.get('total_debits')):>11}"
        f"{_amount(report.get('total_credits')):>12}"
    )
    difference = report.get("difference") or 0
    lines.append(
        "Balanced: yes"
        if report.get("balanced") or difference == 0
        else f"OUT OF BALANCE by {_amount(difference)}"
    )
    return lines


def _aging_text(payload: dict[str, Any], kind: str) -> list[str]:
    report = payload.get("report") or {}
    title = "Aged Receivables" if kind == "aged_ar" else "Aged Payables"
    lines = [
        title,
        f"As at {_long_date(report.get('as_of_date', ''))}",
        _rule(),
        "",
        f"  {'Bucket':<10}{'Invoices':>9}{'Amount':>14}",
        "  " + "-" * 31,
    ]
    for bucket in report.get("buckets") or []:
        lines.append(
            f"  {str(bucket.get('bucket', '')):<10}"
            f"{int(bucket.get('count') or 0):>9}"
            f"{_amount(bucket.get('total')):>14}"
        )
    lines.append("  " + "-" * 31)
    lines.append(
        f"  {'Total':<10}{'':>9}{_amount(report.get('total_outstanding')):>14}"
    )

    rows = report.get("lines") or []
    if rows:
        lines.append("")
        lines.append("  Outstanding")
        lines.append(
            f"  {'Invoice':<14}{'Customer':<24}{'Due':<13}{'Days':>5}{'Amount':>12}"
        )
        lines.append("  " + "-" * 68)
        for line in rows:
            reference = str(
                line.get("invoice_reference")
                or line.get("bill_reference")
                or line.get("invoice_id")
                or ""
            )[:12]
            contact = str(line.get("contact_name") or "")[:22]
            due = _long_date(line.get("due_date"))[:11]
            lines.append(
                f"  {reference:<14}{contact:<24}{due:<13}"
                f"{int(line.get('days_overdue') or 0):>5}"
                f"{_amount(line.get('outstanding')):>12}"
            )
        lines.append("  " + "-" * 68)
    return lines


def _text_for(payload: dict[str, Any]) -> list[str]:
    report_type = str(payload.get("report_type") or "")
    if report_type == "profit_and_loss":
        return _pl_text(payload)
    if report_type == "balance_sheet":
        return _bs_text(payload)
    if report_type == "trial_balance":
        return _tb_text(payload)
    if report_type in ("aged_ar", "aged_ap"):
        return _aging_text(payload, report_type)
    return _generic_text(payload)


def render_text(payload: dict[str, Any]) -> str:
    """The plain-text body of a report email (currency from the payload)."""
    _set_currency(payload)
    lines = _text_for(payload)
    while lines and lines[-1] == "":
        lines.pop()
    lines.append("")
    lines.append(
        "Produced from the posted ledger at the end of the period; "
        "nothing has been edited."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_STYLE = """
<style>
body{font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1f2328;
     line-height:1.45;font-size:14px}
h2{font-size:18px;margin:0 0 2px}
h3{font-size:14px;margin:18px 0 4px}
.sub{color:#57606a;margin:0 0 14px}
table{border-collapse:collapse;margin:0 0 16px;width:100%;max-width:620px}
th,td{padding:3px 10px;border-bottom:1px solid #eaeef2}
th{background:#f6f8fa;text-align:left;font-weight:600}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
tr.section td{padding-top:18px;font-weight:600;border-bottom:none;background:#fff}
tr.total td{font-weight:600;border-top:1px solid #1f2328;border-bottom:none}
tr.grand td{font-weight:700;border-top:2px solid #1f2328;border-bottom:none}
.check{color:#1a7f37}
.bad{color:#cf222e;font-weight:600}
.muted{color:#57606a}
</style>
"""


def _h(value: Any) -> str:
    import html as _html

    return _html.escape(str(value if value is not None else ""))


def _html_money(pence: Optional[int]) -> str:
    return _h(_amount(pence))


def _html_account_table(
    section: dict[str, Any], *, balance_key: str = "amount"
) -> str:
    accounts = section.get("accounts") or []
    if not accounts:
        return ""
    rows = []
    for account in accounts:
        amount = account.get(balance_key)
        if amount is None:
            amount = account.get("balance", account.get("amount"))
        rows.append(
            "<tr>"
            f"<td>{_h(account.get('account_code'))}</td>"
            f"<td>{_h(account.get('account_name') or account.get('name'))}</td>"
            f"<td class='num'>{_html_money(amount)}</td>"
            "</tr>"
        )
    subtotal = section.get("subtotal")
    if subtotal is None:
        subtotal = section.get("total")
    return (
        "<table>"
        f"<tr><th>Code</th><th>Account</th><th class='num'>{_h(_money_symbol())}</th></tr>"
        + "".join(rows)
        + "<tr class='total'><td></td><td>Total</td>"
        f"<td class='num'>{_html_money(subtotal)}</td></tr>"
        "</table>"
    )


def _html_section(
    title: str, section: dict[str, Any], *, balance_key: str = "amount"
) -> str:
    if not section or not (section.get("accounts") or section.get("subtotal")):
        return ""
    return f"<h3>{_h(title)}</h3>" + _html_account_table(
        section, balance_key=balance_key
    )


def _html_pl(payload: dict[str, Any]) -> str:
    """One table: header once, sections as rows, totals under a rule."""
    report = payload.get("report") or {}
    rows: list[str] = [
        f"<tr><th>Code</th><th>Account</th><th class='num'>{_h(_money_symbol())}</th></tr>"
    ]

    def section(title: str, data: dict[str, Any]) -> None:
        if not data or not (data.get("accounts") or data.get("subtotal")):
            return
        rows.append(f"<tr class='section'><td colspan='3'>{_h(title)}</td></tr>")
        for account in data.get("accounts") or []:
            rows.append(
                "<tr>"
                f"<td>{_h(_code(account))}</td>"
                f"<td>{_h(account.get('account_name'))}</td>"
                f"<td class='num'>{_html_money(account.get('amount'))}</td>"
                "</tr>"
            )
        subtotal = data.get("subtotal")
        rows.append(
            "<tr class='total'><td></td>"
            f"<td>Total {_h(title.lower())}</td>"
            f"<td class='num'>{_html_money(subtotal)}</td></tr>"
        )

    revenue = report.get("revenue")
    direct_costs = report.get("direct_costs")
    expenses = report.get("expenses")
    section(_label(revenue, "Revenue"), revenue)
    section(_label(direct_costs, "Cost of sales"), direct_costs)
    if report.get("gross_profit") is not None:
        rows.append(
            "<tr class='grand'><td></td>"
            f"<td>{_h(_label(report.get('gross_profit_label'), 'Gross profit'))}</td>"
            f"<td class='num'>{_html_money(report.get('gross_profit'))}</td></tr>"
        )
    section(_label(expenses, "Expenses"), expenses)
    if report.get("net_profit") is not None:
        rows.append(
            "<tr class='grand'><td></td>"
            f"<td>{_h(_label(report.get('net_profit_label'), 'Net profit'))}</td>"
            f"<td class='num'>{_html_money(report.get('net_profit'))}</td></tr>"
        )

    return (
        "<h2>Profit &amp; Loss</h2>"
        f"<p class='sub'>{_h(_long_date(report.get('start_date','')))} to "
        f"{_h(_long_date(report.get('end_date','')))}</p>"
        "<table>" + "".join(rows) + "</table>"
        + _cash_basis_html(report)
    )


def _cash_basis_html(report: dict[str, Any]) -> str:
    """The HTML twin of :func:`_cash_basis_text` (F64-1 C4)."""
    if report.get("basis") != "cash":
        return ""
    bridge = report.get("cash_basis")
    if not isinstance(bridge, dict):
        return ""
    accrual = bridge.get("accrual") or {}
    adjustment = bridge.get("adjustment") or {}
    cash = bridge.get("cash") or {}
    parts = [
        "<h3>"
        + _h(str(bridge.get("label") or "Cash basis — settlement view"))
        + "</h3>",
        "<table>"
        f"<tr><td>Accrual net profit</td>"
        f"<td class='num'>{_html_money(accrual.get('net_profit'))}</td></tr>"
        f"<tr><td>Cash adjustment</td>"
        f"<td class='num'>{_html_money(adjustment.get('net_profit'))}</td></tr>"
        f"<tr class='grand'><td>Cash net profit</td>"
        f"<td class='num'>{_html_money(cash.get('net_profit'))}</td></tr>"
        "</table>",
    ]
    if bridge.get("complete") is False:
        parts.append(
            "<p class='sub'>INCOMPLETE: some rows could not be classified — "
            "see the report payload.</p>"
        )
    return "".join(parts)


def _html_bs(payload: dict[str, Any]) -> str:
    report = payload.get("report") or {}
    rows: list[str] = [
        f"<tr><th>Code</th><th>Account</th><th class='num'>{_h(_money_symbol())}</th></tr>"
    ]

    def section(title: str, data: dict[str, Any]) -> None:
        if not data or not (data.get("accounts") or data.get("subtotal")):
            return
        rows.append(f"<tr class='section'><td colspan='3'>{_h(title)}</td></tr>")
        for account in data.get("accounts") or []:
            amount = account.get("balance")
            if amount is None:
                amount = account.get("amount")
            rows.append(
                "<tr>"
                f"<td>{_h(_code(account))}</td>"
                f"<td>{_h(account.get('account_name'))}</td>"
                f"<td class='num'>{_html_money(amount)}</td>"
                "</tr>"
            )
        rows.append(
            "<tr class='total'><td></td>"
            f"<td>Total {_h(title.lower())}</td>"
            f"<td class='num'>{_html_money(data.get('subtotal'))}</td></tr>"
        )

    def grand(label: str, amount: Optional[int]) -> None:
        if amount is not None:
            rows.append(
                "<tr class='grand'><td></td>"
                f"<td>{_h(label)}</td><td class='num'>{_html_money(amount)}</td></tr>"
            )

    section("Current assets", report.get("current_assets"))
    section("Fixed assets", report.get("fixed_assets"))
    grand("Total assets", report.get("total_assets"))
    section("Current liabilities", report.get("current_liabilities"))
    section("Long-term liabilities", report.get("long_term_liabilities"))
    grand("Total liabilities", report.get("total_liabilities"))
    section("Equity", report.get("equity"))
    grand(
        "Total liabilities and equity", report.get("total_liabilities_and_equity")
    )

    check = ""
    total_le = report.get("total_liabilities_and_equity")
    assets = report.get("total_assets")
    if total_le is not None and assets is not None:
        if assets == total_le:
            check = "<p class='check'>Balanced: yes</p>"
        else:
            check = (
                f"<p class='bad'>OUT OF BALANCE by {_html_money(assets - total_le)}</p>"
            )

    return (
        "<h2>Balance Sheet</h2>"
        f"<p class='sub'>As at {_h(_long_date(report.get('as_of_date','')))}</p>"
        "<table>" + "".join(rows) + "</table>" + check
    )


def _html_tb(payload: dict[str, Any]) -> str:
    report = payload.get("report") or {}
    rows = []
    for account in report.get("accounts") or []:
        debit = account.get("debit_amount") or 0
        credit = account.get("credit_amount") or 0
        rows.append(
            "<tr>"
            f"<td>{_h(account.get('account_code'))}</td>"
            f"<td>{_h(account.get('account_name'))}</td>"
            f"<td class='num'>{_html_money(debit) if debit else ''}</td>"
            f"<td class='num'>{_html_money(credit) if credit else ''}</td>"
            "</tr>"
        )
    difference = report.get("difference") or 0
    balanced = report.get("balanced") or difference == 0
    check = (
        "<p class='check'>Balanced: yes</p>"
        if balanced
        else f"<p class='bad'>OUT OF BALANCE by {_html_money(difference)}</p>"
    )
    return (
        "<h2>Trial Balance</h2>"
        f"<p class='sub'>{_h(_long_date(report.get('start_date','')))} to "
        f"{_h(_long_date(report.get('end_date','')))}</p>"
        "<table><tr><th>Code</th><th>Account</th>"
        f"<th class='num'>Debit {_h(_money_symbol())}</th>"
        f"<th class='num'>Credit {_h(_money_symbol())}</th></tr>"
        + "".join(rows)
        + "<tr class='total'><td></td><td>Totals</td>"
        f"<td class='num'>{_html_money(report.get('total_debits'))}</td>"
        f"<td class='num'>{_html_money(report.get('total_credits'))}</td></tr>"
        "</table>" + check
    )


def _html_aging(payload: dict[str, Any], kind: str) -> str:
    report = payload.get("report") or {}
    title = "Aged Receivables" if kind == "aged_ar" else "Aged Payables"
    buckets = "".join(
        "<tr>"
        f"<td>{_h(bucket.get('bucket'))}</td>"
        f"<td class='num'>{_h(bucket.get('count'))}</td>"
        f"<td class='num'>{_html_money(bucket.get('total'))}</td>"
        "</tr>"
        for bucket in report.get("buckets") or []
    )
    lines = "".join(
        "<tr>"
        f"<td>{_h(line.get('invoice_reference') or line.get('bill_reference') or '')}</td>"
        f"<td>{_h(line.get('contact_name'))}</td>"
        f"<td>{_h(_long_date(line.get('due_date')))}</td>"
        f"<td class='num'>{_h(line.get('days_overdue'))}</td>"
        f"<td class='num'>{_html_money(line.get('outstanding'))}</td>"
        "</tr>"
        for line in report.get("lines") or []
    )
    out = [
        f"<h2>{_h(title)}</h2>",
        f"<p class='sub'>As at {_h(_long_date(report.get('as_of_date','')))}</p>",
        "<table><tr><th>Bucket</th><th class='num'>Invoices</th>"
        f"<th class='num'>{_h(_money_symbol())}</th></tr>"
        + buckets
        + "<tr class='total'><td>Total</td><td></td>"
        f"<td class='num'>{_html_money(report.get('total_outstanding'))}</td></tr>"
        "</table>",
    ]
    if lines:
        out.append(
            "<table><tr><th>Invoice</th><th>Customer</th><th>Due</th>"
            "<th class='num'>Days</th>"
            f"<th class='num'>Outstanding {_h(_money_symbol())}</th></tr>"
            + lines
            + "</table>"
        )
    return "".join(out)


def render_html(payload: dict[str, Any]) -> str:
    """The HTML alternative of a report email (currency from the payload)."""
    _set_currency(payload)
    report_type = str(payload.get("report_type") or "")
    body = ""
    if report_type == "profit_and_loss":
        body = _html_pl(payload)
    elif report_type == "balance_sheet":
        body = _html_bs(payload)
    elif report_type == "trial_balance":
        body = _html_tb(payload)
    elif report_type in ("aged_ar", "aged_ap"):
        body = _html_aging(payload, report_type)
    if not body:
        body = (
            f"<h2>{_h(report_type or 'Report')}</h2>"
            f"<pre>{_h(render_text(payload))}</pre>"
        )
    return (
        "<!doctype html><meta charset='utf-8'>"
        + _STYLE
        + "<body>"
        + body
        + "<p class='muted'>Produced from the posted ledger at the end of the "
        "period; nothing has been edited.</p></body>"
    )


# ---------------------------------------------------------------------------
# fallback: unknown report types stay readable rather than broken
# ---------------------------------------------------------------------------

def _generic_text(payload: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    body = payload.get("report", payload)
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "report_type"}
    _walk(body, 0, lines)
    return lines


def _walk(node: Any, depth: int, lines: list[str]) -> None:
    indent = "  " * depth
    if isinstance(node, dict):
        for key, value in node.items():
            if key.lower() in {"id", "invoice_id", "account_id", "contact_id"}:
                continue
            if isinstance(value, dict) and value:
                lines.append(f"{indent}{key.replace('_', ' ').title()}")
                _walk(value, depth + 1, lines)
            elif isinstance(value, list) and value:
                lines.append(f"{indent}{key.replace('_', ' ').title()}")
                for item in value:
                    _walk(item, depth + 1, lines)
            else:
                lines.append(
                    f"{indent}{key.replace('_', ' ').title()}: "
                    f"{_amount(value) if isinstance(value, int) else value}"
                )
    elif isinstance(node, list):
        for item in node:
            _walk(item, depth, lines)
    else:
        lines.append(f"{indent}{node}")
