"""AES-256-GCM envelope for stored integration credentials (CONTRACT-KEYS-1).

THE THREE INVARIANTS
--------------------
1. **The plaintext never leaves this module in a stored form.**  A secret is
   JSON-encoded, encrypted with a per-write 12-byte nonce, and only the
   ciphertext / nonce / key version / fingerprint are handed back.
2. **A ciphertext belongs to exactly one row.**  The AAD is canonical JSON of
   ``{credential_id, provider_id, scope_type, owner_id, key_version}``.  Copy
   a ciphertext into another row, or change a row's scope or owner, and
   authentication fails — the database cannot be edited into a disclosure.
3. **A missing or malformed master key is "unavailable", never a default.**
   There is no fallback key and no plaintext mode.  ``from_env`` raises
   :class:`CredentialCipherUnavailable` with a stable reason instead.

ERRORS NAME A CLASS OF FAILURE
------------------------------
``missing_master_key``, ``invalid_master_key``, ``wrong_key_version``,
``authentication_failed``.  No message contains the key, the plaintext, the
ciphertext or the nonce — a traceback must never be a leak.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: AES-256 -> 32 bytes.  A short key is a misconfiguration, not a smaller cipher.
KEY_BYTES = 32
NONCE_BYTES = 12
FINGERPRINT_HEX_CHARS = 16

#: Deployment-supplied master key: base64 (standard alphabet) of 32 bytes.
ENV_MASTER_KEY = "CREDENTIALS_MASTER_KEY"
ENV_MASTER_KEY_ID = "CREDENTIALS_MASTER_KEY_ID"
DEFAULT_KEY_VERSION = "v1"


class CredentialCipherError(Exception):
    """Base class; a caller may catch this to mean "the vault itself failed"."""


class CredentialCipherUnavailable(CredentialCipherError):
    """The master key is missing or malformed: the vault cannot operate."""


class CredentialKeyVersionUnavailable(CredentialCipherUnavailable):
    """The row was written under a key version this process does not hold."""


class CredentialDecryptionError(CredentialCipherError):
    """Authentication failed: tampered ciphertext/nonce or a mismatched AAD."""


@dataclass(frozen=True)
class EncryptedSecret:
    """What one encryption produces; deliberately contains no plaintext."""

    ciphertext: bytes = field(repr=False)
    nonce: bytes = field(repr=False)
    key_version: str
    fingerprint: str
    field_names: tuple[str, ...]


def generate_master_key() -> str:
    """Return a fresh master key: base64 of 32 cryptographically random bytes."""
    return base64.b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def _canonical_json(payload: Mapping[str, object]) -> bytes:
    # The exact form is part of the contract: it is both the plaintext and the
    # AAD, so the fingerprint depends on it byte for byte.
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _aad(
    *,
    credential_id: uuid.UUID,
    provider_id: str,
    scope_type: str,
    owner_id: uuid.UUID,
    key_version: str,
) -> bytes:
    return _canonical_json(
        {
            "credential_id": str(credential_id),
            "provider_id": provider_id,
            "scope_type": scope_type,
            "owner_id": str(owner_id),
            "key_version": key_version,
        }
    )


class CredentialCipher:
    """Encrypt/decrypt field maps bound to one credential row."""

    def __init__(self, key: bytes, key_version: str = DEFAULT_KEY_VERSION) -> None:
        if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
            raise CredentialCipherUnavailable("invalid_master_key")
        if not key_version or not isinstance(key_version, str):
            raise CredentialCipherUnavailable("invalid_key_version")
        self._key = bytes(key)
        self._key_version = key_version

    @property
    def key_version(self) -> str:
        return self._key_version

    @classmethod
    def from_env(cls) -> "CredentialCipher":
        """Build from ``CREDENTIALS_MASTER_KEY``/``CREDENTIALS_MASTER_KEY_ID``.

        Missing, empty, non-base64 or not-32-bytes all raise
        :class:`CredentialCipherUnavailable`.  There is no default key.
        """
        raw = os.environ.get(ENV_MASTER_KEY, "")
        cleaned = raw.strip() if isinstance(raw, str) else ""
        if not cleaned:
            raise CredentialCipherUnavailable("missing_master_key")
        try:
            key = base64.b64decode(cleaned, validate=True)
        except (binascii.Error, ValueError):
            raise CredentialCipherUnavailable("invalid_master_key") from None
        if len(key) != KEY_BYTES:
            raise CredentialCipherUnavailable("invalid_master_key")
        version = os.environ.get(ENV_MASTER_KEY_ID, "").strip() or DEFAULT_KEY_VERSION
        return cls(key, version)

    def encrypt(
        self,
        fields: Mapping[str, str],
        *,
        credential_id: uuid.UUID,
        provider_id: str,
        scope_type: str,
        owner_id: uuid.UUID,
    ) -> EncryptedSecret:
        """Encrypt a field map; the AAD binds it to this row's identity."""
        payload: dict[str, str] = {}
        for name, value in dict(fields).items():
            if not isinstance(name, str) or not name:
                raise CredentialCipherError("invalid_field_name")
            if not isinstance(value, str):
                raise CredentialCipherError("invalid_field_value")
            payload[name] = value

        plaintext = _canonical_json(payload)
        nonce = os.urandom(NONCE_BYTES)
        aad = _aad(
            credential_id=credential_id,
            provider_id=provider_id,
            scope_type=scope_type,
            owner_id=owner_id,
            key_version=self._key_version,
        )
        ciphertext = AESGCM(self._key).encrypt(nonce, plaintext, aad)
        return EncryptedSecret(
            ciphertext=ciphertext,
            nonce=nonce,
            key_version=self._key_version,
            fingerprint=hashlib.sha256(plaintext).hexdigest()[:FINGERPRINT_HEX_CHARS],
            field_names=tuple(sorted(payload)),
        )

    def decrypt(
        self,
        *,
        ciphertext: bytes,
        nonce: bytes,
        key_version: str,
        credential_id: uuid.UUID,
        provider_id: str,
        scope_type: str,
        owner_id: uuid.UUID,
    ) -> dict[str, str]:
        """Rebuild the AAD and authenticate; any mismatch is a decryption error."""
        if key_version != self._key_version:
            raise CredentialKeyVersionUnavailable("wrong_key_version")

        aad = _aad(
            credential_id=credential_id,
            provider_id=provider_id,
            scope_type=scope_type,
            owner_id=owner_id,
            key_version=self._key_version,
        )
        try:
            plaintext = AESGCM(self._key).decrypt(nonce, ciphertext, aad)
        except (InvalidTag, ValueError):
            raise CredentialDecryptionError("authentication_failed") from None

        try:
            decoded = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise CredentialDecryptionError("invalid_payload") from None
        if not isinstance(decoded, dict):
            raise CredentialDecryptionError("invalid_payload")
        result: dict[str, str] = {}
        for name, value in decoded.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise CredentialDecryptionError("invalid_payload")
            result[name] = value
        return result
