"""AgentMail delivery through the capability broker.

The mailer's SMTP path needs the password in this process's environment. The
broker path does not: the request is POSTed to the Katra capability endpoint,
which reads the inbox key from the vault, injects `Authorization: Bearer`
server-side and calls AgentMail. The key exists only inside the vault — the
same property `LLM_VAULT_URL` gives the LLM key.

Environment:

    AGENTMAIL_INBOX            e.g. support@ledger-chat.com  (required)
    AGENTMAIL_API_BASE         default https://api.agentmail.to/v0
    AGENTMAIL_VAULT_URL        the broker (Katra)
    AGENTMAIL_VAULT_SECRET_ID  the inbox key's secret id
    AGENTMAIL_VAULT_SERVICE    the service the broker checks approval for
    AGENTMAIL_VAULT_KEY_FILE   Katra identity key

Attachments: the API accepts them, but the exact field shape is not documented
in a form worth guessing at, so this transport sends the report **inline** in
the body. A scheduled report that arrives and is readable beats an attachment
that 400s. `send_email` therefore degrades the attachment to a text block and
says so in the body.
"""

from __future__ import annotations

import json
import os
from typing import Optional

from src.services.vault_capability import (
    CapabilityError,
    capability_configured,
    post_json,
)

PREFIX = "AGENTMAIL"
INLINE_CHARS = 120_000


class AgentMailError(RuntimeError):
    """AgentMail refused the message or the broker failed."""


def inbox() -> str:
    return (os.getenv("AGENTMAIL_INBOX") or "").strip()


def api_base() -> str:
    return (
        os.getenv("AGENTMAIL_API_BASE") or "https://api.agentmail.to/v0"
    ).strip().rstrip("/")


def configured() -> bool:
    """True when a message could be sent through the broker."""
    return bool(inbox()) and capability_configured(PREFIX)


def _inline(attachment_name: Optional[str], attachment_bytes: Optional[bytes]) -> str:
    if not attachment_name or attachment_bytes is None:
        return ""
    try:
        text = attachment_bytes.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — never fail a send over a preview
        return f"\n\n[{attachment_name}: binary, {len(attachment_bytes)} bytes]\n"
    if len(text) > INLINE_CHARS:
        text = text[:INLINE_CHARS] + "\n… truncated"
    return f"\n\n--- {attachment_name} ---\n{text}\n"


async def send_via_agentmail(
    to: str,
    subject: str,
    body: str,
    *,
    attachment_name: Optional[str] = None,
    attachment_bytes: Optional[bytes] = None,
    html: Optional[str] = None,
) -> str:
    """Send one message. Returns the AgentMail message id."""
    if not inbox():
        raise AgentMailError("AGENTMAIL_INBOX is not set")
    if not to:
        raise AgentMailError("send_via_agentmail needs a recipient")

    payload = {
        "to": [to],
        "subject": subject,
        "text": body + _inline(attachment_name, attachment_bytes),
    }
    if html:
        payload["html"] = html

    url = f"{api_base()}/inboxes/{inbox()}/messages/send"
    try:
        status, text = await post_json(url, payload, prefix=PREFIX)
    except CapabilityError as exc:
        raise AgentMailError(str(exc)) from exc

    if status >= 400:
        raise AgentMailError(
            f"AgentMail refused the message ({status}): {text[:300]}"
        )
    try:
        return str(json.loads(text).get("message_id", ""))
    except ValueError:
        return ""
