"""SQLAlchemy model for SandboxRedemption — F1 sandbox link redemption.

One row per attempt chat-ui makes on a visitor's behalf, successful or not.
The row is the audit trail the plan calls for and the counter the rate limit
reads, so it exists even when no user was created: ``user_id`` is nullable
exactly because a tampered or expired link must still be counted.

The visitor's email is **never** stored. ``email_hash`` is a versioned
HMAC-SHA256 of the lower-cased address, keyed by a per-deployment secret
(``SANDBOX_EMAIL_HASH_KEY``, falling back to ``SANDBOX_REDEEM_SECRET``) — see
``sandbox_service.email_hash``. That is enough to correlate a repeat visitor
and the marketing site's ``signup_id`` while an unsalted sha256 would be
enumerable from a leaked table. Rows written before the change keep the
legacy digest so the same visitor still matches (dual-read).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class SandboxRedemption(Base):
    """A sandbox link redemption attempt, keyed to a hashed visitor address."""

    __tablename__ = "sandbox_redemptions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    #: The website's signup id, carried by the link. Nullable: a link with a
    #: non-UUID id still has to be countable, and older links may omit it.
    signup_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    email_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment=(
            "v2:<hmac-sha256 hex> of the lower-cased visitor email, keyed by "
            "SANDBOX_EMAIL_HASH_KEY/SANDBOX_REDEEM_SECRET; legacy rows hold "
            "an unsalted sha256. No plaintext."
        ),
    )
    #: The user the link was exchanged for; NULL when the attempt failed.
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    token_exp: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="Expiry the link claimed (unix seconds)",
    )
    redeemed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )
    ip_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="sha256(SANDBOX_REDEEM_SECRET + client ip); never the ip",
    )
    user_agent: Mapped[Optional[str]] = mapped_column(
        String(300),
        nullable=True,
    )

    __table_args__ = (
        Index("ix_sandbox_redemptions_redeemed_at", "redeemed_at"),
        Index("ix_sandbox_redemptions_signup_id", "signup_id"),
        Index("ix_sandbox_redemptions_email_hash", "email_hash"),
    )

    def __repr__(self) -> str:
        return (
            f"<SandboxRedemption(id={self.id}, "
            f"email_hash={self.email_hash[:8]!r}…, user_id={self.user_id})>"
        )
