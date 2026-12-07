"""Pydantic models for Contact Management request/response validation."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator

ContactType = Literal["customer", "supplier", "both", "other"]
ContactStatus = Literal["active", "archived"]

#: RFC 5321 caps a forward path at 254 characters.
EMAIL_MAX = 254


def _check_email_text(value: Optional[str]) -> Optional[str]:
    """Refuse header-injection shapes before the address parser sees them.

    The field used to be a free ``str``: ``"a@b.com\\r\\nBcc: attacker@x"``
    was accepted and stored, and any later consumer that put it in a mail
    header (the scheduled-report mailer, a notification) carried the second
    line with it.  CR/LF and every other control character is refused, as is
    an over-long address; ``EmailStr`` then rejects the non-addresses.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("email must be a string")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("email must not contain control characters")
    if len(value) > EMAIL_MAX:
        raise ValueError(f"email must be at most {EMAIL_MAX} characters")
    return value


def _check_display_text(value: Optional[str], field: str) -> Optional[str]:
    """Refuse control characters and blank values in a display field.

    The name and company are rendered in the UI, exported to PDFs and put in
    invoice/remittance text.  A CR/LF or other control character there is
    either a header/format injection or an invisible corruption, so it is
    refused at the schema boundary rather than stored.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field} must not contain control characters")
    if not value.strip():
        raise ValueError(f"{field} must not be blank")
    return value


class ContactCreate(BaseModel):
    """Schema for creating a new contact."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Contact display name",
        examples=["Acme Corp", "John Doe"],
    )
    entity_id: Optional[uuid.UUID] = Field(
        default=None,
        description=(
            "The company this contact belongs to (issue #6). Omitted keeps "
            "the legacy global scope; the UI always sends the selected "
            "company."
        ),
    )
    type: ContactType = Field(
        ...,
        description="Contact type: customer, supplier, or both",
    )
    company: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Company / trading name",
    )
    email: Optional[EmailStr] = Field(
        default=None,
        max_length=EMAIL_MAX,
        description="Primary email address",
    )
    phone: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Primary phone number",
    )
    address_line1: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Address line 1",
    )
    address_line2: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Address line 2",
    )
    city: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Town / city",
    )
    postcode: Optional[str] = Field(
        default=None,
        max_length=10,
        description="Postcode / ZIP",
    )
    country: str = Field(
        default="GB",
        min_length=2,
        max_length=2,
        description="ISO 3166-1 alpha-2 country code",
    )
    vat_number: Optional[str] = Field(
        default=None,
        max_length=20,
        description="UK/EU VAT registration number",
    )
    payment_terms: str = Field(
        default="Net 30",
        max_length=50,
        description="Default payment terms",
    )
    default_gl_account_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Default GL account for transactions with this contact",
    )
    currency: str = Field(
        default="GBP",
        min_length=3,
        max_length=3,
        description="ISO 4217 currency code",
    )

    @field_validator("email", mode="before")
    @classmethod
    def _email_is_header_safe(cls, value: Optional[str]) -> Optional[str]:
        return _check_email_text(value)

    @field_validator("name", "company", mode="before")
    @classmethod
    def _display_text_is_control_free(
        cls, value: Optional[str], info
    ) -> Optional[str]:
        return _check_display_text(value, info.field_name)


class ContactUpdate(BaseModel):
    """Schema for partial contact update. All fields optional."""

    name: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Updated contact name",
    )
    type: Optional[ContactType] = Field(
        default=None,
        description="Updated contact type",
    )
    company: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Updated company name",
    )
    email: Optional[EmailStr] = Field(
        default=None,
        max_length=EMAIL_MAX,
        description="Updated email address",
    )
    phone: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Updated phone number",
    )
    address_line1: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Updated address line 1",
    )
    address_line2: Optional[str] = Field(
        default=None,
        max_length=255,
        description="Updated address line 2",
    )
    city: Optional[str] = Field(
        default=None,
        max_length=100,
        description="Updated city",
    )
    postcode: Optional[str] = Field(
        default=None,
        max_length=10,
        description="Updated postcode",
    )
    country: Optional[str] = Field(
        default=None,
        min_length=2,
        max_length=2,
        description="Updated country code",
    )
    vat_number: Optional[str] = Field(
        default=None,
        max_length=20,
        description="Updated VAT number",
    )
    payment_terms: Optional[str] = Field(
        default=None,
        max_length=50,
        description="Updated payment terms",
    )
    default_gl_account_id: Optional[uuid.UUID] = Field(
        default=None,
        description="Updated default GL account",
    )
    currency: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Updated currency code",
    )

    @field_validator("email", mode="before")
    @classmethod
    def _email_is_header_safe(cls, value: Optional[str]) -> Optional[str]:
        return _check_email_text(value)

    @field_validator("name", "company", mode="before")
    @classmethod
    def _display_text_is_control_free(
        cls, value: Optional[str], info
    ) -> Optional[str]:
        return _check_display_text(value, info.field_name)


class ContactResponse(BaseModel):
    """Schema for contact responses (all fields)."""

    id: uuid.UUID
    entity_id: Optional[uuid.UUID] = None
    type: str
    name: str
    company: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    postcode: Optional[str] = None
    country: str
    vat_number: Optional[str] = None
    payment_terms: str
    default_gl_account_id: Optional[uuid.UUID] = None
    currency: str
    status: str
    total_invoiced: int
    total_paid: int
    total_owing: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ContactListResponse(BaseModel):
    """Wrapper for listing multiple contacts."""

    contacts: list[ContactResponse]
    total: int


class ContactMergeRequest(BaseModel):
    """Body for POST /api/v1/contacts/{contact_id}/merge (Contract F51)."""

    source_id: uuid.UUID = Field(
        ...,
        description="The duplicate card to fold into {contact_id}",
    )


class ContactMergeResponse(BaseModel):
    """What a merge did (Contract F51)."""

    target: ContactResponse
    source_archived: bool
    moved: dict[str, int]
    carried: list[str] = Field(
        default_factory=list,
        description="Identity fields the retired card held and the survivor "
        "lacked (email, vat_number)",
    )
