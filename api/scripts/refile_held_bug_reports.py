"""Re-file held bug reports that never reached GitHub.

Run inside accounting-api after BUG_REPORT_GITHUB_TOKEN is set:
    python -m scripts.refile_held_bug_reports

Held reports with no issue number that were triaged clean (a score below the
quarantine threshold) are the ones a transport outage stranded. A report
whose triage never ran (no score) or was quarantined is never touched.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from sqlalchemy import select

from src.config.database import get_session_factory
from src.models.bug_report import BugReport
from src.models.user import User
from src.services.bug_report_service import build_issue, file_issue, github_configured
from src.services.triage_service import QUARANTINE_AT


async def main() -> int:
    if not github_configured():
        print("GitHub is not configured; set BUG_REPORT_GITHUB_TOKEN first.")
        return 1

    async with get_session_factory()() as db:
        rows = (
            await db.execute(
                select(BugReport)
                .where(
                    BugReport.status == "held",
                    BugReport.issue_number.is_(None),
                    BugReport.risk_score.is_not(None),
                    BugReport.risk_score < QUARANTINE_AT,
                )
                .order_by(BugReport.created_at.desc())
            )
        ).scalars().all()

        if not rows:
            print("No held reports without an issue number.")
            return 0

        seen: dict[str, SimpleNamespace] = {}
        for report in rows:
            seen_key = report.fingerprint or f"id:{report.id}"
            first = seen.get(seen_key)
            if first is not None:
                report.status = "filed"
                report.issue_number = first.issue_number
                report.issue_url = first.issue_url
                report.transport_error = f"duplicate of report {first.id}"
                await db.commit()
                print(
                    f"{report.id} status={report.status} "
                    f"issue={report.issue_number or '-'} "
                    f"error={report.transport_error}"
                )
                continue

            verdict = SimpleNamespace(
                decision="file",
                score=report.risk_score,
                layer=report.triage_layer or "unknown",
                note=report.triage_note or "",
            )
            body_report = SimpleNamespace(
                id=report.id,
                notes=report.notes,
                context=report.context,
                fingerprint=report.fingerprint,
                risk_score=report.risk_score,
                triage_layer=report.triage_layer,
                status="filed",
            )
            user = await db.get(User, report.user_id)
            previous_error = report.transport_error
            number, url, error = await file_issue(
                build_issue(body_report, verdict, user=user)
            )
            if number is not None:
                report.status = "filed"
                report.issue_number = number
                report.issue_url = url
                report.transport_error = (
                    f"re-filed; previous: {previous_error}"
                    if previous_error
                    else None
                )
                seen[seen_key] = SimpleNamespace(
                    id=report.id, issue_number=number, issue_url=url
                )
            else:
                report.transport_error = error
            await db.commit()
            print(
                f"{report.id} status={report.status} "
                f"issue={report.issue_number or '-'} "
                f"error={report.transport_error or '-'}"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
