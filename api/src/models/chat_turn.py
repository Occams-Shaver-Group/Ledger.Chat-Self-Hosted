"""Durable, append-only orchestrator chat turns — the audit trail F71.

The chat UI sends its transcript inline with each request, so the server used
to hold no record of what a user asked or what the assistant proposed. A draft
transaction could therefore not be traced to the conversation that produced
it, and an error could not be rebuilt from the server's own evidence.

This table records every turn: the exact user message, the structured
assistant response (preview legs, clarification, error), the entity and user
it belonged to, and the draft transaction that resulted. Rows are never
updated or deleted. A per-session SHA-256 chain (``prev_hash`` → ``hash``)
makes tampering detectable with :func:`verify_session`. The user, entity and
transaction columns are plain UUID references, deliberately NOT foreign keys:
a cascading ``ON DELETE SET NULL`` would rewrite a row covered by its own
hash, so deleting a draft would silently invalidate the audit trail that
proves the draft existed.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import DateTime, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class OrchestratorTurn(Base):
    """One user or assistant turn in an orchestrator chat session."""

    __tablename__ = "orchestrator_turns"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    session_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        index=True,
        comment="Client chat session id; groups the turns of one conversation",
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        index=True,
        comment="The user who spoke; a reference, not an FK — see module docstring",
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        index=True,
        comment="The book the turn belongs to; a reference, not an FK",
    )
    role: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="user | assistant",
    )
    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="The user's exact message, or a short assistant summary",
    )
    payload: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=True,
        comment="Structured response: status, preview/legs, error, transaction_id",
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        index=True,
        comment=(
            "The draft/transaction this turn produced; a plain reference so "
            "deleting the draft cannot mutate the audit row (which would "
            "break its hash)"
        ),
    )
    prev_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        Index(
            "ix_orchestrator_turns_session_created",
            "session_id",
            "created_at",
        ),
    )
