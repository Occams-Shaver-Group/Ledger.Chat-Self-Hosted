"""Render a report payload as a readable email.

The first version mailed the raw JSON of the report — technically the data,
and useless to a business owner reading mail on a phone. This module turns the
same payload into a plain-text body and an HTML body:

* money fields are pence in the API and pounds in the mail (`£1,234.56`);
* a list of objects becomes a table with aligned columns;
* a nested object becomes a heading and indented fields;
* booleans read as Yes/No, dates as ISO dates, UUIDs are dropped from tables
  (a customer does not need an invoice's internal id in an email).

It is deliberately generic: all five report types share the same shape of
dicts, lists and scalars, so one renderer covers them and a sixth report will
not need a new one.
"""

from __future__ import annotations

import html as _html
from typing import Any

from src.services.formatting import format_pence

#: A key containing one of these, with an int value, is money in pence.
_MONEY_HINTS = (
    "amount",
    "total",
    "net",
    "gross",
    "balance",
    "pence",
    "debit",
    "credit",
    "revenue",
    "expense",
    "profit",
    "equity",
    "assets",
    "liabilities",
    "vat",
    "value",
)

#: Keys that are internal identifiers — dropped from tables, not from totals.
_ID_KEYS = {"id", "invoice_id", "account_id", "contact_id", "entity_id", "uuid"}

_TEXT_WIDTH = 72


def _label(key: str) -> str:
    words = key.replace("_", " ").strip()
    if not words:
        return ""
    return words.title()


def _is_money(key: str, value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    lowered = key.lower()
    return any(hint in lowered for hint in _MONEY_HINTS)


def _format(value: Any, key: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if _is_money(key, value):
        return format_pence(value)
    return str(value)


def _table_columns(rows: list[dict[str, Any]]) -> list[str]:
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key.lower() in _ID_KEYS or key in columns:
                continue
            columns.append(key)
    return columns


def _render_table(rows: list[dict[str, Any]], indent: str) -> list[str]:
    columns = _table_columns(rows)
    if not columns:
        return [f"{indent}(no rows)"]
    headers = [_label(c) for c in columns]
    body = [[_format(row.get(c), c) for c in columns] for row in rows]

    numeric = [
        all(
            isinstance(row.get(c), int) and not isinstance(row.get(c), bool)
            for row in rows
        )
        for c in columns
    ]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in body))
        for i in range(len(columns))
    ]

    def line(cells: list[str]) -> str:
        padded = [
            cell.rjust(widths[i]) if numeric[i] else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        ]
        return indent + "  ".join(padded).rstrip()

    out = [line(headers), indent + "  ".join("-" * w for w in widths)]
    out.extend(line(r) for r in body)
    return out


def _walk(node: Any, depth: int, lines: list[str]) -> None:
    indent = "  " * depth
    if isinstance(node, dict):
        for key, value in node.items():
            if key.lower() in _ID_KEYS:
                continue
            if isinstance(value, dict):
                if value:
                    if lines and lines[-1] != "":
                        lines.append("")
                    lines.append(f"{indent}{_label(key).upper()}")
                    _walk(value, depth + 1, lines)
            elif isinstance(value, list):
                if not value:
                    continue
                if lines and lines[-1] != "":
                    lines.append("")
                lines.append(f"{indent}{_label(key).upper()}")
                if all(isinstance(item, dict) for item in value):
                    lines.extend(_render_table(value, indent))
                else:
                    for item in value:
                        _walk(item, depth + 1, lines)
            else:
                lines.append(f"{indent}{_label(key)}: {_format(value, key)}")
    elif isinstance(node, list):
        for item in node:
            _walk(item, depth, lines)
    else:
        lines.append(f"{indent}{_format(node)}")


def render_text(payload: dict[str, Any], *, title: str = "") -> str:
    """The plain-text body of a report email."""
    lines: list[str] = []
    if title:
        lines.extend([title, "=" * min(len(title), _TEXT_WIDTH), ""])
    report_type = payload.get("report_type")
    body = payload.get("report", payload)
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "report_type"}
    elif isinstance(body, str):
        try:
            import json

            body = json.loads(body)
        except ValueError:
            pass
    if report_type:
        lines.append(f"Report: {_label(str(report_type))}")
        lines.append("")
    _walk(body, 0, lines)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _html_value(value: Any, key: str) -> str:
    return _html.escape(_format(value, key))


def _html_walk(node: Any, depth: int, out: list[str]) -> None:
    if isinstance(node, dict):
        items = [
            (k, v)
            for k, v in node.items()
            if k.lower() not in _ID_KEYS and not isinstance(v, (dict, list))
        ]
        nested = [
            (k, v)
            for k, v in node.items()
            if k.lower() not in _ID_KEYS and isinstance(v, (dict, list)) and v
        ]
        if items:
            out.append("<table>")
            for key, value in items:
                out.append(
                    f"<tr><th align='left'>{_html.escape(_label(key))}</th>"
                    f"<td align='right'>{_html_value(value, key)}</td></tr>"
                )
            out.append("</table>")
        for key, value in nested:
            level = min(depth + 1, 6)
            out.append(f"<h{level}>{_html.escape(_label(key))}</h{level}>")
            if isinstance(value, dict):
                _html_walk(value, depth + 1, out)
            elif all(isinstance(item, dict) for item in value):
                columns = _table_columns(value)
                out.append("<table border='0' cellpadding='4' cellspacing='0'>")
                out.append(
                    "<tr>"
                    + "".join(f"<th align='left'>{_html.escape(_label(c))}</th>" for c in columns)
                    + "</tr>"
                )
                for row in value:
                    out.append(
                        "<tr>"
                        + "".join(
                            f"<td>{_html_value(row.get(c), c)}</td>" for c in columns
                        )
                        + "</tr>"
                    )
                out.append("</table>")
            else:
                for item in value:
                    _html_walk(item, depth + 1, out)


def render_html(payload: dict[str, Any], *, title: str = "") -> str:
    """The HTML alternative of a report email."""
    out: list[str] = [
        "<!doctype html><meta charset='utf-8'>",
        "<style>"
        "body{font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;"
        "color:#1f2328;line-height:1.45}"
        "table{border-collapse:collapse;margin:0 0 12px 0}"
        "th{background:#f6f8fa;text-align:left;font-weight:600}"
        "th,td{padding:4px 10px;border-bottom:1px solid #eaeef2}"
        "h2,h3,h4{margin:18px 0 6px}"
        "</style>",
    ]
    if title:
        out.append(f"<h2>{_html.escape(title)}</h2>")

    report_type = payload.get("report_type")
    body = payload.get("report", payload)
    if isinstance(body, str):
        try:
            import json

            body = json.loads(body)
        except ValueError:
            pass
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "report_type"}
    if report_type:
        out.append(f"<p><strong>{_html.escape(_label(str(report_type)))}</strong></p>")
    _html_walk(body, 1, out)
    return "\n".join(out)
