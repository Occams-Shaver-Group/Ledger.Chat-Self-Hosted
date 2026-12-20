"""Pydantic models for authentication request/response validation."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, EmailStr, Field, model_validator

Role = Literal["owner", "admin", "bookkeeper", "accountant", "viewer"]

#: The policy applies at the schema boundary, so registration and every
#: service-level caller share it.  Twelve characters is the practical floor
#: for a financial system; the common-password and identity checks close the
#: trivial cases an 8-character minimum accepted (``password``, ``12345678``).
PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128
_COMMON_PASSWORDS = frozenset(
    {
        "password",
        "password1",
        "password123",
        "passw0rd",
        "12345678",
        "123456789",
        "1234567890",
        "qwerty123",
        "qwertyuiop",
        "letmein",
        "welcome",
        "welcome1",
        "admin123",
        "changeme",
        "iloveyou",
        "monkey123",
        "dragon123",
        "ledgerchat",
        "accounting",
        "newpassword",
    }
)


def _check_password_policy(password: str, email: str, display_name: str) -> None:
    lowered = password.lower()
    if lowered in _COMMON_PASSWORDS:
        raise ValueError("password is too common")
    if len(set(password)) < 4:
        raise ValueError("password must use at least four distinct characters")
    email_local = str(email).split("@", 1)[0].strip().lower()
    if len(email_local) >= 3 and email_local in lowered:
        raise ValueError("password must not contain the account email")
    display = display_name.strip().lower()
    if len(display) >= 3 and display in lowered:
        raise ValueError("password must not contain the display name")
    classes = sum(
        (
            any(character.islower() for character in password),
            any(character.isupper() for character in password),
            any(character.isdigit() for character in password),
            any(not character.isalnum() for character in password),
        )
    )
    if classes < 3:
        raise ValueError(
            "password must mix at least three of: lower case, upper case, "
            "digits, symbols"
        )


class UserCreate(BaseModel):
    """Schema for creating a new user (register)."""

    email: EmailStr = Field(
        ...,
        description="User email address (used as login identifier)",
    )
    password: str = Field(
        ...,
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description=(
            "Password (min 12 characters; must not be a common password, "
            "the account email/display name, or a single repeated character)"
        ),
    )
    display_name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable display name",
    )
    role: Role = Field(
        default="viewer",
        description="User role: owner, admin, bookkeeper, accountant, or viewer",
    )

    @model_validator(mode="after")
    def _password_is_strong(self) -> "UserCreate":
        """Refuse guessable credentials before a password hash is created.

        This is a policy gate, not a breach-list service: no network call is
        made. It deliberately also rejects the account's own email local-part
        and display name, which are the first guesses against a leaked hash.
        """
        _check_password_policy(self.password, str(self.email), self.display_name)
        return self


class SignupCreate(BaseModel):
    """Public self-service sign-up; the role is assigned by the server."""

    email: EmailStr = Field(..., description="User email address (login identifier)")
    password: str = Field(
        ...,
        min_length=PASSWORD_MIN_LENGTH,
        max_length=PASSWORD_MAX_LENGTH,
        description=(
            "Password (min 12 characters, subject to the same policy as "
            "registration)"
        ),
    )
    display_name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Human-readable display name",
    )

    @model_validator(mode="after")
    def _password_is_strong(self) -> "SignupCreate":
        _check_password_policy(self.password, str(self.email), self.display_name)
        return self


class UserLogin(BaseModel):
    """Schema for user login."""

    email: EmailStr = Field(
        ...,
        description="User email address",
    )
    password: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="User password",
    )


class UserUpdate(BaseModel):
    """Schema for partially updating a user. All fields optional."""

    display_name: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Updated display name",
    )
    role: Optional[Role] = Field(
        default=None,
        description="Updated role",
    )
    is_active: Optional[bool] = Field(
        default=None,
        description="Enable or disable user account",
    )


class UserResponse(BaseModel):
    """Schema for user responses (excludes hashed_password)."""

    id: uuid.UUID
    email: str
    display_name: str
    role: str
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class UserListResponse(BaseModel):
    """Wrapper for listing multiple users."""

    users: list[UserResponse]
    total: int


class TokenResponse(BaseModel):
    """Schema for JWT token response."""

    access_token: str
    token_type: str = "bearer"
    user: UserResponse


class MessageResponse(BaseModel):
    """Generic message response."""

    message: str
