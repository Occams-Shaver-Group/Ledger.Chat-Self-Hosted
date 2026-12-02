"""Durable chat memory — the turns that outlive a Redis session.

`chat_service` has always written conversation turns to *something* that
survived the session TTL, but the only implementation was Katra, and Katra is
a four-service appliance. This table is the free-tier default: the same two
operations (`store_conversation_event`, `get_recent_events`) against the
database the application already runs and backs up.

Scoped by `user_id` as well as `session_id`, so one customer's history cannot
be read by another's session id alone.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base
from src.tenancy.scope_enforcement import EntityScoped


class ChatMemoryTurn(EntityScoped, Base):
    """One conversation turn, durable across Redis expiry."""

    __tablename__ = "chat_memory_turns"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="Owner of the turn; NULL only for pre-auth/legacy rows",
    )
    session_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        index=True,
        comment="Chat session identifier",
    )
    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment="user | assistant | system",
    )
    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="The turn's text",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        Index(
            "ix_chat_memory_turns_user_session_created",
            "user_id",
            "session_id",
            "created_at",
        ),
    )

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return (
            f"<ChatMemoryTurn(session={self.session_id!r}, "
            f"role={self.role!r}, at={self.created_at})>"
        )
