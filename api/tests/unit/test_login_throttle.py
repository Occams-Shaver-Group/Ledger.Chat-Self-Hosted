"""CWE-307 — the login throttle's keys, windows and control flow.

The SQL itself is proved against a real Postgres in
``tests/integration/test_login_throttle_pg.py``; these tests pin the parts a
mock can answer honestly: key normalisation, trusted-proxy handling, the
window arithmetic, and the ORDER of the two checks around the recorded
attempt (record BEFORE the password is verified).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from src.services import login_throttle as svc


def _request(peer: str = "203.0.113.9", forwarded: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "query_string": b"",
            "headers": headers,
            "client": (peer, 4242),
            "server": ("testserver", 80),
            "scheme": "http",
        }
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_defaults_are_the_documented_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "LOGIN_MAX_ATTEMPTS_PER_ACCOUNT",
        "LOGIN_MAX_ATTEMPTS_PER_IP",
        "LOGIN_ATTEMPT_WINDOW_SECONDS",
        "LOGIN_ATTEMPT_RETENTION_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)

    assert svc.max_attempts_per_account() == 10
    assert svc.max_attempts_per_ip() == 100
    assert svc.window_seconds() == 900
    assert svc.retention_days() == 7


@pytest.mark.parametrize(
    "raw,expected",
    [("3", 3), ("0", 1), ("999999", 1000), ("not-a-number", 10), ("", 10)],
)
def test_account_limit_is_clamped(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: int
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", raw)
    assert svc.max_attempts_per_account() == expected


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


def test_email_hash_normalises_case_and_whitespace() -> None:
    assert svc.email_hash("  John@Example.COM ") == svc.email_hash(
        "john@example.com"
    )


def test_hash_salt_changes_the_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    without = svc.email_hash("john@example.com")
    monkeypatch.setenv("LOGIN_HASH_SALT", "a-deployment-secret")
    assert svc.email_hash("john@example.com") != without


def test_x_forwarded_for_is_ignored_from_an_untrusted_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The header is attacker-supplied until a proxy proves otherwise."""
    monkeypatch.delenv("LOGIN_TRUSTED_PROXY_IPS", raising=False)
    bucket = svc.client_bucket(_request("198.51.100.7", "1.2.3.4"))
    assert bucket == "198.51.100.7"


def test_x_forwarded_for_is_believed_from_a_trusted_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOGIN_TRUSTED_PROXY_IPS", "127.0.0.1")
    bucket = svc.client_bucket(_request("127.0.0.1", "198.51.100.7"))
    assert bucket == "198.51.100.7"


def test_the_rightmost_untrusted_hop_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client-supplied prefix must not beat the hop the proxy appended."""
    monkeypatch.setenv("LOGIN_TRUSTED_PROXY_IPS", "127.0.0.1,10.0.0.0/8")
    bucket = svc.client_bucket(
        _request("127.0.0.1", "1.2.3.4, 198.51.100.7, 10.0.0.5")
    )
    assert bucket == "198.51.100.7"


def test_ipv6_is_counted_by_its_64() -> None:
    first = svc.client_bucket(_request("2001:db8:1:2::1"))
    second = svc.client_bucket(_request("2001:db8:1:2::ffff"))
    other = svc.client_bucket(_request("2001:db8:1:3::1"))
    assert first == second == "2001:db8:1:2::/64"
    assert other != first


def test_a_port_and_an_ipv4_mapped_address_normalise() -> None:
    assert svc.client_bucket(_request("203.0.113.9:5555")) == "203.0.113.9"
    assert svc.client_bucket(_request("::ffff:203.0.113.9")) == "203.0.113.9"


def test_no_address_means_no_ip_key() -> None:
    request = _request()
    request.scope["client"] = None
    assert svc.client_bucket(request) is None
    assert svc.ip_hash(None) is None


# ---------------------------------------------------------------------------
# Window arithmetic
# ---------------------------------------------------------------------------


def test_retry_after_measures_the_oldest_counted_attempt() -> None:
    now = datetime.now(timezone.utc)
    oldest = now - timedelta(seconds=600)
    assert 299 <= svc._retry_after(oldest, now, 900) <= 301


def test_retry_after_is_bounded() -> None:
    now = datetime.now(timezone.utc)
    assert svc._retry_after(None, now, 900) == 900
    assert svc._retry_after(now - timedelta(days=1), now, 900) == 1


# ---------------------------------------------------------------------------
# Control flow — the row is written BETWEEN the two checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_allowed_attempt_is_recorded_between_two_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    async def _refusal(db, email_hash, ip_hash, *, upcoming, now=None):
        calls.append(upcoming)
        return None

    async def _record(db, email_hash, ip_hash):
        calls.append("record")
        return SimpleNamespace(email_hash=email_hash, ip_hash=ip_hash)

    monkeypatch.setattr(svc, "_refusal", _refusal)
    monkeypatch.setattr(svc, "_record", _record)

    attempt = await svc.enforce(AsyncMock(), email="A@B.com", ip="203.0.113.9")

    assert attempt is not None
    assert calls == [1, "record", 0]


@pytest.mark.asyncio
async def test_a_refused_first_check_does_not_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = []

    async def _refusal(*args, **kwargs):
        return 120

    async def _record(*args, **kwargs):  # pragma: no cover - must not run
        recorded.append(True)

    monkeypatch.setattr(svc, "_refusal", _refusal)
    monkeypatch.setattr(svc, "_record", _record)

    with pytest.raises(svc.LoginThrottled) as exc:
        await svc.enforce(AsyncMock(), email="a@b.com", ip=None)

    assert exc.value.retry_after == 120
    assert recorded == []


@pytest.mark.asyncio
async def test_a_refused_second_check_keeps_the_recorded_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = iter([None, 60])

    async def _refusal(*args, **kwargs):
        return next(values)

    recorded = []

    async def _record(db, email_hash, ip_hash):
        recorded.append((email_hash, ip_hash))
        return SimpleNamespace(email_hash=email_hash, ip_hash=ip_hash)

    monkeypatch.setattr(svc, "_refusal", _refusal)
    monkeypatch.setattr(svc, "_record", _record)

    with pytest.raises(svc.LoginThrottled) as exc:
        await svc.enforce(AsyncMock(), email="a@b.com", ip="203.0.113.9")

    assert exc.value.retry_after == 60
    assert len(recorded) == 1


@pytest.mark.asyncio
async def test_record_success_marks_the_row() -> None:
    attempt = SimpleNamespace(succeeded=False)
    db = AsyncMock()

    await svc.record_success(db, attempt)

    assert attempt.succeeded is True
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_record_success_never_undoes_a_verified_login() -> None:
    attempt = SimpleNamespace(succeeded=False)
    db = AsyncMock()
    db.commit.side_effect = RuntimeError("database went away")

    await svc.record_success(db, attempt)  # must not raise

    assert attempt.succeeded is True
