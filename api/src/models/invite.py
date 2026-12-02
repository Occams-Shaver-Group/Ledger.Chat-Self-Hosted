"""SQLAlchemy model for UserInvite — T5b, a single-use invitation to join.

WHY THE TOKEN IS HASHED
-----------------------
The raw token is a bearer credential: whoever holds it can create an account
with the invited role.  It is generated once (``secrets.token_urlsafe(32)``),
returned once in the create response, and never stored — only its SHA-256 hex
digest is.  A database dump therefore yields no usable invitation, and a log
that happens to capture the ``user_invites`` row yields no usable invitation
either.  The raw value exists in exactly two places: the create response and
whatever the inviter does with it.

WHY ``accepted_at`` AND NOT A ROW DELETE
----------------------------------------
An accepted invite is the provenance of a user account: it answers "who was
this person, and who invited them?".  Deleting it would erase that chain.
``revoked_at`` is likewise kept so a re-issued invite for the same address is
distinguishable from the revoked one.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base
from src.models.user import VALID_ROLES

#: Portable ``role IN (...)`` so the same constraint works on PostgreSQL and on
#: the SQLite schema the tests build.  ``User``'s ``= ANY(ARRAY[...])`` form is
#: PostgreSQL-only and cannot be created on SQLite.
_ROLE_CHECK = "role IN (" + ", ".join(f"'{role}'" for role in VALID_ROLES) + ")"


class UserInvite(Base):
    """A pending, accepted or revoked invitation for one email address.

    Role is tenant-wide: ``T-D1`` is database-per-customer, so membership is the
    database a user is in, not a row, and a role applies to the whole tenant.
    """

    __tablename__ = "user_invites"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    email: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Invitee address, lower-cased so one address matches one user",
    )
    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="Role the invite grants: owner|admin|bookkeeper|accountant|viewer",
    )
    token_sha256: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment=(
            "sha256 hex of the raw token; the plaintext is never stored, "
            "so a database dump yields no usable invitation"
        ),
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Inviter; NULL if their account was removed",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="created_at + INVITE_TTL_DAYS; an expired invite is dead",
    )
    accepted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Set once, in the transaction that created the user (single use)",
    )
    accepted_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="The account this invite produced; NULL while pending or revoked",
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Set when an owner/admin cancels the invite; the row is kept",
    )

    __table_args__ = (
        CheckConstraint(_ROLE_CHECK, name="ck_user_invites_role"),
        Index("ix_user_invites_email", "email"),
        Index("ix_user_invites_token_sha256", "token_sha256", unique=True),
    )

    def __repr__(self) -> str:
        return (
            f"<UserInvite(id={self.id}, email={self.email!r}, "
            f"role={self.role!r}, accepted={self.accepted_at is not None})>"
        )
