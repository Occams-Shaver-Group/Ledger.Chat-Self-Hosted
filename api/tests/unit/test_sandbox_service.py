"""F1 — sandbox link verification, naming and redemption (service layer).

These tests never open a database: ``_FakeSession`` answers the two queries
``sandbox_service`` makes and records what the service writes, which is enough
to assert the properties that matter — the synthetic address, the role
ceiling, the reuse rule and the absence of a plaintext email anywhere in the
redemption row.

The JWT tests install a throwaway RSA keypair, exactly as ``test_auth_service``
does, so the signing path runs on a machine without the deployment's keys.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import pytest

from src.models.sandbox_redemption import SandboxRedemption
from src.models.user import User
from src.services import auth_service
from src.services import sandbox_service as svc

EMAIL = "Visitor@Example.com"
LOWER = "visitor@example.com"
SIGNUP_ID = "3f6a1c62-0000-4000-8000-000000000001"
SECRET = "link-secret-for-tests"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeSavepoint:
    """Async context manager standing in for ``AsyncSession.begin_nested``."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeSession:
    """The slice of AsyncSession the redeem path uses."""

    def __init__(self, users=(), attempts: int = 0) -> None:
        self.users = {user.email: user for user in users}
        self.attempts = attempts
        self.added: list[object] = []
        self.commits = 0
        self.fail_commit = False

    async def execute(self, stmt):
        params = stmt.compile().params
        email = next(
            (value for value in params.values() if isinstance(value, str)), None
        )
        return _Result(self.users.get(email))

    async def scalar(self, stmt):
        return self.attempts

    def add(self, row: object) -> None:
        self.added.append(row)
        if isinstance(row, User):
            self.users[row.email] = row

    def begin_nested(self) -> _FakeSavepoint:
        """The savepoint the first-time insert uses; a no-op here."""
        return _FakeSavepoint()

    async def flush(self) -> None:
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()

    async def commit(self) -> None:
        if self.fail_commit:
            raise RuntimeError("database is down")
        self.commits += 1

    async def refresh(self, obj: object) -> None:
        now = datetime.now(timezone.utc)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now

    def rows(self) -> list[SandboxRedemption]:
        return [r for r in self.added if isinstance(r, SandboxRedemption)]


@pytest.fixture
def jwt_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    """Sign with a throwaway keypair, or HS256 when RS256 cannot load.

    The deployment signs RS256 with a real keypair, and that is what these
    tests use when the venv's ``cryptography`` bindings load. On a machine
    whose native module is broken (the same reason two JWT tests in
    ``test_auth_service`` skip) the fixture falls back to an HMAC secret so
    the encode → decode path still runs: the claims under test are ours, not
    the algorithm's.
    """
    import src.services.auth_service as auth_service_module

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        monkeypatch.setattr(auth_service_module, "JWT_PRIVATE_KEY", private_pem)
        monkeypatch.setattr(auth_service_module, "JWT_PUBLIC_KEY", public_pem)
        return "RS256"
    except Exception:  # noqa: BLE001 — an unusable crypto stack, not a test bug
        secret = "sandbox-test-secret-sandbox-test-secret"
        monkeypatch.setattr(auth_service_module, "ALGORITHM", "HS256")
        monkeypatch.setattr(auth_service_module, "JWT_PRIVATE_KEY", secret)
        monkeypatch.setattr(auth_service_module, "JWT_PUBLIC_KEY", secret)
        return "HS256"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SANDBOX_MODE",
        "SANDBOX_LINK_SECRET",
        "SANDBOX_REDEEM_SECRET",
        "SANDBOX_USER_ROLE",
    ):
        monkeypatch.delenv(name, raising=False)


