"""Regression tests for contact display-field validation.

``name`` and ``company`` used to accept control characters and blank values;
they are printed in the UI, PDFs and invoice text, so a CR/LF there is a
format/header injection and an invisible string is a broken card.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.validators.contact import ContactCreate, ContactUpdate


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "Acme\r\nBcc: attacker@example.com", "type": "customer"},
        {"name": "Acme\x00Corp", "type": "customer"},
        {"name": "   ", "type": "customer"},
        {"name": "Acme", "type": "customer", "company": "Acme\nLtd"},
        {"name": "Acme", "type": "customer", "company": "   "},
    ],
)
def test_contact_create_refuses_control_characters_and_blank_text(
    payload: dict,
) -> None:
    with pytest.raises(ValidationError):
        ContactCreate(**payload)


def test_contact_create_accepts_ordinary_display_text() -> None:
    contact = ContactCreate(
        name="Acme Corp",
        type="customer",
        company="Acme Trading Ltd",
    )
    assert contact.name == "Acme Corp"
    assert contact.company == "Acme Trading Ltd"


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "Acme\tCorp"},
        {"company": "Acme\rLtd"},
    ],
)
def test_contact_update_refuses_control_characters(payload: dict) -> None:
    with pytest.raises(ValidationError):
        ContactUpdate(**payload)
