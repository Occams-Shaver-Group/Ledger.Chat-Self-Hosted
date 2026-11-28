"""Pydantic schemas for the Formance mirror outbox (Finding 17)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class LedgerOutboxEntry(BaseModel):
    """One mirror request and its delivery state."""

    model_config = {"from_attributes": True}

    id: uuid.UUID
    transaction_id: uuid.UUID
    ledger: str
    reference: Optional[str] = None
    status: str = Field(description="pending | sent | failed")
    attempts: int
    last_error: Optional[str] = None
    next_attempt_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    created_at: datetime


class LedgerOutboxListResponse(BaseModel):
    """A page of outbox rows."""

    items: list[LedgerOutboxEntry]
    total: int


class LedgerOutboxReplayResponse(BaseModel):
    """The outcome of one replay pass."""

    sent: int
    retried: int
    failed: int
