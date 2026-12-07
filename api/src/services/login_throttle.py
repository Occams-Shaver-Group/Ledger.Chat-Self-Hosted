"""Login throttling for ``POST /api/v1/auth/login`` (CWE-307).

The route ran a bcrypt verification for every request with no counter, so an
internet-facing deployment allowed unlimited password guessing — and a cheap
CPU-exhaustion lever — against a financial system.

This module keeps two counters in Postgres, per submitted account and per
caller, because the deployment runs more than one API process: an in-memory
counter would be split by the process count and reset on restart. Postgres is
already required for the user lookup, so the limit fails closed with it rather
than introducing a second dependency.

Three rules keep it honest:

* **The attempt row is written BEFORE the password is checked.** Checking
  first and recording afterwards lets a concurrent burst pass the same check;
  the row is the lock, not a log written after the fact.
* **The key is the submitted address, never a user row.** An address with no
  account is counted exactly like one with an account, so a 429 cannot be used
  to enumerate users.
* **A successful login resets the account window**, by counting only attempts
  newer than that account's last success. A legitimate user who mistypes a few
  times and then gets in is not locked out for the rest of the window.

Only HMAC-SHA256 digests are stored (``LOGIN_HASH_SALT`` is the deployment
salt); the plaintext address never reaches the table or a log line.

Knobs (all read at call time, invalid values fall back to the default):

* ``LOGIN_MAX_ATTEMPTS_PER_ACCOUNT`` — default 10 per window;
* ``LOGIN_MAX_ATTEMPTS_PER_IP`` — default 100 per window;
* ``LOGIN_ATTEMPT_WINDOW_SECONDS`` — default 900 (15 minutes);
* ``LOGIN_ATTEMPT_RETENTION_DAYS`` — default 7, then rows are pruned;
* ``LOGIN_TRUSTED_PROXY_IPS`` — comma-separated IPs/CIDRs whose
  ``X-Forwarded-For`` is believed (empty by default: the header is ignored);
* ``LOGIN_HASH_SALT`` — optional deployment salt for the stored digests.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Request
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.login_attempt import LoginAttempt

logger = logging.getLogger(__name__)

DEFAULT_MAX_PER_ACCOUNT = 10
DEFAULT_MAX_PER_IP = 100
DEFAULT_WINDOW_SECONDS = 900
DEFAULT_RETENTION_DAYS = 7

#: A deployment that sets neither LOGIN_HASH_SALT nor the JWT private key
#: still gets a secret salt, but only for this process. A random fallback is
#: strictly better than a source-code constant: a leaked login_attempts table
#: cannot be brute-forced with a value every reader of the repository knows.
#: Production deployments should set LOGIN_HASH_SALT (or the JWT key, which
#: is already required by docker-compose) so the digest survives a restart.
_EPHEMERAL_SALT = os.urandom(32)
_EPHEMERAL_SALT_WARNED = False

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class LoginThrottled(Exception):
    """The caller must wait before another attempt is considered."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"login throttled; retry after {self.retry_after}s")


# ---------------------------------------------------------------------------
# Configuration — read at call time, clamped, never a hard failure
# ---------------------------------------------------------------------------


