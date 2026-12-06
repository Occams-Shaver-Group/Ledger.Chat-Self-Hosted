"""SQLAlchemy model for LoginAttempt — rate-limit evidence for POST /login.

One row per login attempt, successful or not. The row is both the audit trail
the finding asks for and the counter the throttle reads, so it is written
BEFORE the password is checked: a concurrent burst of guesses must see each
other, and a log written after the fact does not.

No credential and no plaintext address is stored. ``email_hash`` and
``ip_hash`` are HMAC-SHA256 under the deployment salt (``LOGIN_HASH_SALT``),
which is enough to count attempts per account and per caller and nothing a
reader of the database can turn back into an address.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class LoginAttempt(Base):
    """One attempt to authenticate, keyed by hashed account and caller."""

    __tablename__ = "login_attempts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    #: HMAC-SHA256 of the normalised (stripped, lower-cased) submitted email.
    #: Never the address itself: the counter must work for an address that has
    #: no user row, or a 429 would enumerate accounts.
    email_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="HMAC-SHA256 of the normalised email; no plaintext",
    )
    #: HMAC-SHA256 of the caller's bucket (IPv4 address or IPv6 /64), NULL when
    #: the transport gives no address to attribute.
    ip_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
        comment="HMAC-SHA256 of the client bucket; NULL when unknown",
    )
    succeeded: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="True once the credentials were accepted",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        Index("ix_login_attempts_email_created", "email_hash", "created_at"),
        Index("ix_login_attempts_ip_created", "ip_hash", "created_at"),
        Index("ix_login_attempts_created", "created_at"),
    )
