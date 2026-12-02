"""Pydantic models for the T5b invitation endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, EmailStr, Field

from src.validators.auth import Role


class InviteCreate(BaseModel):
    """Schema for ``POST /auth/invites``.

    There is deliberately no ``ttl_days`` field: the lifetime is the deployment's
    ``INVITE_TTL_DAYS`` (7 days), not something the caller can stretch.
    """

    email: EmailStr = Field(..., description="Address the invitation is for")
    role: Role = Field(
        ...,
        description="Tenant-wide role the invite grants",
    )


class InviteAccept(BaseModel):
    """Schema for ``POST /auth/invites/accept`` (public)."""

    token: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="The raw token from the invite link",
    )
    password: str = Field(
        ...,
        min_length=8,
        max_length=128,
        description="Password for the new account (min 8 characters)",
    )
    display_name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable display name",
    )


class InviteResponse(BaseModel):
    """One invite as listed or created.

    There is no token and no ``token_sha256`` field, so neither can be returned
    by ``GET /auth/invites`` even if a caller asks for every attribute.
    """

    id: uuid.UUID
    email: str
    role: str
    created_by: Optional[uuid.UUID] = None
    created_at: datetime
    expires_at: datetime
    accepted_at: Optional[datetime] = None
    accepted_user_id: Optional[uuid.UUID] = None
    revoked_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class InviteListResponse(BaseModel):
    """Wrapper for listing invites."""

    invites: list[InviteResponse]
    total: int


class InviteCreatedResponse(BaseModel):
    """The create response — the ONE place the raw token ever appears.

    Do not log this response body: the token is a bearer credential that creates
    an account, and there is no compensating control if it reaches a log.
    """

    invite: InviteResponse
    token: str = Field(
        ...,
        description="Raw invite token; shown once, never stored or retrievable",
    )
