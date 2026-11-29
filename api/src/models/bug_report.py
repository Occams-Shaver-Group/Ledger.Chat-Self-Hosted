"""SQLAlchemy model for BugReport — F62 in-app bug reporting.

One row per report the owner submits from the bug button. The row is the
record of truth: it is written **before** anything leaves the process, so a
report survives a triage failure, a GitHub outage or a mail outage, and the
owner can always see what was sent.

Triage is stored, not re-derived: ``risk_score`` and ``triage_layer`` are what
the decision was made on, so a threshold change can be evaluated against the
reports already collected instead of argued about.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

#: filed      — passed triage and (unless the transport failed) reached GitHub
#: quarantined — triage found instruction-shaped text; nothing left the app
#: held       — triage could not run; nothing left the app until a human looks
VALID_BUG_REPORT_STATUSES = ("filed", "quarantined", "held")


class BugReport(Base):
    """A bug report submitted from the UI, with its triage verdict."""

    __tablename__ = "bug_reports"
    __table_args__ = (
        Index("ix_bug_reports_fingerprint", "fingerprint"),
        Index("ix_bug_reports_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    #: Who filed it. Attribution is the first control: a report is never
    #: anonymous, so repeat quarantines can be answered per account.
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(String(20), nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False)

    #: Console ring buffer, failed requests, route, version, user agent.
    context: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    #: A PNG of the view, when the browser could produce one. Kept in the row
    #: (not on GitHub) because the repository is public and this is not.
    screenshot: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    screenshot_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)

    #: The triage verdict the decision was actually made on.
    risk_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    triage_layer: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    triage_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    #: Normalised hash of the failure, so ten clicks of the same breakage
    #: become one issue instead of ten.
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    issue_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    issue_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    emailed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    transport_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