def _int_env(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def max_attempts_per_account() -> int:
    return _int_env("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", DEFAULT_MAX_PER_ACCOUNT, 1, 1000)


def max_attempts_per_ip() -> int:
    return _int_env("LOGIN_MAX_ATTEMPTS_PER_IP", DEFAULT_MAX_PER_IP, 1, 10000)


def window_seconds() -> int:
    return _int_env("LOGIN_ATTEMPT_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS, 60, 86400)


def retention_days() -> int:
    return _int_env("LOGIN_ATTEMPT_RETENTION_DAYS", DEFAULT_RETENTION_DAYS, 1, 90)


def _hash_salt() -> bytes:
    """The deployment's HMAC key, never a publicly known constant.

    Precedence: explicit LOGIN_HASH_SALT, then the JWT private key (already a
    required deployment secret in the container stack), then a per-process
    random key. The last case trades cross-restart counter continuity for
    privacy; it warns once so an operator can fix the configuration.
    """
    configured = os.getenv("LOGIN_HASH_SALT", "").strip()
    if configured:
        return configured.encode("utf-8")
    jwt_private = os.getenv("JWT_PRIVATE_KEY", "").strip()
    if jwt_private:
        return hashlib.sha256(jwt_private.encode("utf-8")).digest()
    global _EPHEMERAL_SALT_WARNED
    if not _EPHEMERAL_SALT_WARNED:
        _EPHEMERAL_SALT_WARNED = True
        logger.warning(
            "LOGIN_HASH_SALT and JWT_PRIVATE_KEY are both unset; login "
            "throttle digests use a random per-process key (windows reset "
            "on restart). Set LOGIN_HASH_SALT in production."
        )
    return _EPHEMERAL_SALT


# ---------------------------------------------------------------------------
# Keys — the only forms ever stored
# ---------------------------------------------------------------------------


def normalize_email(email: str) -> str:
    """The account key: ``John@Example.com `` and ``john@example.com`` are one."""
    return (email or "").strip().lower()


def email_hash(email: str) -> str:
    """HMAC-SHA256 of the normalised address, hex. No plaintext is stored."""
    return hmac.new(
        _hash_salt(), f"email:{normalize_email(email)}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def ip_hash(bucket: Optional[str]) -> Optional[str]:
    """HMAC-SHA256 of the caller bucket; None when there is no address."""
    if not bucket:
        return None
    return hmac.new(
        _hash_salt(), f"ip:{bucket}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _parse_address(raw: str) -> Optional[IPAddress]:
    """Parse an address, tolerating ``1.2.3.4:port`` and ``[v6]:port``."""
    value = (raw or "").strip()
    if not value:
        return None
    if value.startswith("["):
        value = value[1:].split("]", 1)[0]
    elif value.count(":") == 1 and "." in value:
        value = value.rsplit(":", 1)[0]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _bucket(address: IPAddress) -> str:
    """IPv4 exact; IPv6 by /64, because one host usually owns a whole /64."""
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def _trusted_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("LOGIN_TRUSTED_PROXY_IPS", "")
    networks = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring an invalid LOGIN_TRUSTED_PROXY_IPS entry")
    return networks


def client_bucket(request: Request) -> Optional[str]:
    """The caller key, honouring X-Forwarded-For only from a trusted proxy.

    ``X-Forwarded-For`` is attacker-supplied until a proxy proves otherwise, so
    it is ignored unless the direct peer is in ``LOGIN_TRUSTED_PROXY_IPS``.
    The list is then walked from the right (the hop the nearest trusted proxy
    appended) and the first address that is not itself a trusted proxy wins.
    """
    client = getattr(request, "client", None)
    peer_raw = (getattr(client, "host", "") or "") if client else ""
    peer = _parse_address(peer_raw)
    trusted = _trusted_networks()
    if peer is not None and trusted and any(peer in net for net in trusted):
        forwarded = request.headers.get("x-forwarded-for", "")
        for part in reversed(
            [p.strip() for p in forwarded.split(",") if p.strip()]
        ):
            candidate = _parse_address(part)
            if candidate is None:
                continue
            if not any(candidate in net for net in trusted):
                return _bucket(candidate)
        return _bucket(peer)
    if peer is not None:
        return _bucket(peer)
    return peer_raw[:64] or None


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Window:
    count: int
    oldest: Optional[datetime]


def _retry_after(oldest: Optional[datetime], now: datetime, window: int) -> int:
    if oldest is None:
        return window
    if oldest.tzinfo is None:  # SQLite / a naive driver should not change the answer
        oldest = oldest.replace(tzinfo=timezone.utc)
    remaining = window - (now - oldest).total_seconds()
    return max(1, min(window, int(remaining) + 1))


async def _window(
    db: AsyncSession,
    email_hash_value: str,
    ip_hash_value: Optional[str],
    *,
    now: datetime,
    window: int,
) -> tuple[_Window, _Window]:
    """Count this account's attempts since its last success, and this caller's."""
    since = now - timedelta(seconds=window)

    last_success = (
        select(func.max(LoginAttempt.created_at))
        .where(
            LoginAttempt.email_hash == email_hash_value,
            LoginAttempt.succeeded.is_(True),
        )
        .scalar_subquery()
    )
    account_stmt = (
        select(func.count(), func.min(LoginAttempt.created_at))
        .select_from(LoginAttempt)
        .where(
            LoginAttempt.email_hash == email_hash_value,
            LoginAttempt.created_at > since,
            or_(last_success.is_(None), LoginAttempt.created_at > last_success),
        )
    )
    account_count, account_oldest = (await db.execute(account_stmt)).one()

    caller_count, caller_oldest = 0, None
    if ip_hash_value:
        caller_stmt = (
            select(func.count(), func.min(LoginAttempt.created_at))
            .select_from(LoginAttempt)
            .where(
                LoginAttempt.ip_hash == ip_hash_value,
                LoginAttempt.created_at > since,
            )
        )
        caller_count, caller_oldest = (await db.execute(caller_stmt)).one()

    return (
        _Window(int(account_count or 0), account_oldest),
        _Window(int(caller_count or 0), caller_oldest),
    )


async def _refusal(
    db: AsyncSession,
    email_hash_value: str,
    ip_hash_value: Optional[str],
    *,
    upcoming: int,
    now: Optional[datetime] = None,
) -> Optional[int]:
    """Seconds to wait before this attempt may proceed, or None.

    ``upcoming`` is 1 for the check made *before* the row exists (the caller is
    about to add one) and 0 for the check made *after* it was written and
    committed (the row is already in the count).
    """
    now = now or datetime.now(timezone.utc)
    window = window_seconds()
    account, caller = await _window(
        db, email_hash_value, ip_hash_value, now=now, window=window
    )

    waits: list[int] = []
    if account.count + upcoming > max_attempts_per_account():
        waits.append(_retry_after(account.oldest, now, window))
    if ip_hash_value and caller.count + upcoming > max_attempts_per_ip():
        waits.append(_retry_after(caller.oldest, now, window))
    return max(waits) if waits else None


# ---------------------------------------------------------------------------
# The operations the route calls
# ---------------------------------------------------------------------------


async def _record(
    db: AsyncSession,
    email_hash_value: str,
    ip_hash_value: Optional[str],
) -> LoginAttempt:
    """Write the attempt before the password is checked, pruning old rows."""
    attempt = LoginAttempt(
        email_hash=email_hash_value,
        ip_hash=ip_hash_value,
        succeeded=False,
    )
    db.add(attempt)
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days())
    await db.execute(delete(LoginAttempt).where(LoginAttempt.created_at < cutoff))
    await db.commit()
    return attempt


async def enforce(
    db: AsyncSession,
    *,
    email: str,
    ip: Optional[str],
) -> LoginAttempt:
    """Refuse, or record one attempt and return the row.

    Raises :class:`LoginThrottled` when the account or the caller is over its
    window. The row is committed before the second check so concurrent guesses
    see each other; when that check refuses, the row stays as a failed attempt.
    """
    email_hash_value = email_hash(email)
    ip_hash_value = ip_hash(ip)

    retry_after = await _refusal(
        db, email_hash_value, ip_hash_value, upcoming=1
    )
    if retry_after is not None:
        raise LoginThrottled(retry_after)

    attempt = await _record(db, email_hash_value, ip_hash_value)

    retry_after = await _refusal(db, email_hash_value, ip_hash_value, upcoming=0)
    if retry_after is not None:
        raise LoginThrottled(retry_after)
    return attempt


async def record_success(db: AsyncSession, attempt: LoginAttempt) -> None:
    """Mark the attempt as the success that resets its account's window.

    A failure here must not undo a login that already verified: the row stays
    a failure (the conservative direction) and the user still gets the token.
    """
    try:
        attempt.succeeded = True
        await db.commit()
    except Exception:  # noqa: BLE001 — the verified login is the answer
        logger.warning("Could not mark a successful login", exc_info=True)
