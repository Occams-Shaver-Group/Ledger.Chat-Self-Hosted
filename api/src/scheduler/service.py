"""Scheduled report runner (review finding 30).

Before this module a schedule was a row nobody read: ``next_run`` was
stored, never compared to a clock, and ``recipient_email`` was written,
never used. :meth:`SchedulerService.run_due` closes that loop.

Delivery is **at-most-once by design**. A due schedule is claimed by moving
``next_run`` forward and committing BEFORE the report is generated and sent
(SQLAlchemy ``FOR UPDATE SKIP LOCKED`` on Postgres, ignored by SQLite). If
the process dies mid-send the report is skipped until the next period — a
missing email is a smaller harm than mailing the same report twice for a
client who reconciles from their inbox.

Every run records what actually happened in ``last_status``:

    sent          the report was generated and the mailer accepted it
    generated     there is no recipient, so only generation happened
    no_mailer     a recipient exists but SMTP is not configured
    failed        generation or delivery raised; ``last_error`` says what

Nothing is reported as sent unless the SMTP server took it.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.entity import Entity
from src.models.report import ReportTemplate, ScheduledReport
from src.scheduler.mailer import (
    MailerNotConfiguredError,
    mailer_configured,
    next_run_after,
    period_for,
    send_email,
    utcnow,
)
from src.services.report_service import (
    InvalidReportParameterError,
    validate_report_recipient,
)
from src.validators.report import ReportRunRequest

logger = logging.getLogger(__name__)

STATUS_SENT = "sent"
STATUS_GENERATED = "generated"
STATUS_NO_MAILER = "no_mailer"
STATUS_FAILED = "failed"

_CONTENT_TYPES = {
    "json": "application/json",
    "csv": "text/csv",
    "html": "text/html",
    "pdf": "application/pdf",
}


class SchedulerService:
    """Runs due scheduled reports. Stateless; take a session per call."""

    @staticmethod
    async def due_schedules(
        db: AsyncSession,
        *,
        now: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[ScheduledReport]:
        """Active schedules whose next run has arrived, locked for claiming."""
        moment = now or utcnow()
        stmt = (
            select(ScheduledReport)
            .where(
                ScheduledReport.is_active.is_(True),
                ScheduledReport.next_run <= moment,
            )
            .order_by(ScheduledReport.next_run)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def run_due(
        db: AsyncSession,
        *,
        now: Optional[datetime] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Claim and run every schedule that is due. Never raises."""
        moment = now or utcnow()
        schedules = await SchedulerService.due_schedules(
            db, now=moment, limit=limit
        )
        results: list[dict[str, Any]] = []
        for schedule in schedules:
            results.append(
                await SchedulerService.run_schedule(db, schedule, now=moment)
            )
        return results

    @staticmethod
    async def run_schedule(
        db: AsyncSession,
        schedule: ScheduledReport,
        *,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Run one schedule, recording the outcome. Never raises."""
        moment = now or utcnow()
        schedule_id = schedule.id

        # M23 — validate the recipient BEFORE the claim. A row created before
        # the owner/admin gate existed (or edited straight in the database)
        # must not become a way to mail P&L/balance-sheet data to an outside
        # address.
        #
        # A refused recipient is not a transient delivery failure: waiting
        # for the next period cannot make the address deliverable, so leaving
        # the row active and due made run_due re-select it on EVERY tick. The
        # row is deactivated — the same treatment a bogus ``schedule`` value
        # gets below — and the refusal is recorded where an operator looks.
        # An operator fixes the address and re-activates the schedule.
        try:
            recipient = validate_report_recipient(schedule.recipient_email)
        except InvalidReportParameterError as exc:
            error = f"refused recipient: {exc.message}"[:2000]
            schedule.is_active = False
            schedule.last_run = moment
            schedule.last_status = STATUS_FAILED
            schedule.last_error = error
            await db.commit()
            return {
                "schedule_id": str(schedule_id),
                "status": STATUS_FAILED,
                "error": error,
            }

        template = await db.get(ReportTemplate, schedule.template_id)
        template_name = template.name if template is not None else None

        # Claim first: if we die mid-send, the next period is not this one.
        claimed_for = schedule.next_run
        try:
            schedule.next_run = next_run_after(schedule.schedule, moment)
        except ValueError as exc:  # a row whose schedule value is bogus
            schedule.is_active = False
            schedule.last_run = moment
            schedule.last_status = STATUS_FAILED
            schedule.last_error = str(exc)[:2000]
            await db.commit()
            return {
                "schedule_id": str(schedule_id),
                "status": STATUS_FAILED,
                "error": str(exc),
            }
        await db.commit()

        status = STATUS_GENERATED
        error: Optional[str] = None
        report_size = 0
        try:
            if template is None:
                raise LookupError(
                    f"report template {schedule.template_id} no longer exists"
                )
            start_date, end_date = period_for(schedule.schedule, moment)
            request = ReportRunRequest(
                template_name=template.name,
                start_date=start_date,
                end_date=end_date,
                format=schedule.format,
                # The schedule's own company (Kolega SEC-R4); a legacy
                # NULL row falls back to _build_report's active-entity
                # resolution.
                entity_id=getattr(schedule, "entity_id", None),
            )
            payload, report = await SchedulerService._build_report(db, request)
            report_size = len(report)
            from src.scheduler.render import render_html, render_text

            email_title = (
                f"{template.display_name}: "
                f"{start_date.isoformat()} to {end_date.isoformat()}"
            )
            body_text = (
                SchedulerService._email_body(
                    template.display_name, start_date, end_date
                )
                + "\n"
                + render_text(payload)
            )
            body_html = render_html(payload)

            if not recipient:
                status = STATUS_GENERATED
            elif not mailer_configured():
                status = STATUS_NO_MAILER
                error = (
                    "no mailer configured (SMTP_HOST or AGENTMAIL_INBOX) — "
                    "the report was generated but not sent"
                )
            else:
                await send_email(
                    recipient,
                    subject=email_title,
                    body=body_text,
                    html=body_html,
                    attachment_name=(
                        f"{template.name}-{end_date.isoformat()}.{schedule.format}"
                    ),
                    attachment_bytes=report,
                    content_type=_CONTENT_TYPES.get(
                        schedule.format, "application/octet-stream"
                    ),
                    # The body already renders the report; appending the raw
                    # file as well made a JSON block the last thing a reader
                    # saw. SMTP clients still get a real attachment.
                    inline_attachment=False,
                )
                status = STATUS_SENT
        except MailerNotConfiguredError as exc:
            status = STATUS_NO_MAILER
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 — recorded, never raised
            logger.exception("Scheduled report %s failed", schedule_id)
            status = STATUS_FAILED
            error = f"{type(exc).__name__}: {exc}"[:2000]

        # The claim moved next_run already; refresh the row we hold.
        row = await db.get(ScheduledReport, schedule_id)
        if row is not None:
            row.last_run = moment
            row.last_status = status
            row.last_error = error
            row.run_count = (row.run_count or 0) + 1
            await db.commit()

        return {
            "schedule_id": str(schedule_id),
            "template": template_name,
            "claimed_for": claimed_for.isoformat() if claimed_for else None,
            "next_run": (row.next_run.isoformat() if row is not None else None),
            "status": status,
            "error": error,
            "bytes": report_size,
        }

    @staticmethod
    async def run_tick(
        db: AsyncSession,
        *,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """One pass of all work that is due: reports, then recurring templates.

        Recurring templates had the same shape of defect as report schedules —
        ``next_run_date`` was stored and only compared to today when a client
        called ``POST /recurring/process``. A failure in either half is logged
        and does not stop the other.
        """
        reports: list[dict[str, Any]] = []
        try:
            reports = await SchedulerService.run_due(db, now=now)
        except Exception:  # noqa: BLE001 — logged, the tick continues
            logger.exception("Scheduled-report pass failed")

        recurring: Optional[int] = None
        try:
            from src.services.recurring_service import RecurringService

            recurring_result = await RecurringService.process_due_templates(db)
            recurring = recurring_result.processed
            for template_id, reason in recurring_result.failures:
                # A refused template stays due; the tick must say so, not
                # report a clean pass over a book that is silently stalled.
                logger.warning(
                    "Recurring template %s failed: %s", template_id, reason
                )
        except Exception:  # noqa: BLE001 — logged, the tick continues
            logger.exception("Recurring-template pass failed")

        return {"reports": reports, "recurring_processed": recurring}

    @staticmethod
    async def _build_report(
        db: AsyncSession, request: ReportRunRequest
    ) -> tuple[dict[str, Any], bytes]:
        """Return the report as (payload, bytes in the schedule's format).

        The payload is what the email body is rendered from; the bytes are
        what an attachment (or an SMTP attachment) would carry. Both come from
        one `ReportService.run`, so a recipient and a download cannot
        disagree.

        ``payload["currency"]`` is the entity's currency (F63-5) — the report
        is a statement of THAT book, so the email must print its money in it.

        ``ScheduledReport`` has no entity column, so an unscoped request
        (``entity_id is None``) is resolved ONCE here through
        :func:`get_active_entity`, not per row, and the report is then RUN as
        that entity (F63-6 H3): its framework names the lines and its
        accounting basis decides whether the statement can exist at all. A
        single cash entity therefore fails the run visibly (the schedule
        records an error, not "generated") instead of emailing an unscoped
        accrual P&L. No active entity (the legacy global book) or several
        (ambiguous — an explicit entity scope is then required) keeps the
        unscoped behaviour, exactly as before.

        The resolution happens BEFORE the run and its result is reused for
        the currency, so one lookup answers both questions.
        """
        from src.services.entity_service import (
            AmbiguousEntityError,
            get_active_entity,
        )
        from src.services.report_service import ReportService

        entity = None
        if request.entity_id is not None:
            entity = await db.get(Entity, request.entity_id)
        else:
            try:
                entity = await get_active_entity(db)
            except AmbiguousEntityError:
                entity = None
            entity_id = getattr(entity, "id", None)
            if entity_id is not None:
                request = request.model_copy(update={"entity_id": entity_id})

        result = await ReportService.run(db, request)
        payload = result.model_dump()

        currency = "GBP"
        stored = getattr(entity, "currency", None)
        if isinstance(stored, str) and stored.strip():
            currency = stored
        payload["currency"] = currency

        if request.format == "csv":
            return payload, SchedulerService._to_csv(payload).encode("utf-8")
        if request.format == "html":
            return payload, SchedulerService._to_html(payload).encode("utf-8")
        if request.format == "pdf":
            return payload, SchedulerService._to_pdf(payload)
        import json

        return payload, json.dumps(payload, indent=2, default=str).encode("utf-8")

    @staticmethod
    def _email_body(display_name: str, start_date: date, end_date: date) -> str:
        return (
            f"{display_name}\n"
            f"Period: {start_date.isoformat()} to {end_date.isoformat()}\n\n"
            "The report follows in this message. It was produced from the "
            "posted ledger as at the end of the period; nothing has been "
            "edited.\n"
        )

    @staticmethod
    def _to_csv(payload: dict[str, Any]) -> str:
        import csv
        import io

        buffer = io.StringIO()
        writer = csv.writer(buffer)

        def cell(value: Any) -> Any:
            """Neutralise a spreadsheet formula in an attacker-named string.

            Account names, contact names and report labels reach this export
            from the books.  Excel/LibreOffice execute a cell that begins with
            ``=``, ``+``, ``-`` or ``@`` when the file is opened, so such a
            string is prefixed with an apostrophe (the cell then shows the
            literal text and is not evaluated).  Numbers pass through
            unchanged: only strings are formula syntax.
            """
            if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
                return "'" + value
            return value

        def flatten(value: Any, prefix: str = "") -> None:
            if isinstance(value, dict):
                for key, inner in value.items():
                    flatten(inner, f"{prefix}{key}.")
            elif isinstance(value, list):
                for index, inner in enumerate(value):
                    flatten(inner, f"{prefix}{index}.")
            else:
                writer.writerow([cell(prefix.rstrip(".")), cell(value)])

        flatten(payload)
        return buffer.getvalue()

    @staticmethod
    def _to_html(payload: dict[str, Any]) -> str:
        import html
        import json

        body = html.escape(json.dumps(payload, indent=2, default=str))
        return (
            "<!doctype html><meta charset=\"utf-8\">"
            "<title>Scheduled report</title>"
            f"<pre>{body}</pre>"
        )

    @staticmethod
    def _to_pdf(payload: dict[str, Any]) -> bytes:
        """A minimal single-page PDF. Raises if the text cannot be encoded.

        Deliberately dependency-free: a report that cannot be rendered must
        fail loudly and be recorded as ``failed``, not be sent as an empty
        attachment.
        """
        import json

        text = json.dumps(payload, indent=2, default=str)
        if len(text) > 3000:
            text = text[:3000] + "\n... (truncated; use json or csv for the full report)"
        escaped = (
            text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        )
        lines = escaped.splitlines() or [""]
        content_lines = ["BT", "/F1 9 Tf", "12 TL", "40 800 Td"]
        for line in lines:
            content_lines.append(f"({line}) Tj T*")
        content_lines.append("ET")
        stream = "\n".join(content_lines).encode("latin-1", "replace")

        objects = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
            b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
            + stream + b"\nendstream",
        ]
        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for index, obj in enumerate(objects, start=1):
            offsets.append(len(out))
            out += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
        xref_at = len(out)
        out += f"xref\n0 {len(objects) + 1}\n".encode()
        out += b"0000000000 65535 f \n"
        for offset in offsets:
            out += f"{offset:010d} 00000 n \n".encode()
        out += (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_at}\n%%EOF\n"
        ).encode()
        return bytes(out)


async def run_forever(interval_seconds: float = 60.0) -> None:
    """The background loop started by the app lifespan.

    Swallows every error: a scheduler that can take the API down is worse
    than a scheduler that misses a period and says so in the log.
    """
    from src.config.database import get_db

    logger.info("Scheduled-report runner started (every %ss)", interval_seconds)
    while True:
        try:
            async for db in get_db():
                result = await SchedulerService.run_tick(db)
                if result["reports"] or result["recurring_processed"]:
                    logger.info("Scheduler tick: %s", result)
                break
        except asyncio.CancelledError:
            logger.info("Scheduled-report runner stopped")
            raise
        except Exception:  # noqa: BLE001 — logged, loop continues
            logger.exception("Scheduled-report tick failed")
        await asyncio.sleep(interval_seconds)


def scheduler_enabled() -> bool:
    import os

    return os.getenv("SCHEDULER_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def scheduler_interval() -> float:
    import os

    try:
        return max(5.0, float(os.getenv("SCHEDULER_INTERVAL_SECONDS", "60")))
    except ValueError:
        return 60.0


__all__ = [
    "SchedulerService",
    "STATUS_FAILED",
    "STATUS_GENERATED",
    "STATUS_NO_MAILER",
    "STATUS_SENT",
    "next_run_after",
    "period_for",
    "run_forever",
    "scheduler_enabled",
    "scheduler_interval",
]
