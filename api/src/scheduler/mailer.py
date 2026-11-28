"""SMTP delivery — standard library only, configured from the environment.

There was no mailer at all before this module: a scheduled report stored a
``recipient_email`` and nothing ever read it (review finding 30). What is
here is deliberately small and, more importantly, honest — when SMTP is not
configured :func:`send_email` raises :class:`MailerNotConfiguredError`
instead of returning quietly, so a run records ``no_mailer`` rather than
claiming a message went out.

Environment:

    SMTP_HOST        required to send
    SMTP_PORT        default 587 (465 with SMTP_SECURITY=ssl)
    SMTP_SECURITY    starttls | ssl | none  (default starttls)
    SMTP_USERNAME    optional; enables login
    SMTP_PASSWORD    optional
    SMTP_FROM        default: SMTP_USERNAME, else reports@localhost
    SMTP_TIMEOUT     seconds, default 15
"""

from __future__ import annotations

import asyncio
import calendar
import os
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Optional


class MailerNotConfiguredError(RuntimeError):
    """SMTP_HOST is unset, so nothing can be sent."""


def mailer_configured() -> bool:
    """True when a message could actually be delivered.

    Two paths, one question: SMTP with a password in this process, or
    AgentMail through the capability broker (where the key never leaves the
    vault). Whichever is configured, a run reports `sent` only if one of them
    accepted the message.
    """
    from src.scheduler.agentmail import configured as agentmail_configured

    return bool(os.getenv("SMTP_HOST", "").strip()) or agentmail_configured()


def _smtp_settings() -> dict:
    security = os.getenv("SMTP_SECURITY", "starttls").strip().lower()
    default_port = 465 if security == "ssl" else 587
    username = os.getenv("SMTP_USERNAME", "").strip()
    return {
        "host": os.getenv("SMTP_HOST", "").strip(),
        "port": int(os.getenv("SMTP_PORT", str(default_port))),
        "security": security,
        "username": username,
        "password": os.getenv("SMTP_PASSWORD", ""),
        "sender": os.getenv("SMTP_FROM", "").strip()
        or username
        or "reports@localhost",
        "timeout": float(os.getenv("SMTP_TIMEOUT", "15")),
    }


def _send_blocking(
    settings: dict,
    to: str,
    subject: str,
    body: str,
    attachment_name: Optional[str],
    attachment_bytes: Optional[bytes],
    content_type: str,
    html: Optional[str] = None,
) -> None:
    message = EmailMessage()
    message["From"] = settings["sender"]
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")
    if attachment_name and attachment_bytes is not None:
        maintype, _, subtype = content_type.partition("/")
        message.add_attachment(
            attachment_bytes,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=attachment_name,
        )

    if settings["security"] == "ssl":
        client = smtplib.SMTP_SSL(
            settings["host"],
            settings["port"],
            timeout=settings["timeout"],
            context=ssl.create_default_context(),
        )
    else:
        client = smtplib.SMTP(
            settings["host"], settings["port"], timeout=settings["timeout"]
        )
    try:
        if settings["security"] == "starttls":
            client.starttls(context=ssl.create_default_context())
        if settings["username"]:
            client.login(settings["username"], settings["password"])
        client.send_message(message)
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001 — delivery already decided
            pass


async def send_email(
    to: str,
    subject: str,
    body: str,
    *,
    attachment_name: Optional[str] = None,
    attachment_bytes: Optional[bytes] = None,
    content_type: str = "application/json",
    html: Optional[str] = None,
    inline_attachment: bool = True,
) -> None:
    """Deliver one message, or raise.

    Prefers the capability broker (AgentMail) when it is configured, because
    that path keeps the key out of this process; falls back to SMTP.

    `inline_attachment=False` is for a caller that has already rendered the
    report into the body: repeating it as a JSON block makes the email longer
    without making it clearer. SMTP still attaches it, because an SMTP client
    can open a file and the body may be a summary.

    Raises:
        MailerNotConfiguredError when neither path is configured.
        AgentMailError / smtplib.SMTPException / OSError when delivery fails.
    """
    from src.scheduler.agentmail import configured as agentmail_configured
    from src.scheduler.agentmail import send_via_agentmail

    if agentmail_configured():
        await send_via_agentmail(
            to,
            subject,
            body,
            attachment_name=attachment_name if inline_attachment else None,
            attachment_bytes=attachment_bytes if inline_attachment else None,
            html=html or (body if content_type == "text/html" else None),
        )
        return

    settings = _smtp_settings()
    if not settings["host"]:
        raise MailerNotConfiguredError(
            "no mailer configured — set SMTP_HOST, or AGENTMAIL_INBOX with "
            "AGENTMAIL_VAULT_* so the broker injects the key"
        )
    if not to:
        raise ValueError("send_email needs a recipient")
    await asyncio.to_thread(
        _send_blocking,
        settings,
        to,
        subject,
        body,
        attachment_name,
        attachment_bytes,
        content_type,
        html,
    )


# ---------------------------------------------------------------------------
# Schedule arithmetic
# ---------------------------------------------------------------------------

VALID_SCHEDULES = ("daily", "weekly", "monthly", "quarterly")


def add_months(moment: datetime, months: int) -> datetime:
    """Add calendar months, clamping the day (31 Jan + 1 month = 28/29 Feb)."""
    month_index = moment.month - 1 + months
    year = moment.year + month_index // 12
    month = month_index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def next_run_after(schedule: str, after: datetime) -> datetime:
    """The first run strictly after ``after`` for this recurrence."""
    if schedule == "daily":
        return after + timedelta(days=1)
    if schedule == "weekly":
        return after + timedelta(days=7)
    if schedule == "monthly":
        return add_months(after, 1)
    if schedule == "quarterly":
        return add_months(after, 3)
    raise ValueError(
        f"Unknown schedule '{schedule}'; must be one of {', '.join(VALID_SCHEDULES)}"
    )


def period_for(schedule: str, now: datetime) -> tuple:
    """The reporting window that just closed, as (start_date, end_date).

    A scheduled report describes the period that ended, not the one that is
    running: a monthly schedule created in November reports October.
    """
    today = now.date()
    if schedule == "daily":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if schedule == "weekly":
        end = today - timedelta(days=1)
        return end - timedelta(days=6), end
    if schedule == "monthly":
        first_of_this = today.replace(day=1)
        end = first_of_this - timedelta(days=1)
        return end.replace(day=1), end
    if schedule == "quarterly":
        quarter_start_month = 3 * ((today.month - 1) // 3) + 1
        first_of_this_quarter = today.replace(
            month=quarter_start_month, day=1
        )
        end = first_of_this_quarter - timedelta(days=1)
        start = add_months(first_of_this_quarter, -3)
        return start, end
    raise ValueError(
        f"Unknown schedule '{schedule}'; must be one of {', '.join(VALID_SCHEDULES)}"
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
