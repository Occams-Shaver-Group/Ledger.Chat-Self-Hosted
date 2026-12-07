"""M7/M16 — salted sandbox identifiers and a trusted-proxy client address.

M7: ``email_hash`` was a bare sha256 of the lower-cased address and is both
the redemption identifier and the input to the synthetic account address, so a
leaked table is enumerable.  It is now an HMAC keyed per deployment, versioned
so the old form can still be recognised, and dual-read at redemption.

M16: ``client_ip`` trusted the first ``X-Forwarded-For`` hop from any peer.
It now honours the header only from a ``LOGIN_TRUSTED_PROXY_IPS`` proxy.
"""

from __future__ import annotations

import hashlib
import uuid

import pytest

from src.models.user import User
from src.services import sandbox_service as svc
from tests.unit.test_sandbox_service import EMAIL, LOWER, _FakeSession, verified_link

KEY = "per-deployment-email-hash-key"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(svc.EMAIL_HASH_KEY_ENV, raising=False)
    monkeypatch.delenv("SANDBOX_REDEEM_SECRET", raising=False)
    monkeypatch.delenv("LOGIN_TRUSTED_PROXY_IPS", raising=False)


# ---------------------------------------------------------------------------
# M7 — the persisted identifier
# ---------------------------------------------------------------------------


def test_without_a_key_the_historical_form_is_kept(monkeypatch) -> None:
    """A legacy/unit-test deployment keeps matching its existing rows."""
    assert svc.email_hash(EMAIL) == hashlib.sha256(LOWER.encode()).hexdigest()


def test_a_configured_key_produces_a_versioned_hmac(monkeypatch) -> None:
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, KEY)

    digest = svc.email_hash(EMAIL)

    assert digest.startswith("v2:")
    assert digest != hashlib.sha256(LOWER.encode()).hexdigest()
    assert len(digest) <= 64  # sandbox_redemptions.email_hash is VARCHAR(64)
    assert digest == svc.email_hash("  Visitor@Example.com  ")


def test_the_redeem_secret_is_the_default_key(monkeypatch) -> None:
    """A sandbox deployment cannot forget a NEW variable and stay weak."""
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", "redeem-only")

    assert svc.email_hash(EMAIL).startswith("v2:")


def test_a_different_deployment_gets_a_different_digest(monkeypatch) -> None:
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, "deployment-a")
    first = svc.email_hash(EMAIL)
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, "deployment-b")

    assert svc.email_hash(EMAIL) != first


def test_the_synthetic_address_is_still_stable_and_hex_only(monkeypatch) -> None:
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, KEY)

    address = svc.synthetic_email(EMAIL)

    assert address == svc.synthetic_email("visitor@example.com")
    assert address.startswith("sandbox+")
    assert address.endswith("@sandbox.invalid")
    local = address.split("+", 1)[1].split("@", 1)[0]
    assert len(local) == 16
    assert all(char in "0123456789abcdef" for char in local)
    assert LOWER not in address


def test_the_legacy_address_is_still_offered_for_dual_read(monkeypatch) -> None:
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, KEY)

    addresses = svc.synthetic_emails(EMAIL)

    legacy = hashlib.sha256(LOWER.encode()).hexdigest()[:16]
    assert addresses[0] == svc.synthetic_email(EMAIL)
    assert addresses[1] == f"sandbox+{legacy}@sandbox.invalid"
    assert len(addresses) == 2


def test_no_key_offers_only_one_address(monkeypatch) -> None:
    assert svc.synthetic_emails(EMAIL) == [svc.synthetic_email(EMAIL)]


async def test_a_pre_m7_account_is_reused_after_the_change(monkeypatch) -> None:
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, KEY)
    legacy_address = (
        f"sandbox+{hashlib.sha256(LOWER.encode()).hexdigest()[:16]}@sandbox.invalid"
    )
    legacy_user = User(
        id=uuid.uuid4(),
        email=legacy_address,
        hashed_password="x",
        display_name="Old guest",
        role="accountant",
        is_active=True,
    )
    db = _FakeSession(users=[legacy_user])

    user = await svc._user_for(db, verified_link())

    assert user is legacy_user
    assert db.added == []  # no second account was created


def test_the_redemption_row_stores_the_salted_identifier(monkeypatch) -> None:
    monkeypatch.setenv(svc.EMAIL_HASH_KEY_ENV, KEY)

    assert svc.verify_link(
        e=EMAIL,
        signup_id="3f6a1c62-0000-4000-8000-000000000001",
        exp=1790000000,
        token=svc.link_token(
            EMAIL, "3f6a1c62-0000-4000-8000-000000000001", 1790000000, "s"
        ),
        secret="s",
        now=1789999000,
    ).email_hash.startswith("v2:")


# ---------------------------------------------------------------------------
# M16 — the client address
# ---------------------------------------------------------------------------


class _Client:
    def __init__(self, host: str) -> None:
        self.host = host


class _Request:
    def __init__(self, peer: str | None, forwarded: str = "") -> None:
        self.headers = {"x-forwarded-for": forwarded} if forwarded else {}
        self.client = _Client(peer) if peer is not None else None


def test_xff_is_ignored_from_an_untrusted_peer(monkeypatch) -> None:
    monkeypatch.setenv("LOGIN_TRUSTED_PROXY_IPS", "10.0.0.0/8")
    request = _Request("198.51.100.9", "203.0.113.7, 10.0.0.2")

    assert svc.client_ip(request) == "198.51.100.9"


def test_xff_is_honoured_from_a_trusted_proxy(monkeypatch) -> None:
    monkeypatch.setenv("LOGIN_TRUSTED_PROXY_IPS", "127.0.0.1")
    request = _Request("127.0.0.1", "203.0.113.7, 10.0.0.2")

    # Walked from the right; 10.0.0.2 is the visitor-facing hop.
    assert svc.client_ip(request) == "10.0.0.2"


def test_a_spoofed_leftmost_hop_cannot_choose_the_bucket(monkeypatch) -> None:
    """The rightmost non-proxy hop is the one the nearest proxy appended."""
    monkeypatch.setenv("LOGIN_TRUSTED_PROXY_IPS", "127.0.0.1")
    request = _Request("127.0.0.1", "1.2.3.4, 198.51.100.9")

    assert svc.client_ip(request) == "198.51.100.9"


def test_the_socket_peer_is_used_when_the_header_is_absent(monkeypatch) -> None:
    request = _Request("198.51.100.9")

    assert svc.client_ip(request) == "198.51.100.9"


def test_an_ipv6_peer_is_bucketed_by_64(monkeypatch) -> None:
    request = _Request("2001:db8:1:2:3:4:5:6")

    assert svc.client_ip(request) == "2001:db8:1:2::/64"
