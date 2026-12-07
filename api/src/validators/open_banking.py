"""Pydantic schemas for Open Banking Feed request/response validation."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

OpenBankingProvider = Literal[
    "truelayer", "plaid", "saltedge", "yodlee", "test"
]

#: Credential keys a provider connection may carry. A free-form dictionary
#: let a caller persist arbitrary nested objects and oversized values; the
#: service never interprets them today, so the schema can be strict without
#: reducing a working flow.
_ALLOWED_CREDENTIAL_KEYS = frozenset(
    {
        "client_id",
        "client_secret",
        "access_token",
        "refresh_token",
        "consent_id",
        "api_key",
        "token",
        "environment",
        "redirect_uri",
    }
)
_CREDENTIAL_VALUE_MAX = 4096


class ConnectAccountRequest(BaseModel):
    """Schema for connecting a bank account to an Open Banking provider."""

    bank_account_id: uuid.UUID = Field(
        ...,
        description="UUID of the bank account to connect",
    )
    provider: OpenBankingProvider = Field(
        ...,
        description="Open Banking provider name (truelayer, plaid, saltedge, yodlee, test)",
        examples=["truelayer"],
    )
    credentials: dict[str, str] = Field(
        default_factory=dict,
        max_length=16,
        repr=False,
        description="Provider-specific credentials (API keys, tokens, consent IDs)",
    )

    @field_validator("credentials")
    @classmethod
    def _credentials_are_bounded(
        cls, value: dict[str, str]
    ) -> dict[str, str]:
        unknown = sorted(set(value) - _ALLOWED_CREDENTIAL_KEYS)
        if unknown:
            raise ValueError(
                "unsupported credential field(s): " + ", ".join(unknown)
            )
        for key, item in value.items():
            if not isinstance(item, str):
                raise ValueError(f"credential {key!r} must be a string")
            if len(item) > _CREDENTIAL_VALUE_MAX:
                raise ValueError(
                    f"credential {key!r} exceeds {_CREDENTIAL_VALUE_MAX} characters"
                )
        return value

    model_config = {"extra": "forbid"}


class ConnectionResponse(BaseModel):
    """Schema for connection details after linking an account."""

    connection_id: uuid.UUID = Field(
        ...,
        description="Unique connection identifier",
    )
    bank_account_id: uuid.UUID
    provider: str
    status: str = Field(
        ...,
        description="Connection status: connected, pending, error, disconnected",
    )
    connected_at: datetime
    last_sync_at: Optional[datetime] = None
    error_message: Optional[str] = None


class ConnectionStatusResponse(BaseModel):
    """Schema for connection status query results."""

    bank_account_id: uuid.UUID
    provider: str
    status: str
    connected_at: datetime
    last_sync_at: Optional[datetime] = None
    transaction_count: int = Field(
        default=0,
        description="Total transactions imported via this feed",
    )
    error_message: Optional[str] = None


class ProviderResponse(BaseModel):
    """Schema for available Open Banking provider listing."""

    name: str = Field(
        ...,
        description="Provider machine name",
    )
    display_name: str = Field(
        ...,
        description="Human-readable provider name",
    )
    region: str = Field(
        default="UK",
        description="Primary region (UK, EU, US, Global)",
    )
    description: str
    is_test: bool = Field(
        default=False,
        description="Whether this is a test/sandbox provider",
    )


class SyncResponse(BaseModel):
    """Schema for single-account sync result."""

    account_id: uuid.UUID
    imported_count: int = Field(
        default=0,
        description="Number of new transactions imported",
    )
    skipped_count: int = Field(
        default=0,
        description="Number of duplicate transactions skipped",
    )
    from_date: Optional[date] = None
    to_date: Optional[date] = None


class SyncAllResponse(BaseModel):
    """Schema for sync-all result across all connected accounts."""

    accounts_synced: int = Field(
        default=0,
        description="Number of accounts synced",
    )
    total_imported: int = Field(
        default=0,
        description="Total transactions imported across all accounts",
    )
    total_skipped: int = Field(
        default=0,
        description="Total duplicates skipped across all accounts",
    )
    results: dict[str, SyncResponse] = Field(
        default_factory=dict,
        description="Per-account sync results keyed by account UUID",
    )
