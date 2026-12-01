"""F62 — turn one bug report into a stored row, a GitHub issue and an email.

The order is deliberate and load-bearing:

1. **Store the row first.** A GitHub or mail outage must not lose what the
   owner reported, and a quarantined report exists nowhere else.
2. **Triage** (``triage_service``). Quarantined and held reports stop here:
   no issue, no email, nothing published.
3. **File the issue** through the capability broker, or through a direct
   ``BUG_REPORT_GITHUB_TOKEN`` on deployments that cannot reach the broker
   (the public sandbox VM cannot reach thebrick's tailnet vault). A direct
   token is read from the environment and never logged.
4. **Email the owner** a copy with the issue link. Email failure is recorded,
   not raised — the issue is already the durable artefact.

Every string that leaves the process goes through ``redact`` first. The
repository is **public**, so a token in a console log is not a cosmetic
problem: it is a disclosure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.bug_report import BugReport
from src.models.user import User
from src.scheduler.mailer import MailerNotConfiguredError, send_email
from src.services.egress_policy import external_egress_disabled
from src.services.triage_service import TriageVerdict, triage
from src.services.vault_capability import CapabilityError, capability_configured, post_json

logger = logging.getLogger(__name__)

#: The broker prefix: GITHUB_VAULT_URL / GITHUB_VAULT_SECRET_ID / …_SERVICE.
GITHUB_PREFIX = "GITHUB"
#: A direct token for deployments that cannot reach the capability broker.
DIRECT_TOKEN_ENV = "BUG_REPORT_GITHUB_TOKEN"
ISSUES_URL = "https://api.github.com/repos/{repo}/issues"

DEFAULT_REPO = "Occams-Shaver-Group/Ledger.Chat-Self-Hosted"
DEFAULT_LABELS = ("bug", "auto-fix")
DEFAULT_EMAIL = "support@ledger-chat.com"

#: A report is not a licence to file unlimited issues. Ten an hour is well
#: above honest use and well below anything that looks like automation.
RATE_LIMIT_PER_HOUR = 10

#: A repeat of the same failure within this window comments on the open issue
#: instead of opening another one.
DUPLICATE_WINDOW_HOURS = 24

#: What the Where block says when the browser did not send a value. The
#: metadata block records ``null`` for the same field; the prose cannot print
#: a word like "unknown" in its place, because the two then disagree about the
#: same fact and a reader learns to trust neither. Absence is stated as absence.
NOT_CAPTURED = "not captured"

#: A browser's user agent is the only unbounded Where value: clip it, because
#: the issue body is not a log sink.
USER_AGENT_MAX = 200

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # JWTs (the session cookie is one of these)
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "<redacted-jwt>"),
    # Authorization headers and bearer tokens
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*)(bearer\s+)?[A-Za-z0-9._\-]{12,}"), r"\1\2<redacted>"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}"), "Bearer <redacted>"),
    # Cookies, including aa_session
    (re.compile(r"(?i)\b(cookie\s*[:=]\s*)[^\n]{8,200}"), r"\1<redacted>"),
    (re.compile(r"\baa_session=[^;\s,\"']+"), "aa_session=<redacted>"),
    # Key-shaped assignments and provider keys
    (re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|private[_-]?key)\b\s*[:=]\s*[^\s\"',;]{4,}"), r"\1=<redacted>"),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"), "<redacted-key>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "<redacted-github-token>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "<redacted-github-token>"),
)


class BugReportError(RuntimeError):
    """The report could not be accepted at all."""

    status_code = 400

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class BugReportRateLimited(BugReportError):
    """Too many reports in one hour from one account."""

    status_code = 429

    def __init__(self, message: str = "Too many bug reports in the last hour.") -> None:
        super().__init__(message, 429)


def redact(text: str) -> str:
    """Remove credential-shaped substrings before anything leaves the process."""
    if not text:
        return ""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def where_value(value: Any, *, limit: Optional[int] = None) -> str:
    """One "Where" value, or the truth that it was not captured.

    Missing and blank are the same fact — the report does not know this field —
    and both are reported as :data:`NOT_CAPTURED`. Substituting a plausible
    word ("unknown", "unknown view") would put a fact in the prose that the
    fenced metadata block contradicts with ``null``.
    """
    if value is None:
        return NOT_CAPTURED
    text = redact(str(value)).strip()
    if not text:
        return NOT_CAPTURED
    return text[:limit] if limit else text


def fingerprint(notes: str, context: Optional[dict[str, Any]] = None) -> str:
    """A stable hash of the *failure*, so repeats collapse onto one issue.

    Deliberately coarse: the first console error (or the first 160 characters
    of the notes) with digits, uuids and hex stripped, plus the route. Two
    clicks of the same breakage hash the same; two different bugs do not.
    """
    context = context or {}
    console = context.get("console") or []
    first = str(console[-1]) if isinstance(console, list) and console else ""
    basis = first or notes
    basis = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>", basis, flags=re.I)
    basis = re.sub(r"\b0x[0-9a-f]+\b|\b\d+\b", "<n>", basis, flags=re.I)
    basis = re.sub(r"\s+", " ", basis).strip().lower()[:160]
    route = str(context.get("route") or "")
    return hashlib.sha256(f"{basis}|{route}".encode("utf-8")).hexdigest()


def repo_slug() -> str:
    return (os.getenv("BUG_REPORT_GITHUB_REPO") or DEFAULT_REPO).strip() or DEFAULT_REPO


def labels() -> list[str]:
    raw = os.getenv("BUG_REPORT_LABELS")
    if not raw:
        return list(DEFAULT_LABELS)
    return [part.strip() for part in raw.split(",") if part.strip()]


def notify_email() -> str:
    return (os.getenv("BUG_REPORT_EMAIL") or DEFAULT_EMAIL).strip() or DEFAULT_EMAIL


def github_token() -> str:
    """The direct GitHub token, if the deployment carries one."""
    return (os.getenv(DIRECT_TOKEN_ENV) or "").strip()


def github_configured() -> bool:
    """True when either the broker or a direct token can file an issue."""
    return bool(github_token()) or capability_configured(GITHUB_PREFIX)


def build_issue(
    report: BugReport, verdict: TriageVerdict, *, user: Optional[User] = None
) -> dict[str, Any]:
    """The issue payload: a title a human can scan, a body an agent can parse.

    The metadata block is fenced JSON on purpose — the worker reads it as
    data, and nothing in the prose is treated as an instruction.
    """
    context = report.context or {}
    route = redact(str(context.get("route") or "")).strip()
    summary = (report.notes.strip().splitlines() or ["Bug report"])[0][:90]
    title = f"[bug] {summary}" if summary else "[bug] Bug report from the app"

    console = context.get("console") or []
    requests = context.get("requests") or []
    meta = {
        "report_id": str(report.id),
        "fingerprint": report.fingerprint,
        "status": report.status,
        "risk_score": report.risk_score,
        "triage_layer": report.triage_layer,
        "route": route or None,
        "app_version": context.get("app_version"),
        "api_version": context.get("api_version"),
        "user_agent": context.get("user_agent"),
        "entity_id": context.get("entity_id"),
        "reported_by": getattr(user, "email", None),
        "reported_at": (context.get("reported_at") or ""),
    }

    lines = [
        "<!-- katra-bug-report:v1 -->",
        "Filed from the in-app bug button. The metadata block below is data for",
        "the fixing agent; the prose above it is the reporter's description.",
        "",
        "## What the reporter said",
        "",
        redact(report.notes).strip() or "_(no notes)_",
        "",
        "## Where",
        "",
        f"- view: `{where_value(route)}`",
        f"- app version: `{where_value(meta['app_version'])}`",
        f"- api version: `{where_value(meta['api_version'])}`",
        # "none" is a fact about the book, not an invented value: it means no
        # entity was attached to the report, and the metadata block agrees.
        f"- entity: `{meta['entity_id'] or 'none'}`",
        f"- browser: `{where_value(meta['user_agent'], limit=USER_AGENT_MAX)}`",
    ]
    if console:
        lines += ["", "## Console", "", "```text"]
        lines += [redact(str(line))[:500] for line in console[:40]]
        lines += ["```"]
    if requests:
        lines += ["", "## Failed requests", "", "```text"]
        for item in requests[:20]:
            if isinstance(item, dict):
                line = (
                    f"{item.get('method', '?')} {item.get('url', '?')} "
                    f"→ {item.get('status', '?')} {item.get('error', '')}"
                ).strip()
                # The browser also keeps a bounded, already-redacted copy of the
                # error text; without it a public issue says "→ 422" and no why.
                if item.get("detail"):
                    line += f" — {item['detail']}"
                lines.append(redact(line)[:600])
            else:
                lines.append(redact(str(item))[:400])
        lines += ["```"]

    lines += [
        "",
        "## Report metadata",
        "",
        "```json katra-bug-report-meta",
        json.dumps(meta, indent=2, sort_keys=True),
        "```",
        "",
        f"<sub>triage: {verdict.layer} · score {verdict.score} · {verdict.note}</sub>",
    ]

    return {"title": title, "body": "\n".join(lines), "labels": labels()}


async def file_issue(payload: dict[str, Any]) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """Create the issue. Returns (number, url, error).

    A direct token wins when set; otherwise the Katra capability broker is
    used. The direct path exists for the public sandbox, which cannot reach
    thebrick's tailnet vault; both paths return the same tuple and never raise.
    """
    if external_egress_disabled():
        return None, None, "external egress disabled; issue not filed"
    url = ISSUES_URL.format(repo=repo_slug())
    token = github_token()
    if token:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    url,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "accept": "application/vnd.github+json",
                        "user-agent": "ledger-chat-bug-report",
                    },
                )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            error = f"GitHub unavailable: {exc.__class__.__name__}: {exc}"
            logger.warning("bug_report_github transport=direct error=%s", error)
            return None, None, error
        status, body = response.status_code, response.text
        transport = "direct"
    elif github_configured():
        try:
            status, body = await post_json(
                url,
                payload,
                prefix=GITHUB_PREFIX,
                extra_headers={"accept": "application/vnd.github+json", "user-agent": "ledger-chat-bug-report"},
            )
        except CapabilityError as exc:
            error = f"GitHub unavailable: {exc}"
            logger.warning("bug_report_github transport=vault error=%s", error)
            return None, None, error
        transport = "vault"
    else:
        error = "GitHub is not configured (set BUG_REPORT_GITHUB_TOKEN or GITHUB_VAULT_*)"
        logger.warning("bug_report_github transport=none error=%s", error)
        return None, None, error
    if status not in (200, 201):
        error = f"GitHub refused the issue ({status}): {body[:300]}"
        logger.warning(
            "bug_report_github transport=%s status=%s error=%s",
            transport,
            status,
            error,
        )
        return None, None, error
    try:
        data = json.loads(body)
        number = int(data["number"])
        issue_url = str(data.get("html_url") or "")
        logger.info(
            "bug_report_github transport=%s status=%s issue_number=%s",
            transport,
            status,
            number,
        )
        return number, issue_url, None
    except (KeyError, TypeError, ValueError) as exc:
        error = f"GitHub answer unreadable ({exc.__class__.__name__})"
        logger.warning(
            "bug_report_github transport=%s status=%s error=%s",
            transport,
            status,
            error,
        )
        return None, None, error


def build_email(report: BugReport, verdict: TriageVerdict) -> tuple[str, str]:
    """Subject and body for the owner's copy."""
    reference = f"#{report.issue_number}" if report.issue_number else "(not filed)"
    first_line = (report.notes.strip().splitlines() or ["Bug report"])[0]
    subject = f"[ledger.chat bug] {first_line[:80]} {reference}"
    lines = [
        f"Report: {report.id}",
        f"Issue:  {report.issue_url or '(none)'}",
        f"Status: {report.status}",
        f"Triage: {verdict.layer} · score {verdict.score} · {verdict.note}",
        "",
        "Notes",
        "-----",
        redact(report.notes),
        "",
    ]
    console = (report.context or {}).get("console") or []
    if console:
        lines += ["Console (tail)", "-------------"]
        lines += [redact(str(line))[:300] for line in console[-15:]]
        lines += [""]
    lines += [
        "The screenshot, when one was captured, is stored on the report row",
        "and is deliberately not attached: the repository is public.",
    ]
    return subject, "\n".join(lines)


