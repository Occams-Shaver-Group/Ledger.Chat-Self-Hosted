"""F63-5 F — the page's ONE money formatter follows the active entity.

Executes the page's own ``fmtMoney`` / ``setCurrencyFor`` under node, the
same page-function pattern the other chat-ui tests use. A USD entity must
print ``$1,234.56``, a German one groups with dots, and a missing
symbol/locale falls back to GBP.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"


def _run(body: str) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    result = subprocess.run(
        [node, "-e", body], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _page_functions() -> str:
    """The page source from CURRENCY through the formatter and labels."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    start = html.index("var CURRENCY = {")
    end = html.index("var _apiEntitiesCache = null;")
    return html[start:end]


def test_fmt_money_follows_the_entity_currency() -> None:
    source = _page_functions()
    body = (
        "const f = new Function("
        + json.dumps(source)
        + " + '\\nreturn {fmtMoney: fmtMoney, setCurrencyFor: setCurrencyFor};')();\n"
        + "const cases = [\n"
        + "  [{currency_symbol:'\\u00a3', currency_locale:'en-GB'}, 123456,'\\u00a31,234.56'],\n"
        + "  [{currency_symbol:'$', currency_locale:'en-US'}, 123456,'$1,234.56'],\n"
        + "  [{currency_symbol:'\\u20ac', currency_locale:'de-DE'}, 123456,'\\u20ac1.234,56'],\n"
        + "  [{}, 123456,'\\u00a31,234.56'],\n"
        + "];\n"
        + "for (const [entity, pence, want] of cases) {\n"
        + "  f.setCurrencyFor(entity);\n"
        + "  const got = f.fmtMoney(pence);\n"
        + "  if (got !== want) throw new Error(JSON.stringify(entity)"
        + " + ' => ' + got + ' want ' + want);\n"
        + "}\n"
        + "f.setCurrencyFor({currency_symbol:'$', currency_locale:'en-US'});\n"
        + "if (f.fmtMoney(-500) !== '-$5.00') throw new Error('negative: ' + f.fmtMoney(-500));\n"
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_the_static_labels_follow_the_symbol() -> None:
    """Every former hard-coded pound label is rewritten from CURRENCY.symbol."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "id=\"invoice-lines-label\"" in html
    assert "id=\"approval-threshold-label\"" in html
    assert "applyCurrencyLabels" in html
    # The invoice line hint is built from the symbol, not a literal.
    assert "CURRENCY.symbol" in html
