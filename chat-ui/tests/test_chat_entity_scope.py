"""F73 — the chat transcript belongs to the selected company.

The reported defect: switching the demo company (EU -> US) changed the ledger
but the chat pane kept the previous company's conversation. The fix stores the
visible transcript, the LLM context and the audit session per entity in
localStorage and reloads them on a switch.

These tests execute the page's own storage functions under node, the same
page-function pattern ``test_invoice_entity_scope.py`` uses.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from pathlib import Path

import pytest

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"


def _node() -> str:
    found = shutil.which("node")
    if found:
        return found
    candidates = sorted(
        glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")),
        reverse=True,
    )
    if candidates:
        return candidates[0]
    pytest.skip("node not installed")


def _run(body: str) -> str:
    result = subprocess.run(
        [_node(), "-e", body], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _chat_scope_block() -> str:
    """The page's chat storage functions, verbatim."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    start = html.index("var chatHistory = [];")
    signature = "function pushChatHistory("
    fn = html.index(signature, start)
    brace = html.index("{", fn)
    depth = 0
    for i in range(brace, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                return html[start : i + 1]
    raise AssertionError("unbalanced braces after pushChatHistory")


def test_each_company_has_its_own_transcript_and_session() -> None:
    block = _chat_scope_block()
    body = (
        "const store = new Map();\n"
        "global.localStorage = {\n"
        "  getItem: k => store.has(k) ? store.get(k) : null,\n"
        "  setItem: (k, v) => store.set(k, String(v))\n"
        "};\n"
        "global.AppState = { entityId: 'eu' };\n"
        "global.chat = { innerHTML: '', appendChild: function(){} };\n"
        "global.scrollDown = function(){};\n"
        "global._appendMessageText = function(){};\n"
        "global._appendMessageHtml = function(){};\n"
        + block
        + "\nfunction fail(m){ console.error('FAIL ' + m); process.exit(1); }\n"
        "function ok(c, m){ if (!c) fail(m); }\n"
        "loadChatScope();\n"
        "const euSession = chatSessionId;\n"
        "chatMessages.push({kind:'text', role:'user', content:'EU purchase'});\n"
        "chatHistory.push({role:'user', content:'EU purchase'});\n"
        "persistChat();\n"
        "AppState.entityId = 'us';\n"
        "loadChatScope();\n"
        "ok(chatMessages.length === 0, 'US starts with its own empty transcript');\n"
        "ok(chatSessionId !== euSession, 'US has its own audit session');\n"
        "chatMessages.push({kind:'text', role:'user', content:'US sale'});\n"
        "persistChat();\n"
        "AppState.entityId = 'eu';\n"
        "loadChatScope();\n"
        "ok(chatMessages.length === 1 && chatMessages[0].content === 'EU purchase', 'EU transcript restored');\n"
        "ok(chatHistory.length === 1 && chatHistory[0].content === 'EU purchase', 'EU LLM history restored');\n"
        "ok(chatSessionId === euSession, 'EU audit session restored');\n"
        "AppState.entityId = 'us';\n"
        "loadChatScope();\n"
        "ok(chatMessages.length === 1 && chatMessages[0].content === 'US sale', 'US transcript restored');\n"
        "console.log('ok');\n"
    )
    assert _run(body) == "ok"
