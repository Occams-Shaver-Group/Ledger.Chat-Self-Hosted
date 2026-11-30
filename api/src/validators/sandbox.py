"""Pydantic models for the F1 sandbox redeem endpoint.

The link arrives from chat-ui, not from a browser, so the shape is strict:
all four fragment fields are required and a malformed address is a 422 before
any HMAC work happens.
"""

from __future__ import annotations

from pydantic import BaseModel, EmailStr, Field

from src.validators.auth import UserResponse


class SandboxLinkRequest(BaseModel):
    """The four fields the marketing site put in the link fragment."""

    e: EmailStr = Field(
        ...,
        description="Visitor email (signed by the website, never stored)",
    )
    id: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="Marketing-site signup id, covered by the signature",
    )
    exp: int = Field(
        ...,
        ge=0,
        lt=2**63,
        description="Absolute expiry, unix seconds",
    )
    t: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="Hex HMAC-SHA256 of sandbox:<email>:<id>:<exp>",
    )


class SandboxRedeemResponse(BaseModel):
    """A session minted from a sandbox link."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserResponse
