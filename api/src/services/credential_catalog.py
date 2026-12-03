"""Provider catalog for the credential vault (CONTRACT-KEYS-1).

The catalog is code, not a table: adding a provider is one ``ProviderSpec``
entry plus tests, never a migration.  It also owns the scope policy — only
LLM providers may be attached to a *user*, because a payment or ecommerce
secret is the company's, not an employee's.

Validation here produces *codes*, not messages that echo values.  A field
named ``api_key`` may be reported as missing; its value never leaves the
caller's dict.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

#: Per-value and whole-payload bounds: a credential stays a credential.
MAX_FIELD_CHARS = 4096
MAX_PLAINTEXT_BYTES = 16384

PROVIDER_CATEGORIES: tuple[str, ...] = ("llm", "payments", "ecommerce")

#: Scope names understood by the vault.
SCOPE_USER = "user"
SCOPE_ENTITY = "entity"
ALL_SCOPES: tuple[str, ...] = (SCOPE_USER, SCOPE_ENTITY)


@dataclass(frozen=True)
class CredentialField:
    """One input in a provider's credential form."""

    name: str
    label: str
    required: bool = True
    secret: bool = True
    help: str = ""


@dataclass(frozen=True)
class ProviderSpec:
    """Everything the vault needs to know about one integration provider."""

    id: str
    label: str
    category: str
    scopes: tuple[str, ...]
    fields: tuple[CredentialField, ...]
    env_fallback: str | None = None
    docs_url: str = ""


class CredentialValidationError(ValueError):
    """A stable ``code`` (and field name where one applies) for a 422.

    ``str(exc)`` names the code and, at most, the *field* — never a value.
    """

    def __init__(self, code: str, field: str | None = None) -> None:
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code}:{field}")


class UnknownProvider(CredentialValidationError):
    """The requested ``provider_id`` is not in the catalog."""

    def __init__(self, code: str = "unknown_provider") -> None:
        super().__init__(code)


PROVIDERS: dict[str, ProviderSpec] = {
    "llm.deepseek": ProviderSpec(
        id="llm.deepseek",
        label="DeepSeek",
        category="llm",
        scopes=(SCOPE_USER, SCOPE_ENTITY),
        fields=(
            CredentialField("api_key", "API key"),
            CredentialField("base_url", "Base URL", required=False),
        ),
        env_fallback="LLM_API_KEY",
    ),
    "llm.jev": ProviderSpec(
        id="llm.jev",
        label="JEV",
        category="llm",
        scopes=(SCOPE_USER, SCOPE_ENTITY),
        fields=(
            CredentialField("api_key", "API key"),
            CredentialField("base_url", "Base URL", required=False),
        ),
        env_fallback="JEV_API_KEY",
    ),
    "payments.stripe": ProviderSpec(
        id="payments.stripe",
        label="Stripe",
        category="payments",
        scopes=(SCOPE_ENTITY,),
        fields=(
            CredentialField("secret_key", "Secret key"),
            CredentialField("webhook_secret", "Webhook secret", required=False),
        ),
    ),
    "payments.paddle": ProviderSpec(
        id="payments.paddle",
        label="Paddle",
        category="payments",
        scopes=(SCOPE_ENTITY,),
        fields=(
            CredentialField("api_key", "API key"),
            CredentialField("webhook_secret", "Webhook secret", required=False),
        ),
    ),
    "payments.lemonsqueezy": ProviderSpec(
        id="payments.lemonsqueezy",
        label="Lemon Squeezy",
        category="payments",
        scopes=(SCOPE_ENTITY,),
        fields=(
            CredentialField("api_key", "API key"),
            CredentialField("webhook_secret", "Webhook secret", required=False),
        ),
    ),
    "ecommerce.whop": ProviderSpec(
        id="ecommerce.whop",
        label="Whop",
        category="ecommerce",
        scopes=(SCOPE_ENTITY,),
        fields=(
            CredentialField("api_key", "API key"),
            CredentialField("company_id", "Company ID", required=False),
            CredentialField("webhook_secret", "Webhook secret", required=False),
        ),
    ),
    "ecommerce.gumroad": ProviderSpec(
        id="ecommerce.gumroad",
        label="Gumroad",
        category="ecommerce",
        scopes=(SCOPE_ENTITY,),
        fields=(CredentialField("access_token", "Access token"),),
    ),
    "ecommerce.kajabi": ProviderSpec(
        id="ecommerce.kajabi",
        label="Kajabi",
        category="ecommerce",
        scopes=(SCOPE_ENTITY,),
        fields=(
            CredentialField("api_key", "API key"),
            CredentialField("webhook_secret", "Webhook secret", required=False),
        ),
    ),
}

