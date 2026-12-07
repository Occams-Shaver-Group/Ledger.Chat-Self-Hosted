"""Request/response models for F62 bug reporting."""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator

#: Notes are the report; 8k is generous for a description and small enough
#: that a paste-bomb cannot become our triage budget.
NOTES_MAX = 8_000
NOTES_MIN = 10

#: A 1500x1000 PNG of a dense UI is well under this; anything larger is not a
#: screenshot of this application.
SCREENSHOT_MAX_BYTES = 3_000_000

#: Base64 expands 3 bytes to 4 characters; the field is bounded BEFORE it is
#: decoded, so a caller cannot make Pydantic hold a 100MB string on the way to
#: the decoded-size check.  The small allowance covers a ``data:`` prefix.
SCREENSHOT_BASE64_MAX = 4_100_000

#: The browser context (route, versions, console ring buffer, failed
#: requests) is evidence, not a document store.  64KB is far above a real
#: capture and small enough that a JSON body cannot be used as a memory
#: amplifier.
CONTEXT_MAX_BYTES = 64_000


def _context_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


class BugReportCreate(BaseModel):
    """What the browser sends. Everything but ``notes`` is optional."""

    notes: str = Field(..., min_length=NOTES_MIN, max_length=NOTES_MAX)
    context: Optional[dict[str, Any]] = None
    screenshot_base64: Optional[str] = Field(
        None,
        max_length=SCREENSHOT_BASE64_MAX,
        description="PNG of the current view, base64-encoded",
    )

    @field_validator("notes")
    @classmethod
    def _notes_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("notes must describe the problem")
        return value

    @field_validator("context")
    @classmethod
    def _context_is_bounded(cls, value: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if value is None:
            return value
        try:
            size = _context_size(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("context must be JSON-serialisable") from exc
        if size > CONTEXT_MAX_BYTES:
            raise ValueError(
                f"context is too large ({size} bytes; max {CONTEXT_MAX_BYTES})"
            )
        return value

    def decoded_screenshot(self) -> Optional[bytes]:
        """Decode the screenshot, or refuse it — never store a partial image."""
        if not self.screenshot_base64:
            return None
        raw = self.screenshot_base64
        if raw.startswith("data:"):
            _, _, raw = raw.partition(",")
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("screenshot_base64 is not valid base64")
        if len(data) > SCREENSHOT_MAX_BYTES:
            raise ValueError("screenshot is too large")
        return data


class BugReportResponse(BaseModel):
    """The receipt the user sees: what happened to their report."""

    id: uuid.UUID
    status: str
    risk_score: Optional[float] = None
    triage_layer: Optional[str] = None
    issue_number: Optional[int] = None
    issue_url: Optional[str] = None
    message: str
    created_at: Optional[datetime] = None


class BugReportDetail(BaseModel):
    """The stored report, for its owner and for the fix worker.

    This is the unredacted record: it never leaves the deployment — the
    public issue carries only the capped, redacted excerpt. The screenshot
    bytes are served separately so a JSON reader is not handed megabytes.
    """

    id: uuid.UUID
    status: str
    notes: str
    context: Optional[dict[str, Any]] = None
    screenshot_present: bool = False
    screenshot_type: Optional[str] = None
    risk_score: Optional[float] = None
    triage_layer: Optional[str] = None
    triage_note: Optional[str] = None
    fingerprint: Optional[str] = None
    issue_number: Optional[int] = None
    issue_url: Optional[str] = None
    transport_error: Optional[str] = None
    created_at: Optional[datetime] = None