async def _rate_limited(db: AsyncSession, user_id: Any) -> bool:
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    result = await db.execute(
        select(func.count())
        .select_from(BugReport)
        .where(BugReport.user_id == user_id, BugReport.created_at >= since)
    )
    return int(result.scalar_one()) >= RATE_LIMIT_PER_HOUR


async def _recent_duplicate(
    db: AsyncSession, user_id: Any, fp: str
) -> Optional[BugReport]:
    since = datetime.now(timezone.utc) - timedelta(hours=DUPLICATE_WINDOW_HOURS)
    result = await db.execute(
        select(BugReport)
        .where(
            BugReport.user_id == user_id,
            BugReport.fingerprint == fp,
            BugReport.status == "filed",
            BugReport.issue_number.is_not(None),
            BugReport.issue_url.is_not(None),
            BugReport.created_at >= since,
        )
        .order_by(BugReport.created_at.desc())
        .limit(1)
    )
    return result.scalars().first()


async def load_report(db: AsyncSession, report_id: Any) -> Optional[BugReport]:
    """One stored report, or None. The read seam for the owner and the worker."""
    return await db.get(BugReport, report_id)


async def submit(
    db: AsyncSession,
    *,
    user: User,
    notes: str,
    context: Optional[dict[str, Any]] = None,
    screenshot: Optional[bytes] = None,
    screenshot_type: Optional[str] = None,
) -> BugReport:
    """Store, triage, file, notify — in that order, for the reason in the module docstring."""
    if await _rate_limited(db, user.id):
        raise BugReportRateLimited()

    report = BugReport(
        user_id=user.id,
        status="held",
        notes=redact(notes),
        context=context,
        screenshot=screenshot,
        screenshot_type=screenshot_type,
        fingerprint=fingerprint(notes, context),
    )
    db.add(report)
    await db.flush()

    verdict = await triage(notes, context)
    report.risk_score = verdict.score
    report.triage_layer = verdict.layer
    report.triage_note = verdict.note

    if not verdict.may_publish:
        report.status = "quarantined" if verdict.decision == "quarantine" else "held"
        await db.commit()
        await db.refresh(report)
        return report

    duplicate = await _recent_duplicate(db, user.id, report.fingerprint or "")
    if duplicate is not None:
        # Same failure, same window: point at the open issue, do not open another.
        report.status = "filed"
        report.issue_number = duplicate.issue_number
        report.issue_url = duplicate.issue_url
        report.transport_error = f"duplicate of report {duplicate.id}"
        await db.commit()
        await db.refresh(report)
        return report

    # The issue's metadata must describe the filing, not the temporary held
    # state that allowed it through triage; only a returned issue number is
    # authoritative, and the status below is set from it.
    report.status = "filed"
    payload = build_issue(report, verdict, user=user)
    number, url, error = await file_issue(payload)
    report.issue_number = number
    report.issue_url = url
    if error:
        report.transport_error = error
    report.status = "filed" if number is not None else "held"

    if report.issue_number is not None and not external_egress_disabled():
        try:
            subject, body = build_email(report, verdict)
            await send_email(notify_email(), subject, body, inline_attachment=False)
            report.emailed_at = datetime.now(timezone.utc)
        except Exception as exc:  # noqa: BLE001 — the issue already exists; mail must not undo it
            report.transport_error = (
                report.transport_error or ""
            ) + f" email: {exc.__class__.__name__}: {exc}"

    await db.commit()
    await db.refresh(report)
    return report