def verified_link(now: Optional[float] = None, email: str = EMAIL):
    moment = time.time() if now is None else now
    exp = int(moment) + 3600
    token = svc.link_token(email, SIGNUP_ID, exp, SECRET)
    return svc.verify_link(
        e=email,
        signup_id=SIGNUP_ID,
        exp=exp,
        token=token,
        secret=SECRET,
        now=moment,
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_sandbox_mode_is_off_unless_it_is_exactly_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert svc.sandbox_enabled() is False
    monkeypatch.setenv("SANDBOX_MODE", "0")
    assert svc.sandbox_enabled() is False
    monkeypatch.setenv("SANDBOX_MODE", "true")
    assert svc.sandbox_enabled() is False
    monkeypatch.setenv("SANDBOX_MODE", "1")
    assert svc.sandbox_enabled() is True


def test_the_default_sandbox_role_is_accountant() -> None:
    assert svc.sandbox_role() == "accountant"


def test_a_bookkeeper_sandbox_role_is_honoured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_USER_ROLE", "bookkeeper")
    assert svc.sandbox_role() == "bookkeeper"


@pytest.mark.parametrize("role", ["owner", "admin", "viewer", "root"])
def test_a_sandbox_role_outside_the_allowed_pair_is_clamped(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    monkeypatch.setenv("SANDBOX_USER_ROLE", role)
    assert svc.sandbox_role() == "accountant"


# ---------------------------------------------------------------------------
# Naming and hashing
# ---------------------------------------------------------------------------


def test_the_synthetic_address_is_derived_from_the_address_hash() -> None:
    address = svc.synthetic_email(EMAIL)
    expected_local = hashlib.sha256(LOWER.encode()).hexdigest()[:16]

    assert address == f"sandbox+{expected_local}@sandbox.invalid"
    assert LOWER not in address


def test_the_synthetic_address_is_stable_for_the_same_address() -> None:
    assert svc.synthetic_email(EMAIL) == svc.synthetic_email("visitor@example.com")


def test_a_second_attempt_gets_a_suffixed_address() -> None:
    base = svc.synthetic_email(EMAIL)
    second = svc.synthetic_email(EMAIL, 2)

    assert second != base
    assert second.endswith("@sandbox.invalid")
    assert "-2@" in second


def test_the_display_name_carries_the_first_four_hash_characters() -> None:
    expected = hashlib.sha256(LOWER.encode()).hexdigest()[:4]

    assert svc.synthetic_display_name(EMAIL) == f"Sandbox guest {expected}"


def test_email_hash_is_the_sha256_of_the_lower_cased_address() -> None:
    assert svc.email_hash(EMAIL) == hashlib.sha256(LOWER.encode()).hexdigest()


def test_hash_ip_salts_the_address_and_leaves_an_absent_one_empty() -> None:
    assert svc.hash_ip("203.0.113.7", "s3cret") == hashlib.sha256(
        b"s3cret203.0.113.7"
    ).hexdigest()
    assert svc.hash_ip("", "s3cret") is None


def test_client_ip_prefers_the_first_forwarded_hop() -> None:
    class _Request:
        headers = {"x-forwarded-for": "203.0.113.7, 10.0.0.2"}
        client = None

    assert svc.client_ip(_Request()) == "203.0.113.7"


def test_client_ip_falls_back_to_the_socket_address() -> None:
    class _Client:
        host = "127.0.0.1"

    class _Request:
        headers: dict = {}
        client = _Client()

    assert svc.client_ip(_Request()) == "127.0.0.1"


def test_a_user_agent_is_clipped_to_the_column() -> None:
    assert svc.clip_user_agent("x" * 900) == "x" * 300
    assert svc.clip_user_agent("") is None
    assert svc.clip_user_agent(None) is None


# ---------------------------------------------------------------------------
# verify_link
# ---------------------------------------------------------------------------


def test_a_valid_link_verifies_and_normalises_the_address() -> None:
    link = verified_link()

    assert link.email == LOWER
    assert link.email_hash == svc.email_hash(EMAIL)
    assert str(link.signup_id) == SIGNUP_ID


def test_the_token_is_the_documented_hmac_truncated_to_32_hex() -> None:
    expected = hmac.new(
        SECRET.encode(),
        f"sandbox:{LOWER}:{SIGNUP_ID}:1790000000".encode(),
        hashlib.sha256,
    ).hexdigest()[:32]

    assert svc.link_token(EMAIL, SIGNUP_ID, 1790000000, SECRET) == expected
    assert len(expected) == 32


def test_a_tampered_token_is_refused() -> None:
    link = verified_link()
    token = svc.link_token(EMAIL, SIGNUP_ID, link.exp, SECRET)
    tampered = ("0" if token[0] != "0" else "1") + token[1:]

    with pytest.raises(svc.SandboxLinkError):
        svc.verify_link(
            e=EMAIL,
            signup_id=SIGNUP_ID,
            exp=link.exp,
            token=tampered,
            secret=SECRET,
        )


def test_a_link_signed_with_another_secret_is_refused() -> None:
    exp = int(time.time()) + 3600
    token = svc.link_token(EMAIL, SIGNUP_ID, exp, "some-other-secret")

    with pytest.raises(svc.SandboxLinkError):
        svc.verify_link(
            e=EMAIL, signup_id=SIGNUP_ID, exp=exp, token=token, secret=SECRET
        )


def test_an_expired_link_is_refused_beyond_the_clock_skew() -> None:
    now = time.time()
    exp = int(now) - 61
    token = svc.link_token(EMAIL, SIGNUP_ID, exp, SECRET)

    with pytest.raises(svc.SandboxLinkError):
        svc.verify_link(
            e=EMAIL,
            signup_id=SIGNUP_ID,
            exp=exp,
            token=token,
            secret=SECRET,
            now=now,
        )


def test_a_link_inside_the_clock_skew_still_verifies() -> None:
    now = time.time()
    exp = int(now) - 30
    token = svc.link_token(EMAIL, SIGNUP_ID, exp, SECRET)

    link = svc.verify_link(
        e=EMAIL,
        signup_id=SIGNUP_ID,
        exp=exp,
        token=token,
        secret=SECRET,
        now=now,
    )
    assert link.exp == exp


def test_a_link_further_than_ninety_days_ahead_is_refused() -> None:
    now = time.time()
    exp = int(now) + svc.MAX_FUTURE_SECONDS + 1
    token = svc.link_token(EMAIL, SIGNUP_ID, exp, SECRET)

    with pytest.raises(svc.SandboxLinkError):
        svc.verify_link(
            e=EMAIL,
            signup_id=SIGNUP_ID,
            exp=exp,
            token=token,
            secret=SECRET,
            now=now,
        )


def test_an_unset_link_secret_is_a_configuration_error_not_a_bad_link() -> None:
    with pytest.raises(svc.SandboxNotConfiguredError):
        svc.verify_link(
            e=EMAIL, signup_id=SIGNUP_ID, exp=0, token="t", secret=""
        )


def test_a_unicode_token_is_refused_instead_of_raising() -> None:
    exp = int(time.time()) + 3600

    with pytest.raises(svc.SandboxLinkError):
        svc.verify_link(
            e=EMAIL,
            signup_id=SIGNUP_ID,
            exp=exp,
            token="é" * 32,
            secret=SECRET,
        )


def test_an_address_without_an_at_sign_is_refused() -> None:
    exp = int(time.time()) + 3600
    token = svc.link_token("not-an-address", SIGNUP_ID, exp, SECRET)

    with pytest.raises(svc.SandboxLinkError):
        svc.verify_link(
            e="not-an-address",
            signup_id=SIGNUP_ID,
            exp=exp,
            token=token,
            secret=SECRET,
        )


def test_a_non_uuid_signup_id_is_kept_out_of_the_column() -> None:
    assert svc.parse_signup_id(SIGNUP_ID) == uuid.UUID(SIGNUP_ID)
    assert svc.parse_signup_id("not-a-uuid") is None
    assert svc.parse_signup_id(None) is None


# ---------------------------------------------------------------------------
# The service secret
# ---------------------------------------------------------------------------


def test_an_unset_redeem_secret_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(svc.SandboxNotConfiguredError) as excinfo:
        svc.check_service_secret("anything")
    assert excinfo.value.status_code == 503


def test_a_wrong_or_missing_service_secret_is_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", "right")
    svc.check_service_secret("right")

    with pytest.raises(svc.SandboxForbiddenError):
        svc.check_service_secret("wrong")
    with pytest.raises(svc.SandboxForbiddenError):
        svc.check_service_secret(None)


# ---------------------------------------------------------------------------
# Rate limit
# ---------------------------------------------------------------------------


async def test_the_thirty_first_attempt_in_the_window_is_rate_limited() -> None:
    await svc.check_rate_limit(_FakeSession(attempts=29), "ip-hash")

    with pytest.raises(svc.SandboxRateLimitedError):
        await svc.check_rate_limit(_FakeSession(attempts=30), "ip-hash")


async def test_an_unknown_address_is_never_rate_limited() -> None:
    await svc.check_rate_limit(_FakeSession(attempts=10_000), None)


# ---------------------------------------------------------------------------
# redeem
# ---------------------------------------------------------------------------


async def test_redeem_creates_an_accountant_with_a_synthetic_address(
    jwt_keys: None,
) -> None:
    db = _FakeSession()
    link = verified_link()

    result = await svc.redeem(db, link, ip_hash="ip-hash", user_agent="pytest")

    user = result.user
    assert user.role == "accountant"
    assert user.is_active is True
    assert user.email == svc.synthetic_email(EMAIL)
    assert LOWER not in user.email
    assert user.display_name.startswith("Sandbox guest ")

    payload = auth_service.decode_access_token(result.access_token)
    assert payload is not None
    assert payload["sub"] == str(user.id)
    assert payload["role"] == "accountant"

    rows = db.rows()
    assert len(rows) == 1
    assert rows[0].user_id == user.id
    assert rows[0].email_hash == svc.email_hash(EMAIL)
    assert rows[0].ip_hash == "ip-hash"
    assert rows[0].user_agent == "pytest"


async def test_a_repeat_link_reuses_the_same_user_and_writes_another_row(
    jwt_keys: None,
) -> None:
    db = _FakeSession()
    monkeypatch_link = verified_link()

    first = await svc.redeem(db, monkeypatch_link)
    second = await svc.redeem(db, monkeypatch_link)

    assert first.user.id == second.user.id
    assert len(db.rows()) == 2
    assert db.rows()[0].user_id == db.rows()[1].user_id
    first_claims = auth_service.decode_access_token(first.access_token)
    second_claims = auth_service.decode_access_token(second.access_token)
    assert first_claims["sub"] == second_claims["sub"] == str(first.user.id)


async def test_an_existing_privileged_row_is_never_reused(
    jwt_keys: None,
) -> None:
    squatter = User(
        email=svc.synthetic_email(EMAIL),
        hashed_password="x",
        display_name="Squatter",
        role="owner",
        is_active=True,
    )
    db = _FakeSession(users=[squatter])

    result = await svc.redeem(db, verified_link())

    assert result.user.role == "accountant"
    assert result.user.email == svc.synthetic_email(EMAIL, 2)


async def test_a_deactivated_row_is_not_reused(jwt_keys: None) -> None:
    dormant = User(
        email=svc.synthetic_email(EMAIL),
        hashed_password="x",
        display_name="Dormant",
        role="accountant",
        is_active=False,
    )
    db = _FakeSession(users=[dormant])

    result = await svc.redeem(db, verified_link())

    assert result.user.email == svc.synthetic_email(EMAIL, 2)


async def test_a_misconfigured_role_never_reaches_the_user_row(
    jwt_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_USER_ROLE", "owner")

    result = await svc.redeem(_FakeSession(), verified_link())

    assert result.user.role == "accountant"


async def test_the_expiry_reported_and_signed_is_the_configured_ttl(
    jwt_keys: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth_service, "ACCESS_TOKEN_TTL", 28800)

    result = await svc.redeem(_FakeSession(), verified_link())

    assert result.expires_in == 28800
    payload = auth_service.decode_access_token(result.access_token)
    assert payload["exp"] - payload["iat"] == 28800


async def test_no_plaintext_address_lands_in_any_written_row(
    jwt_keys: None,
) -> None:
    db = _FakeSession()
    await svc.redeem(db, verified_link())

    written = [user.email for user in db.users.values()] + [
        str(row.email_hash) for row in db.rows()
    ]
    assert all(LOWER not in value for value in written)


async def test_a_database_failure_while_recording_a_failure_is_swallowed() -> None:
    db = _FakeSession()
    db.fail_commit = True

    await svc.record_failure(
        db,
        email_hash=svc.email_hash(EMAIL),
        signup_id=None,
        token_exp=1790000000,
        ip_hash=None,
        user_agent=None,
    )

    assert db.commits == 0


async def test_an_absurd_expiry_is_clamped_into_the_column() -> None:
    db = _FakeSession()

    await svc.record_attempt(
        db,
        email_hash=svc.email_hash(EMAIL),
        signup_id=None,
        token_exp=10**40,
        ip_hash=None,
        user_agent=None,
    )

    assert db.rows()[0].token_exp == 2**63 - 1
