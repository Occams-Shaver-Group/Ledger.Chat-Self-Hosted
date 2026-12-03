"""Pydantic schemas for the admin credential API (CONTRACT-KEYS-2).

WHAT MAY CROSS THIS BOUNDARY
----------------------------
Requests may carry field *values* -- that is what a credential is for.  Every
response is metadata only: identity, provider, name, fingerprint, the names of
the configured fields and timestamps.  There is deliberately no response model
with a ``fields``, ``ciphertext`` or ``nonce`` attribute, so FastAPI has no
schema it could serialize a secret through.

An unknown key in a request body is refused rather than ignored
(``extra="forbid"``): a caller who sends ``scope_type`` or ``owner_id`` is
trying to choose something the route, not the body, decides.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CredentialCreateRequest(BaseModel):
    """Create payload: which provider, which name, and the secret fields."""

    model_config = ConfigDict(extra="forbid")

    provider_id: str = Field(min_length=1, max_length=64)
    name: str = Field(default="default", max_length=100)
    fields: dict[str, str] = Field(default_factory=dict)


class CredentialRotateRequest(BaseModel):
    """Rotate payload: a *full* field replacement, with an optional rename."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=100)
    fields: dict[str, str]


class CredentialMetadataResponse(BaseModel):
    """Everything a read may return; never a value, ciphertext or nonce."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider_id: str
    category: str
    scope_type: str
    name: str
    fingerprint: str
    field_names: list[str]
    status: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    rotated_at: datetime | None
    last_used_at: datetime | None


class CredentialListResponse(BaseModel):
    credentials: list[CredentialMetadataResponse]
    total: int


class ProviderFieldResponse(BaseModel):
    name: str
    label: str
    required: bool
    secret: bool
    help: str


class ProviderResponse(BaseModel):
    id: str
    label: str
    category: str
    scopes: list[str]
    fields: list[ProviderFieldResponse]
    env_fallback: str | None
    docs_url: str


class ProviderListResponse(BaseModel):
    providers: list[ProviderResponse]


class AuditEntryResponse(BaseModel):
    """One audit row: field *names* in ``detail``, never a value."""

    id: uuid.UUID
    credential_id: uuid.UUID | None
    actor_user_id: uuid.UUID | None
    action: str
    provider_id: str
    scope_type: str
    name: str
    detail: dict[str, Any]
    created_at: datetime


class AuditListResponse(BaseModel):
    entries: list[AuditEntryResponse]
    total: int


__all__ = [
    "AuditEntryResponse",
    "AuditListResponse",
    "CredentialCreateRequest",
    "CredentialListResponse",
    "CredentialMetadataResponse",
    "CredentialRotateRequest",
    "ProviderFieldResponse",
    "ProviderListResponse",
    "ProviderResponse",
]
