"""Scheduled reports actually run and actually send (review finding 30).

Before this, ``scheduled_reports`` was a table nobody read: ``next_run`` was
written and never compared to a clock, ``recipient_email`` was stored and
never used. These tests pin the two properties that matter:

* a due row is CLAIMED (next_run moves and commits) before anything is sent,
  so a crash mid-send cannot mail the same report twice;
* the recorded outcome is honest — ``sent`` only when the mailer accepted
  the message, ``no_mailer`` when SMTP is unset, ``failed`` with the error.
"""

from __future__ import annotations

import smtplib
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.scheduler import mailer as mailer_module
from src.scheduler.mailer import (
    MailerNotConfiguredError,
    next_run_after,
    period_for,
    send_email,
)
from src.scheduler.service import (
    STATUS_FAILED,
    STATUS_GENERATED,
    STATUS_NO_MAILER,
    STATUS_SENT,
    SchedulerService,
)
from src.services.recurring_service import RecurringProcessResult

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _report_recipient_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduler tests use example.com recipients under the allowlist."""
    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com")


# ---------------------------------------------------------------------------
# schedule arithmetic
# ---------------------------------------------------------------------------

def test_next_run_daily_weekly_monthly_quarterly() -> None:
    assert next_run_after("daily", NOW).day == 29
    assert next_run_after("weekly", NOW).day == 5
    assert next_run_after("monthly", NOW).month == 12
    assert next_run_after("quarterly", NOW).month == 2
    assert next_run_after("quarterly", NOW).year == 2027


def test_next_run_clamps_a_short_month() -> None:
    jan_31 = datetime(2027, 1, 31, 9, 0, tzinfo=timezone.utc)
    assert next_run_after("monthly", jan_31).date() == date(2027, 2, 28)


def test_unknown_schedule_is_refused() -> None:
    with pytest.raises(ValueError, match="Unknown schedule"):
        next_run_after("fortnightly", NOW)


def test_period_for_monthly_is_the_month_that_ended() -> None:
    # 2026-11-28: the month that ended is October, not the one running.
    assert period_for("monthly", NOW) == (date(2026, 10, 1), date(2026, 10, 31))


def test_period_for_quarterly_is_the_quarter_that_ended() -> None:
    # 2026-11-28 sits in Q4, so the closed quarter is Jul-Sep.
    assert period_for("quarterly", NOW) == (date(2026, 7, 1), date(2026, 9, 30))


def test_period_for_daily_and_weekly_end_yesterday() -> None:
    assert period_for("daily", NOW) == (date(2026, 11, 27), date(2026, 11, 27))
    assert period_for("weekly", NOW) == (date(2026, 11, 21), date(2026, 11, 27))


# ---------------------------------------------------------------------------
# the mailer
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mailer_refuses_loudly_when_smtp_is_unset(monkeypatch) -> None:
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    with pytest.raises(MailerNotConfiguredError):
        await send_email("owner@example.com", "Report", "body")


@pytest.mark.asyncio
async def test_mailer_sends_with_attachment_over_starttls(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USERNAME", "bot")
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    monkeypatch.setenv("SMTP_SECURITY", "starttls")

    smtp = MagicMock()
    with patch.object(mailer_module.smtplib, "SMTP", return_value=smtp) as ctor:
        await send_email(
            "owner@example.com",
            "P&L November",
            "attached",
            attachment_name="pl.json",
            attachment_bytes=b"{}",
        )

    ctor.assert_called_once()
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("bot", "secret")
    message = smtp.send_message.call_args.args[0]
    assert message["To"] == "owner@example.com"
    attachments = list(message.iter_attachments())
    assert [part.get_filename() for part in attachments] == ["pl.json"]


# ---------------------------------------------------------------------------
# run_schedule
# ---------------------------------------------------------------------------

def _schedule(**overrides):
    defaults = {
        "id": uuid.uuid4(),
        "template_id": uuid.uuid4(),
        "schedule": "monthly",
        "next_run": NOW,
        "recipient_email": "owner@example.com",
        "format": "json",
        "is_active": True,
        "created_at": NOW,
        "last_run": None,
        "last_status": None,
        "last_error": None,
        "run_count": 0,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _db(template, schedule):
    db = AsyncMock()
    db.add = MagicMock()

    async def _get(model, key):  # noqa: ANN001
        from src.models.report import ReportTemplate, ScheduledReport

        if model is ReportTemplate:
            return template
        if model is ScheduledReport:
            return schedule
        return None

    db.get = AsyncMock(side_effect=_get)
    return db


def _template():
    return SimpleNamespace(
        id=uuid.uuid4(), name="profit_and_loss", display_name="Profit & Loss"
    )


@pytest.mark.asyncio
async def test_a_due_report_is_claimed_before_it_is_sent() -> None:
    """next_run moves and commits first: at-most-once delivery."""
    schedule = _schedule()
    db = _db(_template(), schedule)

    with patch.object(
        SchedulerService, "_build_report", new_callable=AsyncMock,
                return_value=({"report_type": "profit_and_loss", "report": {}}, b"{}")
    ):
        await SchedulerService.run_schedule(db, schedule, now=NOW)

    # claimed for 2026-11-28, next run is December
    assert schedule.next_run.month == 12
    assert db.commit.await_count >= 1


@pytest.mark.asyncio
async def test_records_sent_only_when_the_mailer_accepted_it(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    schedule = _schedule()
    db = _db(_template(), schedule)

    with (
        patch.object(
            SchedulerService, "_build_report", new_callable=AsyncMock,
                return_value=({"report_type": "profit_and_loss", "report": {}}, b"{}")
        ),
        patch(
            "src.scheduler.service.send_email", new_callable=AsyncMock
        ) as mail,
    ):
        result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    mail.assert_awaited_once()
    assert result["status"] == STATUS_SENT
    assert schedule.last_status == STATUS_SENT
    assert schedule.run_count == 1


@pytest.mark.asyncio
async def test_records_no_mailer_when_smtp_is_unset(monkeypatch) -> None:
    monkeypatch.delenv("SMTP_HOST", raising=False)
    schedule = _schedule()
    db = _db(_template(), schedule)

    with patch.object(
        SchedulerService, "_build_report", new_callable=AsyncMock,
                return_value=({"report_type": "profit_and_loss", "report": {}}, b"{}")
    ):
        result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    assert result["status"] == STATUS_NO_MAILER
    assert "SMTP_HOST" in (schedule.last_error or "")


@pytest.mark.asyncio
async def test_without_a_recipient_it_generates_and_says_so(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    schedule = _schedule(recipient_email=None)
    db = _db(_template(), schedule)

    with patch.object(
        SchedulerService, "_build_report", new_callable=AsyncMock,
                return_value=({"report_type": "profit_and_loss", "report": {}}, b"{}")
    ):
        result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    assert result["status"] == STATUS_GENERATED


@pytest.mark.asyncio
async def test_a_failure_is_recorded_not_raised(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    schedule = _schedule()
    db = _db(_template(), schedule)

    with patch.object(
        SchedulerService,
        "_build_report",
        new_callable=AsyncMock,
        side_effect=RuntimeError("report blew up"),
    ):
        result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    assert result["status"] == STATUS_FAILED
    assert "report blew up" in (schedule.last_error or "")
    # the run was still counted and the next period still scheduled
    assert schedule.run_count == 1


@pytest.mark.asyncio
async def test_a_missing_template_fails_loudly_in_the_row(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    schedule = _schedule()
    db = _db(None, schedule)

    result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    assert result["status"] == STATUS_FAILED
    assert "template" in (schedule.last_error or "").lower()


@pytest.mark.asyncio
async def test_a_refused_recipient_stops_the_row_being_reselected(
    monkeypatch,
) -> None:
    """M23 — a refused recipient is permanent, so it must leave the due set.

    Leaving the row ACTIVE and due made ``run_due`` run_schedule it on every
    tick: a refusal log every minute, forever, for an address that can never
    become deliverable. The row is deactivated and records why.
    """
    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com")
    schedule = _schedule(recipient_email="attacker@outside-mail.net")
    db = _db(_template(), schedule)

    result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    assert result["status"] == STATUS_FAILED
    assert "refused recipient" in (result["error"] or "")
    assert schedule.last_status == STATUS_FAILED
    assert "REPORT_RECIPIENT_ALLOWLIST" in (schedule.last_error or "")
    # due_schedules selects is_active rows only: deactivation stops the loop.
    assert schedule.is_active is False
    # Nothing was generated, mailed, or counted as a run.
    assert schedule.run_count == 0


# ---------------------------------------------------------------------------
# run_due
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_due_only_runs_what_the_claim_query_returned() -> None:
    due = _schedule()
    seen = []

    with (
        patch.object(
            SchedulerService,
            "due_schedules",
            new_callable=AsyncMock,
            return_value=[due],
        ) as query,
        patch.object(
            SchedulerService, "run_schedule", new_callable=AsyncMock
        ) as run,
    ):
        run.side_effect = lambda db, sched, now=None: seen.append(sched) or {"status": "sent"}
        results = await SchedulerService.run_due(AsyncMock(), now=NOW)

    query.assert_awaited_once()
    assert seen == [due]
    assert results == [{"status": "sent"}]


@pytest.mark.asyncio
async def test_smtp_refusal_is_a_failure_not_a_silent_success(monkeypatch) -> None:
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    schedule = _schedule()
    db = _db(_template(), schedule)

    with (
        patch.object(
            SchedulerService, "_build_report", new_callable=AsyncMock,
                return_value=({"report_type": "profit_and_loss", "report": {}}, b"{}")
        ),
        patch(
            "src.scheduler.service.send_email",
            new_callable=AsyncMock,
            side_effect=smtplib.SMTPException("relay denied"),
        ),
    ):
        result = await SchedulerService.run_schedule(db, schedule, now=NOW)

    assert result["status"] == STATUS_FAILED
    assert "relay denied" in (schedule.last_error or "")


# ---------------------------------------------------------------------------
# the tick runs both kinds of due work
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_tick_runs_reports_and_recurring_templates() -> None:
    db = AsyncMock()
    with (
        patch.object(
            SchedulerService, "run_due", new_callable=AsyncMock, return_value=[]
        ),
        patch(
            "src.services.recurring_service.RecurringService.process_due_templates",
            new_callable=AsyncMock,
            return_value=RecurringProcessResult(processed=2),
        ) as recurring,
    ):
        result = await SchedulerService.run_tick(db)

    recurring.assert_awaited_once()
    assert result == {"reports": [], "recurring_processed": 2}


@pytest.mark.asyncio
async def test_a_recurring_failure_does_not_lose_the_report_result() -> None:
    db = AsyncMock()
    with (
        patch.object(
            SchedulerService,
            "run_due",
            new_callable=AsyncMock,
            return_value=[{"status": "sent"}],
        ),
        patch(
            "src.services.recurring_service.RecurringService.process_due_templates",
            new_callable=AsyncMock,
            side_effect=RuntimeError("recurring blew up"),
        ),
    ):
        result = await SchedulerService.run_tick(db)

    assert result["reports"] == [{"status": "sent"}]
    assert result["recurring_processed"] is None
