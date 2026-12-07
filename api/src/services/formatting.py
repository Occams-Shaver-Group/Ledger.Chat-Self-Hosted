"""Formatting helpers — pre-render structured data as markdown tables.

The LLM is unreliable at faithfully reproducing structured data.  Instead of
asking it to reformat tool results, we pre-render them here and pass the
formatted string through directly.
"""

from __future__ import annotations

from typing import Any

from src.services.currency import format_money

#: Markdown/table syntax that untrusted cell text must not be able to start.
_CELL_ESCAPES = ("\\", "|", "`", "<", ">", "[", "]", "*", "_", "~")


def _escape_cell(value: Any) -> str:
    """Render one table cell as inert markdown text.

    A merchant name, description or reference is data, not markup.  The old
    renderer escaped only ``|`` and newlines, so a value could open a link,
    a code span, emphasis or an HTML tag in the chat renderer.  Backslash is
    escaped first so the escapes below are not themselves consumed.
    """
    text = str(value)
    for character in _CELL_ESCAPES:
        text = text.replace(character, "\\" + character)
    return text.replace("\r", " ").replace("\n", " ")


def render_table(
    rows: list[dict],
    columns: list[tuple[str, str]],
    *,
    max_rows: int = 100,
    empty_message: str = "No results found.",
) -> dict:
    """Render a list of dicts as a markdown table.

    Args:
        rows: List of dicts to render.
        columns: List of (key, display_header) tuples.
        max_rows: Maximum rows before truncation.
        empty_message: Message when rows is empty.

    Returns:
        {"formatted": str, "count": int, "truncated": bool}
    """
    total = len(rows)
    if total == 0:
        return {"formatted": empty_message, "count": 0, "truncated": False}

    truncated = total > max_rows
    display = rows[:max_rows]

    header = "| " + " | ".join(h for _, h in columns) + " |"
    sep = "| " + " | ".join("---" for _ in columns) + " |"

    body_lines = []
    for row in display:
        cells = []
        for key, _ in columns:
            v = row.get(key)
            if v is None:
                cells.append("")
            else:
                cells.append(_escape_cell(v))
        body_lines.append("| " + " | ".join(cells) + " |")

    table = "\n".join([header, sep, *body_lines])

    if truncated:
        table += f"\n\n*Showing {max_rows} of {total} results.*"

    return {"formatted": table, "count": total, "truncated": truncated}


def format_pence(amount: int | None, currency: str = "GBP") -> str:
    """Convert integer pence to a display amount.

    Delegates to :func:`src.services.currency.format_money` — the ONE money
    formatter (F63-5). The one-argument call is unchanged byte for byte
    (``format_pence(5000) == "£50.00"``); ``currency="USD"`` gives
    ``"$50.00"`` and an unknown code prints the code (``"JPY 1,234.56"``).
    """
    return format_money(amount, currency)
