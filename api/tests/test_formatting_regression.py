"""Integration check that the chat pipeline never leaks raw HTML and does
use markdown.

Opt-in integration test: it talks to a RUNNING accounting API, so it skips
unless ``CHAT_API_URL`` and ``CHAT_API_TOKEN`` are set (the chat route is
JWT-protected). Point it at the live host, e.g.

    CHAT_API_URL=http://127.0.0.1:8000 CHAT_API_TOKEN=<jwt> \
        pytest tests/test_formatting_regression.py

It replaces two older tests that targeted a deployment which no longer
exists: a chat-UI WebSocket bridge on :3002 (the chat-ui has no websocket
endpoint) and ``docker exec accounting-gateway`` (the live stack runs the
API under systemd and there is no such container).
"""

from __future__ import annotations

import os
import socket
from urllib.parse import urlparse

import httpx
import pytest

CHAT_API_URL = os.environ.get("CHAT_API_URL", "").rstrip("/")
CHAT_API_TOKEN = os.environ.get("CHAT_API_TOKEN", "")
TEST_MESSAGE = "Show me bank account 1000 detail"
TIMEOUT = 60.0

HTML_TAGS = ("<strong>", "<br", "<b>", "<em>", "<i>")


def _host_port(url: str) -> tuple[str, int]:
    parsed = urlparse(url)
    return parsed.hostname or "localhost", parsed.port or (
        443 if parsed.scheme == "https" else 80
    )


def _reachable(url: str) -> bool:
    """True when a TCP connection to the API can be established."""
    host, port = _host_port(url)
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not CHAT_API_URL
    or not CHAT_API_TOKEN
    or not _reachable(CHAT_API_URL or "http://127.0.0.1:9"),
    reason=(
        "live chat API not configured: set CHAT_API_URL and CHAT_API_TOKEN "
        "(and have the API running)"
    ),
)


def test_chat_response_uses_markdown_not_html() -> None:
    """POST a prompt and assert the reply has markdown bold and no HTML."""
    response = httpx.post(
        f"{CHAT_API_URL}/api/v1/chat/message",
        json={"session_id": "qa-rest", "message": TEST_MESSAGE},
        headers={"Authorization": f"Bearer {CHAT_API_TOKEN}"},
        timeout=TIMEOUT,
    )
    assert response.status_code == 200, response.text[:500]

    data = response.json()
    message_text = data.get("message", {}).get("text", "")
    assert message_text, f"Response message.text is empty. Full response: {data}"

    for tag in HTML_TAGS:
        assert tag not in message_text, (
            f"Raw HTML tag {tag!r} found in REST response message.text:\n"
            f"  {message_text[:300]}"
        )

    assert "**" in message_text, (
        "No markdown bold (**) in REST response message.text:\n"
        f"  {message_text[:300]}"
    )
