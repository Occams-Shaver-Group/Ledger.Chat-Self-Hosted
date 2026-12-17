"""Pydantic schemas for the year-end close and filing-period API."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class YearEndPeriodCreate(BaseModel):
    """Request body to open (or return) a fiscal-year close period."""

    entity_id: uuid.UUID
    year_ending: date


class YearEndPeriodResponse(BaseModel):
    """A fiscal-year close row as returned by the API."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    entity_id: uuid.UUID
    fiscal_year_start: date
    fiscal_year_end: date
    status: str
    retained_earnings_account_id: Optional[uuid.UUID] = None
    net_profit_minor: Optional[int] = None
    closing_journal_id: Optional[uuid.UUID] = None
    reversal_journal_id: Optional[uuid.UUID] = None
    pack_version: int
    pack_superseded_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    closed_by: Optional[uuid.UUID] = None
    reopened_at: Optional[datetime] = None
    reopened_by: Optional[uuid.UUID] = None
    reopen_reason: Optional[str] = None
    approval_request_id: Optional[uuid.UUID] = None
    created_at: datetime
    updated_at: datetime


class YearEndReopenRequest(BaseModel):
    """Request body to reopen a closed fiscal year."""

    reason: str = Field(min_length=1)


class ReviewCheckResponse(BaseModel):
    """One pre-close review check."""

    key: str
    severity: str
    ok: bool
    message: str


class YearEndReviewResponse(BaseModel):
    """The full pre-close review result."""

    close_id: uuid.UUID
    ok: bool
    checks: list[ReviewCheckResponse]


class PackFileResponse(BaseModel):
    """One file in a generated accounts pack."""

    filename: str
    content_type: str
    bytes: int
    sha256: str


class PackMetadataResponse(BaseModel):
    """Metadata for a generated accounts pack."""

    close_id: uuid.UUID
    entity_id: uuid.UUID
    period: str
    pack_version: int
    superseded: bool
    manifest: Optional[dict[str, Any]] = None
    files: list[PackFileResponse]


class FilingPeriodCreate(BaseModel):
    """Request body to create a statutory filing period."""

    regime: str = Field(min_length=1, max_length=32)
    start_date: date
    end_date: date
    label: str = Field(min_length=1, max_length=255)
    statutory_reference: Optional[str] = Field(default=None, max_length=128)


class FilingPeriodUpdate(BaseModel):
    """Partial update for a filing period."""

    regime: Optional[str] = Field(default=None, min_length=1, max_length=32)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    label: Optional[str] = Field(default=None, min_length=1, max_length=255)
    statutory_reference: Optional[str] = Field(default=None, max_length=128)

    @field_validator("regime", "start_date", "end_date", "label")
    @classmethod
    def _non_nullable(cls, value):
        if value is None:
            raise ValueError("field may not be null")
        return value


class FilingPeriodResponse(BaseModel):
    """A statutory filing period as returned by the API."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    entity_id: uuid.UUID
    regime: str
    start_date: date
    end_date: date
    label: str
    statutory_reference: Optional[str] = None
    created_at: datetime
    updated_at: datetime
