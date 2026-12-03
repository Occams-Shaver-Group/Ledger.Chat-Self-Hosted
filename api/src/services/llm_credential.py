"""Request-scoped LLM credential resolution (CONTRACT-KEYS-3).

WHAT THIS MODULE GUARANTEES
---------------------------
* **Precedence is user > entity > config.**  A stored user credential wins,
  then the entity's, then today's ``llm_config`` key.  When nothing is stored
  the caller sees exactly the configuration it saw before.
* **A broken credential fails closed.**  A row that exists but cannot be
  decrypted (missing master key, tampering, wrong key version) is a 503; the
  entity row and the deployment config are never tried in its place.
* **Vault mode holds no key.**  When Katra owns the key this module yields
  without touching the database or decrypting anything.
* **An override never outlives its request.**  ``use_llm_credential`` installs
  a ContextVar token pair and resets it in ``finally``; nesting is safe.
* **No secret crosses a log-safe surface.**  ``ResolvedLlmCredential`` redacts
  its fields in ``repr`` and no error message contains a value.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.services import credential_catalog, credential_service, llm_config, llm_vault

#: The provider a deployment resolves unless ``LLM_CREDENTIAL_PROVIDER`` says
#: otherwise.  Only catalog entries in the ``llm`` category are accepted.
DEFAULT_PROVIDER_ID = "llm.deepseek"

#: Environment variable naming the provider to resolve.
PROVIDER_ENV = "LLM_CREDENTIAL_PROVIDER"

_DECRYPT_FAILED_MESSAGE = "The stored credential could not be opened."
_CONFIGURATION_MESSAGE = "The LLM credential provider is not configured correctly."


@dataclass(frozen=True)
class ResolvedLlmCredential:
    """One decrypted LLM credential, ready to install as a request override."""

    credential_id: uuid.UUID
    provider_id: str
    scope_type: str  # "user" | "entity"
    name: str
    fields: dict[str, str]
    source: str  # "user" | "entity"

    @property
    def api_key(self) -> str:
        """The stored provider key, or ``""`` when the row has no ``api_key``."""
        return self.fields.get("api_key", "")

    def __repr__(self) -> str:
        """Never render the decrypted fields: repr is a log-safe surface."""
        return (
            f"ResolvedLlmCredential(credential_id={self.credential_id!r}, "
            f"provider_id={self.provider_id!r}, scope_type={self.scope_type!r}, "
            f"name={self.name!r}, source={self.source!r}, fields=<redacted>)"
        )


def _vault_unavailable() -> HTTPException:
    """A stored credential exists but cannot be opened: fail closed."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"type": "vault_unavailable", "message": _DECRYPT_FAILED_MESSAGE},
    )


def _configuration_error() -> HTTPException:
    """The configured provider is unknown or not an LLM provider."""
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "type": "llm_credential_configuration",
            "message": _CONFIGURATION_MESSAGE,
        },
    )


def _validated_provider(provider_id: str | None) -> credential_catalog.ProviderSpec:
    """Return the catalog spec, or a 503 when it is not an LLM provider.

    An unknown id and a non-LLM id are both configuration errors, never a
    silent fallback to the config key: a caller that asked for a stored
    credential must learn that it cannot have one.
    """
    candidate = (
        provider_id
        if provider_id is not None
        else os.getenv(PROVIDER_ENV, DEFAULT_PROVIDER_ID)
    )
    try:
        spec = credential_catalog.get_provider(candidate)
    except credential_catalog.UnknownProvider:
        raise _configuration_error() from None
    if spec.category != "llm":
        raise _configuration_error()
    return spec


async def resolve_llm_credential(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    entity_id: uuid.UUID | None,
    provider_id: str | None = None,
    name: str = "default",
) -> ResolvedLlmCredential | None:
    """Resolve the effective stored LLM credential, or ``None`` when absent.

    The precedence and the fail-closed decryption live in
    :func:`credential_service.resolve_credential`; this function only narrows
    the answer to the LLM use case and maps its failures onto HTTP.  It never
    reads the deployment key or ``llm_config`` itself, so "no row" stays
    distinguishable from "the deployment default".
    """
    spec = _validated_provider(provider_id)
    try:
        resolved = await credential_service.resolve_credential(
            db,
            provider_id=spec.id,
            user_id=user_id,
            entity_id=entity_id,
            name=name,
        )
    except credential_service.CredentialUnavailable:
        raise _vault_unavailable() from None
    if resolved is None:
        return None
    return ResolvedLlmCredential(
        credential_id=resolved.credential_id,
        provider_id=resolved.provider_id,
        scope_type=resolved.scope_type,
        name=resolved.name,
        fields=dict(resolved.fields),
        source=resolved.source,
    )


@asynccontextmanager
async def use_llm_credential(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    entity_id: uuid.UUID | None,
    provider_id: str | None = None,
) -> AsyncIterator[None]:
    """Install the effective stored key for the duration of the block.

    Vault mode yields without touching the database: the key belongs to
    Katra, and this process must never hold or decrypt it.  With no stored
    row the block runs on today's ``llm_config`` value.  With a row, a
    missing or unopenable key raises 503 before the block starts -- the
    entity row and the config are not fallbacks for a broken credential.
    """
    if llm_vault.vault_enabled():
        yield
        return

    resolved = await resolve_llm_credential(
        db,
        user_id=user_id,
        entity_id=entity_id,
        provider_id=provider_id,
    )
    if resolved is None:
        yield
        return

    api_key = resolved.api_key
    if not api_key:
        raise _vault_unavailable()

    tokens = llm_config.set_request_api_key(api_key, resolved.source)
    try:
        yield
    finally:
        llm_config.reset_request_api_key(tokens)
