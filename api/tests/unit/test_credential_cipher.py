"""Unit tests for the credential cipher (CONTRACT-KEYS-1).

The cipher is the only place a secret becomes bytes at rest, so the tests
assert the properties an attacker or an operator depends on: a round-trip is
exact, the plaintext is not present in the ciphertext, every part of the AAD
is load-bearing, tampering fails, and a missing or malformed master key is a
stable "unavailable" rather than a default key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid

import pytest

from src.services.credential_cipher import (
    CredentialCipher,
    CredentialCipherError,
    CredentialCipherUnavailable,
    CredentialDecryptionError,
    CredentialKeyVersionUnavailable,
    EncryptedSecret,
    generate_master_key,
)

#: A fixed raw key: tests never depend on the process environment.
KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))
CREDENTIAL_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
OWNER_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")

SECRET = "sk-test-cipher-000000000000000001"
FIELDS = {"api_key": SECRET, "base_url": "https://llm.example.test/v1"}


def _canonical(fields: dict[str, str]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _encrypt(
    cipher: CredentialCipher,
    *,
    fields: dict[str, str] | None = None,
    credential_id: uuid.UUID = CREDENTIAL_ID,
    provider_id: str = "llm.deepseek",
    scope_type: str = "user",
    owner_id: uuid.UUID = OWNER_ID,
) -> EncryptedSecret:
    return cipher.encrypt(
        fields if fields is not None else FIELDS,
        credential_id=credential_id,
        provider_id=provider_id,
        scope_type=scope_type,
        owner_id=owner_id,
    )


def _decrypt(
    cipher: CredentialCipher,
    secret: EncryptedSecret,
    *,
    credential_id: uuid.UUID = CREDENTIAL_ID,
    provider_id: str = "llm.deepseek",
    scope_type: str = "user",
    owner_id: uuid.UUID = OWNER_ID,
    key_version: str | None = None,
) -> dict[str, str]:
    return cipher.decrypt(
        ciphertext=secret.ciphertext,
        nonce=secret.nonce,
        key_version=key_version if key_version is not None else secret.key_version,
        credential_id=credential_id,
        provider_id=provider_id,
        scope_type=scope_type,
        owner_id=owner_id,
    )


def test_round_trip_is_exact_and_the_plaintext_is_not_in_the_ciphertext() -> None:
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)

    assert _decrypt(cipher, secret) == FIELDS
    assert secret.key_version == "v1"
    assert len(secret.nonce) == 12
    assert secret.field_names == ("api_key", "base_url")
    assert _canonical(FIELDS) not in secret.ciphertext
    assert SECRET.encode("utf-8") not in secret.ciphertext


def test_fingerprint_is_stable_and_the_nonce_is_not() -> None:
    cipher = CredentialCipher(KEY)
    first = _encrypt(cipher)
    second = _encrypt(cipher)

    assert first.fingerprint == second.fingerprint
    assert first.nonce != second.nonce
    assert first.ciphertext != second.ciphertext
    assert first.fingerprint == hashlib.sha256(_canonical(FIELDS)).hexdigest()[:16]


def test_a_wrong_key_cannot_decrypt() -> None:
    secret = _encrypt(CredentialCipher(KEY))

    with pytest.raises(CredentialDecryptionError) as exc_info:
        _decrypt(CredentialCipher(OTHER_KEY), secret)

    assert exc_info.value.args[0] == "authentication_failed"
    assert SECRET not in str(exc_info.value)


@pytest.mark.parametrize(
    "aad_override",
    [
        {"credential_id": uuid.uuid4()},
        {"provider_id": "llm.jev"},
        {"scope_type": "entity"},
        {"owner_id": uuid.uuid4()},
    ],
    ids=["credential_id", "provider_id", "scope_type", "owner_id"],
)
def test_every_part_of_the_aad_is_load_bearing(aad_override: dict) -> None:
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)

    with pytest.raises(CredentialDecryptionError):
        _decrypt(cipher, secret, **aad_override)


def test_tampered_ciphertext_fails() -> None:
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)
    tampered = bytearray(secret.ciphertext)
    tampered[0] ^= 0x01

    with pytest.raises(CredentialDecryptionError):
        cipher.decrypt(
            ciphertext=bytes(tampered),
            nonce=secret.nonce,
            key_version=secret.key_version,
            credential_id=CREDENTIAL_ID,
            provider_id="llm.deepseek",
            scope_type="user",
            owner_id=OWNER_ID,
        )


def test_tampered_nonce_fails() -> None:
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)
    tampered = bytearray(secret.nonce)
    tampered[-1] ^= 0x01

    with pytest.raises(CredentialDecryptionError):
        cipher.decrypt(
            ciphertext=secret.ciphertext,
            nonce=bytes(tampered),
            key_version=secret.key_version,
            credential_id=CREDENTIAL_ID,
            provider_id="llm.deepseek",
            scope_type="user",
            owner_id=OWNER_ID,
        )


def test_truncated_ciphertext_fails_closed() -> None:
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)

    with pytest.raises(CredentialDecryptionError):
        cipher.decrypt(
            ciphertext=b"",
            nonce=secret.nonce,
            key_version=secret.key_version,
            credential_id=CREDENTIAL_ID,
            provider_id="llm.deepseek",
            scope_type="user",
            owner_id=OWNER_ID,
        )


def test_from_env_without_a_key_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CREDENTIALS_MASTER_KEY", raising=False)

    with pytest.raises(CredentialCipherUnavailable) as exc_info:
        CredentialCipher.from_env()

    assert exc_info.value.args[0] == "missing_master_key"


@pytest.mark.parametrize(
    "value",
    ["", "   ", "not-base64!!", base64.b64encode(b"x" * 31).decode("ascii")],
    ids=["empty", "whitespace", "non_base64", "31_bytes"],
)
def test_from_env_rejects_a_malformed_key(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", value)

    with pytest.raises(CredentialCipherUnavailable) as exc_info:
        CredentialCipher.from_env()

    assert exc_info.value.args[0] in {"missing_master_key", "invalid_master_key"}


def test_from_env_reads_the_key_and_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "  " + base64.b64encode(KEY).decode() + "\n")
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY_ID", "v7")

    cipher = CredentialCipher.from_env()

    assert cipher.key_version == "v7"
    assert _decrypt(cipher, _encrypt(cipher)) == FIELDS


def test_from_env_defaults_the_version_to_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", base64.b64encode(KEY).decode())
    monkeypatch.delenv("CREDENTIALS_MASTER_KEY_ID", raising=False)

    assert CredentialCipher.from_env().key_version == "v1"


def test_generate_master_key_is_32_random_bytes() -> None:
    first = generate_master_key()
    second = generate_master_key()

    assert len(base64.b64decode(first, validate=True)) == 32
    assert first != second


def test_a_different_key_version_is_unavailable() -> None:
    cipher = CredentialCipher(KEY, key_version="v1")
    secret = _encrypt(cipher)

    with pytest.raises(CredentialKeyVersionUnavailable):
        _decrypt(cipher, secret, key_version="v2")


def test_constructing_a_cipher_with_a_wrong_length_key_is_unavailable() -> None:
    with pytest.raises(CredentialCipherUnavailable):
        CredentialCipher(b"short")


def test_repr_and_errors_never_contain_a_secret() -> None:
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)

    assert SECRET not in repr(secret)
    assert "ciphertext" not in repr(secret)
    assert secret.fingerprint in repr(secret)

    wrong = CredentialCipher(OTHER_KEY)
    with pytest.raises(CredentialDecryptionError) as exc_info:
        _decrypt(wrong, secret)
    message = str(exc_info.value)
    assert SECRET not in message
    assert base64.b64encode(KEY).decode() not in message


def test_encrypt_rejects_non_string_values_and_empty_field_names() -> None:
    cipher = CredentialCipher(KEY)

    with pytest.raises(CredentialCipherError):
        cipher.encrypt(
            {"api_key": 12345},  # type: ignore[dict-item]
            credential_id=CREDENTIAL_ID,
            provider_id="llm.deepseek",
            scope_type="user",
            owner_id=OWNER_ID,
        )

    with pytest.raises(CredentialCipherError):
        cipher.encrypt(
            {"": SECRET},
            credential_id=CREDENTIAL_ID,
            provider_id="llm.deepseek",
            scope_type="user",
            owner_id=OWNER_ID,
        )


def test_decrypting_with_a_different_row_identity_cannot_succeed() -> None:
    """The "move a ciphertext into another row" attack, end to end."""
    cipher = CredentialCipher(KEY)
    secret = _encrypt(cipher)

    with pytest.raises(CredentialDecryptionError):
        cipher.decrypt(
            ciphertext=secret.ciphertext,
            nonce=secret.nonce,
            key_version=secret.key_version,
            credential_id=uuid.uuid4(),
            provider_id="llm.deepseek",
            scope_type="entity",
            owner_id=OWNER_ID,
        )