PROVIDER_ORDER: tuple[str, ...] = (
    "llm.deepseek",
    "llm.jev",
    "payments.stripe",
    "payments.paddle",
    "payments.lemonsqueezy",
    "ecommerce.whop",
    "ecommerce.gumroad",
    "ecommerce.kajabi",
)


def get_provider(provider_id: str) -> ProviderSpec:
    """Return the spec, or raise :class:`UnknownProvider` (never echo the id)."""
    if not isinstance(provider_id, str) or provider_id not in PROVIDERS:
        raise UnknownProvider()
    return PROVIDERS[provider_id]


def allowed_scopes(provider: ProviderSpec) -> tuple[str, ...]:
    """The scopes this provider may be stored under."""
    return provider.scopes


def provider_rows() -> list[dict]:
    """JSON-safe catalog for a future ``GET /providers`` — no values exist here."""
    rows: list[dict] = []
    for provider_id in PROVIDER_ORDER:
        spec = PROVIDERS[provider_id]
        rows.append(
            {
                "id": spec.id,
                "label": spec.label,
                "category": spec.category,
                "scopes": list(spec.scopes),
                "env_fallback": spec.env_fallback,
                "docs_url": spec.docs_url,
                "fields": [
                    {
                        "name": f.name,
                        "label": f.label,
                        "required": f.required,
                        "secret": f.secret,
                        "help": f.help,
                    }
                    for f in spec.fields
                ],
            }
        )
    return rows


def _plaintext_size(fields: Mapping[str, str]) -> int:
    return len(
        json.dumps(dict(fields), sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def validate_fields(
    provider: ProviderSpec, fields: Mapping[str, object]
) -> dict[str, str]:
    """Validate a provider's field map and return a clean copy.

    * unknown keys are refused, not dropped silently;
    * required fields must be non-blank;
    * an optional blank value is dropped (it is "not configured");
    * a stored value is kept *verbatim* — secrets are not stripped;
    * every failure names a code and, where applicable, the field — never a
      value.
    """
    if not isinstance(fields, Mapping):
        raise CredentialValidationError("invalid_fields")

    known = {f.name for f in provider.fields}
    for key in fields:
        if not isinstance(key, str) or key not in known:
            raise CredentialValidationError("unknown_field", field=str(key))

    cleaned: dict[str, str] = {}
    for spec_field in provider.fields:
        value = fields.get(spec_field.name)
        if value is None:
            if spec_field.required:
                raise CredentialValidationError(
                    "required_field", field=spec_field.name
                )
            continue
        if not isinstance(value, str):
            raise CredentialValidationError("invalid_type", field=spec_field.name)
        if len(value) > MAX_FIELD_CHARS:
            raise CredentialValidationError("too_large")
        if not value.strip():
            if spec_field.required:
                raise CredentialValidationError(
                    "required_field", field=spec_field.name
                )
            # An optional field left blank is absent, not an empty secret.
            continue
        cleaned[spec_field.name] = value

    if _plaintext_size(cleaned) > MAX_PLAINTEXT_BYTES:
        raise CredentialValidationError("too_large")
    return cleaned
