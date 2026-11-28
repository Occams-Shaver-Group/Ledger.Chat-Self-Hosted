"""AgentMail delivery through the capability broker.

The property under test is not "an email is sent" — it is that a message can
be delivered **without the inbox key being in this process**. The request goes
to the broker, which injects `Authorization: Bearer` server-side; the payload
this process builds contains no secret.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.scheduler import agentmail, mailer
from src.scheduler.agentmail import AgentMailError, send_via_agentmail
from src.scheduler.mailer import MailerNotConfiguredError, send_email


@pytest.fixture
def broker(monkeypatch):
    """Configure the mailbox the way the live host does."""
    monkeypatch.setenv("AGENTMAIL_INBOX", "support@ledger-chat.com")
    monkeypatch.setenv("AGENTMAIL_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv(
        "AGENTMAIL_VAULT_SECRET_ID", "team:my-team/support@ledger-chat.com api key"
    )
    monkeypatch.setenv("AGENTMAIL_VAULT_SERVICE", "Agentmail")
    monkeypatch.setenv("AGENTMAIL_VAULT_KEY_FILE", "/tmp/katra-identity.key")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    return monkeypatch


def test_configured_needs_an_inbox_and_a_broker(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    assert agentmail.configured() is False
    monkeypatch.setenv("AGENTMAIL_INBOX", "support@ledger-chat.com")
    monkeypatch.delenv("AGENTMAIL_VAULT_URL", raising=False)
    assert agentmail.configured() is False


@pytest.mark.asyncio
async def test_send_posts_the_documented_body_to_the_inbox(broker) -> None:
    with patch(
        "src.scheduler.agentmail.post_json",
        new_callable=AsyncMock,
        return_value=(200, json.dumps({"message_id": "<abc@email>"})),
    ) as post:
        message_id = await send_via_agentmail(
            "owner@example.com", "P&L October", "attached report"
        )

    url = post.await_args.args[0]
    payload = post.await_args.args[1]
    assert url == (
        "https://api.agentmail.to/v0/inboxes/support@ledger-chat.com/messages/send"
    )
    assert payload["to"] == ["owner@example.com"]
    assert payload["subject"] == "P&L October"
    assert payload["text"] == "attached report"
    assert "Authorization" not in json.dumps(payload)  # the broker injects it
    assert message_id == "<abc@email>"


@pytest.mark.asyncio
async def test_the_report_is_inlined_so_nothing_is_lost(broker) -> None:
    with patch(
        "src.scheduler.agentmail.post_json",
        new_callable=AsyncMock,
        return_value=(200, "{}"),
    ) as post:
        await send_via_agentmail(
            "owner@example.com",
            "Trial balance",
            "see below",
            attachment_name="trial_balance.json",
            attachment_bytes=b'{"assets": 100}',
        )

    text = post.await_args.args[1]["text"]
    assert "see below" in text
    assert "--- trial_balance.json ---" in text
    assert '{"assets": 100}' in text


@pytest.mark.asyncio
async def test_html_format_is_sent_as_html(broker) -> None:
    with patch(
        "src.scheduler.agentmail.post_json",
        new_callable=AsyncMock,
        return_value=(200, "{}"),
    ) as post:
        await send_email(
            "owner@example.com", "s", "<table></table>", content_type="text/html"
        )

    assert post.await_args.args[1]["html"] == "<table></table>"


@pytest.mark.asyncio
async def test_a_refusal_is_an_error_not_a_silent_success(broker) -> None:
    with patch(
        "src.scheduler.agentmail.post_json",
        new_callable=AsyncMock,
        return_value=(403, "message rejected"),
    ):
        with pytest.raises(AgentMailError, match="refused"):
            await send_via_agentmail("owner@example.com", "s", "b")


@pytest.mark.asyncio
async def test_the_broker_is_preferred_over_smtp(broker) -> None:
    broker.setenv("SMTP_HOST", "smtp.example.com")
    smtp = MagicMock()
    with (
        patch(
            "src.scheduler.agentmail.post_json",
            new_callable=AsyncMock,
            return_value=(200, "{}"),
        ) as post,
        patch.object(mailer.smtplib, "SMTP", return_value=smtp) as ctor,
    ):
        await send_email("owner@example.com", "s", "b")

    post.assert_awaited_once()
    ctor.assert_not_called()


@pytest.mark.asyncio
async def test_smtp_is_still_used_when_only_smtp_is_configured(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_SECURITY", "starttls")
    smtp = MagicMock()
    with patch.object(mailer.smtplib, "SMTP", return_value=smtp):
        await send_email("owner@example.com", "s", "b")

    smtp.send_message.assert_called_once()


@pytest.mark.asyncio
async def test_neither_configured_raises_by_name(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    with pytest.raises(MailerNotConfiguredError, match="AGENTMAIL_INBOX"):
        await send_email("owner@example.com", "s", "b")


def test_mailer_configured_sees_either_path(broker) -> None:
    assert mailer.mailer_configured() is True
    broker.delenv("AGENTMAIL_INBOX")
    assert mailer.mailer_configured() is False
    broker.setenv("SMTP_HOST", "smtp.example.com")
    assert mailer.mailer_configured() is True
