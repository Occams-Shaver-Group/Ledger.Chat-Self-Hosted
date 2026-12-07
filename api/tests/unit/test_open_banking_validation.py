"""Open Banking request schema: strict provider and bounded credentials."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from src.validators.open_banking import ConnectAccountRequest


def _payload(**overrides) -> dict:
    values = {
        "bank_account_id": str(uuid.uuid4()),
        "provider": "test",
        "credentials": {},
    }
    values.update(overrides)
    return values


def test_an_unknown_provider_is_refused() -> None:
    with pytest.raises(ValidationError):
        ConnectAccountRequest(**_payload(provider="attacker-controlled"))


def test_nested_credentials_are_refused() -> None:
    with pytest.raises(ValidationError):
        ConnectAccountRequest(
            **_payload(credentials={"client_id": {"nested": "object"}})
        )


def test_an_unknown_credential_key_is_refused() -> None:
    with pytest.raises(ValidationError):
        ConnectAccountRequest(**_payload(credentials={"free_form": "value"}))


def test_an_oversized_credential_value_is_refused() -> None:
    with pytest.raises(ValidationError):
        ConnectAccountRequest(
            **_payload(credentials={"access_token": "x" * 4097})
        )


def test_the_supported_test_provider_accepts_known_credentials() -> None:
    request = ConnectAccountRequest(
        **_payload(credentials={"access_token": "token", "environment": "sandbox"})
    )
    assert request.provider == "test"
    assert request.credentials["environment"] == "sandbox"
