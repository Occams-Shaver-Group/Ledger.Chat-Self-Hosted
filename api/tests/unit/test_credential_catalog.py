"""Unit tests for the provider catalog (CONTRACT-KEYS-1).

The catalog is the scope policy as well as the form definition: LLM providers
may be attached to a user, payment/ecommerce providers only to an entity.
These tests pin the exact catalog the contract names, so a provider added or
a scope widened without a contract change fails the suite.
"""

from __future__ import annotations

import json

import pytest

from src.services.credential_catalog import (
    MAX_FIELD_CHARS,
    PROVIDER_CATEGORIES,
    PROVIDER_ORDER,
    PROVIDERS,
    CredentialValidationError,
    UnknownProvider,
    allowed_scopes,
    get_provider,
    provider_rows,
    validate_fields,
)

SECRET = "sk-test-catalog-000000000000000001"

#: id -> (category, scopes, required field names, optional field names)
EXPECTED = {
    "llm.deepseek": ("llm", ("user", "entity"), ("api_key",), ("base_url",)),
    "llm.jev": ("llm", ("user", "entity"), ("api_key",), ("base_url",)),
    "payments.stripe": ("payments", ("entity",), ("secret_key",), ("webhook_secret",)),
    "payments.paddle": ("payments", ("entity",), ("api_key",), ("webhook_secret",)),
    "payments.lemonsqueezy": (
        "payments",
        ("entity",),
        ("api_key",),
        ("webhook_secret",),
    ),
    "ecommerce.whop": (
        "ecommerce",
        ("entity",),
        ("api_key",),
        ("company_id", "webhook_secret"),
    ),
    "ecommerce.gumroad": ("ecommerce", ("entity",), ("access_token",), ()),
    "ecommerce.kajabi": ("ecommerce", ("entity",), ("api_key",), ("webhook_secret",)),
}

ENV_FALLBACKS = {"llm.deepseek": "LLM_API_KEY", "llm.jev": "JEV_API_KEY"}


def test_the_eight_provider_ids_are_exact_and_ordered() -> None:
    assert PROVIDER_ORDER == tuple(EXPECTED)
    assert tuple(PROVIDERS) == PROVIDER_ORDER
    assert set(PROVIDERS) == set(EXPECTED)
    assert PROVIDER_CATEGORIES == ("llm", "payments", "ecommerce")


@pytest.mark.parametrize("provider_id", list(EXPECTED))
def test_every_provider_matches_its_contract_row(provider_id: str) -> None:
    category, scopes, required, optional = EXPECTED[provider_id]
    spec = PROVIDERS[provider_id]

    assert spec.id == provider_id
    assert spec.label
    assert spec.category == category
    assert spec.scopes == scopes
    assert allowed_scopes(spec) == scopes
    assert tuple(f.name for f in spec.fields if f.required) == required
    assert tuple(f.name for f in spec.fields if not f.required) == optional
    assert spec.env_fallback == ENV_FALLBACKS.get(provider_id)
    assert all(f.label for f in spec.fields)


def test_only_llm_providers_may_be_stored_for_a_user() -> None:
    for provider_id in PROVIDER_ORDER:
        spec = get_provider(provider_id)
        if spec.category == "llm":
            assert "user" in spec.scopes
            assert "entity" in spec.scopes
        else:
            assert spec.scopes == ("entity",)


def test_unknown_provider_raises_the_typed_error() -> None:
    with pytest.raises(UnknownProvider) as exc_info:
        get_provider("payments.nope")

    assert isinstance(exc_info.value, CredentialValidationError)
    assert exc_info.value.code == "unknown_provider"
    assert exc_info.value.field is None


def test_unknown_field_is_refused_and_never_echoes_the_value() -> None:
    stripe = get_provider("payments.stripe")

    with pytest.raises(CredentialValidationError) as exc_info:
        validate_fields(stripe, {"secret_key": SECRET, "rogue": "sk-test-rogue"})

    assert exc_info.value.code == "unknown_field"
    assert exc_info.value.field == "rogue"
    assert "sk-test-rogue" not in str(exc_info.value)
    assert SECRET not in str(exc_info.value)


@pytest.mark.parametrize("fields", [{}, {"secret_key": ""}, {"secret_key": "   "}], ids=["missing", "empty", "whitespace"])
def test_a_required_field_must_be_present_and_non_blank(fields: dict) -> None:
    stripe = get_provider("payments.stripe")

    with pytest.raises(CredentialValidationError) as exc_info:
        validate_fields(stripe, fields)

    assert exc_info.value.code == "required_field"
    assert exc_info.value.field == "secret_key"
    assert SECRET not in str(exc_info.value)


def test_a_non_string_value_is_refused_without_echoing_it() -> None:
    stripe = get_provider("payments.stripe")

    with pytest.raises(CredentialValidationError) as exc_info:
        validate_fields(stripe, {"secret_key": 1234567})

    assert exc_info.value.code == "invalid_type"
    assert exc_info.value.field == "secret_key"
    assert "1234567" not in str(exc_info.value)


def test_an_oversized_value_is_refused() -> None:
    stripe = get_provider("payments.stripe")

    with pytest.raises(CredentialValidationError) as exc_info:
        validate_fields(stripe, {"secret_key": "s" * (MAX_FIELD_CHARS + 1)})

    assert exc_info.value.code == "too_large"
    assert "s" * (MAX_FIELD_CHARS + 1) not in str(exc_info.value)


def test_optional_blank_is_dropped_and_optional_value_is_kept() -> None:
    stripe = get_provider("payments.stripe")

    without_optional = validate_fields(stripe, {"secret_key": SECRET, "webhook_secret": "  "})
    assert without_optional == {"secret_key": SECRET}

    with_optional = validate_fields(
        stripe, {"secret_key": SECRET, "webhook_secret": "whsec-test-1"}
    )
    assert with_optional == {"secret_key": SECRET, "webhook_secret": "whsec-test-1"}


def test_a_required_value_is_kept_verbatim_including_inner_and_outer_spaces() -> None:
    deepseek = get_provider("llm.deepseek")
    padded = "  sk-test-padded-secret  "

    validated = validate_fields(deepseek, {"api_key": padded})

    assert validated["api_key"] == padded


def test_the_returned_map_has_exactly_the_known_keys() -> None:
    whop = get_provider("ecommerce.whop")

    validated = validate_fields(
        whop,
        {
            "api_key": SECRET,
            "company_id": "biz_test_1",
            "webhook_secret": "whsec-test-2",
        },
    )

    assert validated == {
        "api_key": SECRET,
        "company_id": "biz_test_1",
        "webhook_secret": "whsec-test-2",
    }


def test_provider_rows_are_json_safe_and_contain_no_values() -> None:
    rows = provider_rows()

    assert [row["id"] for row in rows] == list(PROVIDER_ORDER)

    encoded = json.dumps(rows)
    assert SECRET not in encoded
    assert "sk-test" not in encoded

    for row in rows:
        assert row["id"] in EXPECTED
        assert row["scopes"]
        assert row["fields"]
        for field in row["fields"]:
            assert set(field) == {"name", "label", "required", "secret", "help"}
            # A catalog entry names a field; it has no value to leak.
            assert "value" not in field
