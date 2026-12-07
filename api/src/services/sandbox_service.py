"""F1 — sandbox signed-link verification and redemption.

The marketing site mints a link whose **fragment** carries the visitor's
email, the signup id, an absolute expiry and an HMAC over the three. The
fragment never reaches a server or a referrer; chat-ui reads it in the
browser, POSTs it, and this module is the only place that decides whether
the link is real.

Two rules shape the code:

* The visitor's plaintext email never enters ``users``. The synthetic address
  is ``sandbox+<hash prefix>@sandbox.invalid``, derived from an HMAC of the
  lower-cased address keyed by a per-deployment secret (M7; a bare sha256 is
  enumerable from a leaked table). A repeat visitor with the same address maps
  to the same account; the pre-M7 sha256 form is dual-read so accounts created
  before the change are reused, and the redemption row keeps only
  ``email_hash``.
* A sandbox user is never an administrator. ``SANDBOX_USER_ROLE`` is clamped
  to the two operational roles, and an existing row whose role is anything
  else is not reused — a suffixed synthetic address gets the visitor in
  instead of promoting the row.

Everything here is either pure (verification, naming, hashing) or takes the
``AsyncSession`` explicitly. The route stays thin: parse, check the service
secret, call one function, translate one error.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.sandbox_redemption import SandboxRedemption
from src.models.user import User
from src.services import auth_service
from src.services.auth_service import hash_password

logger = logging.getLogger(__name__)

#: The HMAC message prefix; the website signs ``sandbox:<email>:<id>:<exp>``.
LINK_PREFIX = "sandbox"

#: Hex characters of the digest the website ships (``hexdigest()[:32]``).
TOKEN_LENGTH = 32

#: A link expires the instant ``exp`` passes; a minute of clock drift between
#: the marketing host and the sandbox VM must not refuse a fresh link.
CLOCK_SKEW_SECONDS = 60

#: A link that claims to be valid for more than a quarter is not a link the
#: website could have minted with the documented expiry policy.
MAX_FUTURE_SECONDS = 90 * 24 * 60 * 60

#: Reserved TLD (RFC 2606): the synthetic addresses can never be delivered.
SANDBOX_EMAIL_DOMAIN = "sandbox.invalid"

#: The only roles a visitor may hold. ``owner``/``admin``/``viewer`` are
#: refused: the first two can administer, the last cannot demo the product.
SANDBOX_ROLES = ("accountant", "bookkeeper")
DEFAULT_SANDBOX_ROLE = "accountant"

#: Attempts allowed per hashed client address per window, success or failure.
REDEEM_WINDOW_HOURS = 1
REDEEM_LIMIT_PER_WINDOW = 30

#: ``sandbox_redemptions.user_agent`` is VARCHAR(300).
USER_AGENT_MAX = 300

#: Uppercase bound of a PostgreSQL BIGINT, used to keep an absurd ``exp`` from
#: overflowing the attempt row a rejected link still writes.
_BIGINT_MAX = 2**63 - 1

#: How many suffixed synthetic addresses to try before giving up. One is the
#: normal case; the rest only matter if a hostile row already squats the name.
_MAX_SYNTHETIC_ADDRESSES = 10


# ---------------------------------------------------------------------------
# Errors — the route maps status_code straight onto the HTTP answer
# ---------------------------------------------------------------------------


class SandboxError(Exception):
    """Base error for the sandbox redeem path."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class SandboxLinkError(SandboxError):
    """The link is invalid or expired — deliberately without saying which."""

    def __init__(self) -> None:
        super().__init__("Invalid or expired sandbox link", status_code=401)


class SandboxForbiddenError(SandboxError):
    """The caller did not present the chat-ui service secret."""

    def __init__(self) -> None:
        super().__init__("Forbidden", status_code=403)


class SandboxRateLimitedError(SandboxError):
    """Too many redemption attempts from one address in the window."""

    def __init__(self) -> None:
        super().__init__("Too many redemption attempts", status_code=429)


class SandboxNotConfiguredError(SandboxError):
    """Sandbox mode is on but a required secret is missing."""

    def __init__(self, message: str = "Sandbox is not configured") -> None:
        super().__init__(message, status_code=503)


# ---------------------------------------------------------------------------
# Configuration — read at call time so a deployment (or a test) can set it
# ---------------------------------------------------------------------------


def sandbox_enabled() -> bool:
    """True only for the exact value ``SANDBOX_MODE=1``."""
    return os.getenv("SANDBOX_MODE", "0").strip() == "1"


def link_secret() -> str:
    """The HMAC key shared with the marketing site."""
    return os.getenv("SANDBOX_LINK_SECRET", "").strip()


def redeem_secret() -> str:
    """The header secret chat-ui presents to the API."""
    return os.getenv("SANDBOX_REDEEM_SECRET", "").strip()


def sandbox_role() -> str:
    """The role a visitor receives, clamped to :data:`SANDBOX_ROLES`.

    A misconfigured ``SANDBOX_USER_ROLE=admin`` must not become a privilege
    grant, so anything outside the two operational roles falls back to the
    default instead of raising (a demo that cannot boot is not safer, it is
    just broken).
    """
    requested = os.getenv("SANDBOX_USER_ROLE", "").strip().lower()
    if not requested:
        return DEFAULT_SANDBOX_ROLE
    if requested not in SANDBOX_ROLES:
        logger.warning(
            "SANDBOX_USER_ROLE=%r is not an allowed sandbox role (%s); "
            "using %r",
            requested,
            ", ".join(SANDBOX_ROLES),
            DEFAULT_SANDBOX_ROLE,
        )
        return DEFAULT_SANDBOX_ROLE
    return requested


# ---------------------------------------------------------------------------
# Naming — deterministic, and never the visitor's address
# ---------------------------------------------------------------------------

#: M7 — a plain sha256 of a lower-cased email is enumerable from a leaked
#: table.  The persisted identifier is therefore an HMAC keyed by a
#: per-deployment secret; the version prefix makes the old form recognisable
#: so existing sandbox accounts keep matching.
EMAIL_HASH_KEY_ENV = "SANDBOX_EMAIL_HASH_KEY"
EMAIL_HASH_VERSION_PREFIX = "v2:"
#: Up to 64 hex characters in the column; the prefix costs three of them.
_EMAIL_HASH_DIGEST_CHARS = 61


def _email_hash_key() -> str:
    """The per-deployment key.  Explicit override, else the redeem secret.

    ``SANDBOX_REDEEM_SECRET`` is already required for the sandbox to work at
    all, so a deployment cannot accidentally run the weak form by forgetting a
    new variable.  Tests that exercise the legacy form simply configure
    neither.
    """
    return (os.getenv(EMAIL_HASH_KEY_ENV) or "").strip() or redeem_secret()


def legacy_email_hash(email: str) -> str:
    """The pre-M7 digest.  Kept for DUAL-READ of accounts created before it."""
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def email_hash(email: str) -> str:
    """The persisted visitor identifier — salted, versioned, deterministic.

    With no key configured (a legacy/unit-test deployment) this returns the
    historical sha256 so existing callers and fixtures keep working; a real
    sandbox deployment always has :func:`redeem_secret`.
    """
    normalised = email.strip().lower()
    key = _email_hash_key()
    if not key:
        return legacy_email_hash(email)
    digest = hmac.new(
        key.encode("utf-8"), normalised.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{EMAIL_HASH_VERSION_PREFIX}{digest}"[:_EMAIL_HASH_DIGEST_CHARS]


def _digest_text(value: str) -> str:
    """The hex part of a persisted hash, version prefix removed."""
    if value.startswith(EMAIL_HASH_VERSION_PREFIX):
        return value[len(EMAIL_HASH_VERSION_PREFIX):]
    return value


def _synthetic_local_part(digest: str) -> str:
    return f"sandbox+{digest[:16]}"


def synthetic_local_part(email: str) -> str:
    """``sandbox+<first 16 hex of the address hash>``."""
    return _synthetic_local_part(_digest_text(email_hash(email)))


def _synthetic_email_for_digest(digest: str, attempt: int) -> str:
    local = _synthetic_local_part(digest)
    if attempt > 1:
        local = f"{local}-{attempt}"
    return f"{local}@{SANDBOX_EMAIL_DOMAIN}"


def synthetic_email(email: str, attempt: int = 1) -> str:
    """The synthetic address for a visitor.

    ``attempt > 1`` appends ``-2``, ``-3`` … — used only when the unsuffixed
    address already exists with a role a sandbox user must not hold.
    """
    return _synthetic_email_for_digest(_digest_text(email_hash(email)), attempt)


def synthetic_emails(email: str, attempt: int = 1) -> list[str]:
    """Current address first, then the legacy one when a key is configured.

    DUAL-READ: an account created before M7 lives at the sha256 address.  On
    the first redemption after the change both are tried, so the repeat
    visitor lands on the same account instead of silently getting a new one.
    """
    addresses = [synthetic_email(email, attempt)]
    if _email_hash_key():
        addresses.append(
            _synthetic_email_for_digest(legacy_email_hash(email), attempt)
        )
    unique: list[str] = []
    for address in addresses:
        if address not in unique:
            unique.append(address)
    return unique


def synthetic_display_name(email: str) -> str:
    """``Sandbox guest <first 4 hex of the address hash>``."""
    return f"Sandbox guest {_digest_text(email_hash(email))[:4]}"


# ---------------------------------------------------------------------------
# Link verification — pure, no I/O, no clock of its own unless asked
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedLink:
    """The parts of a link that survived verification."""

    email: str
    email_hash: str
    signup_id: Optional[uuid.UUID]
    exp: int


def link_token(email: str, signup_id: str, exp: int, secret: str) -> str:
    """The token the website must have shipped for this trio.

    ``t = HMAC-SHA256(secret, "sandbox:" + lower(email) + ":" + id + ":" + exp)``
    truncated to :data:`TOKEN_LENGTH` hex characters.
    """
    message = f"{LINK_PREFIX}:{email.strip().lower()}:{signup_id}:{int(exp)}"
    digest = hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    )
    return digest.hexdigest()[:TOKEN_LENGTH]


def _constant_time_equal(left: str, right: str) -> bool:
    """``hmac.compare_digest`` that answers False instead of raising.

    ``compare_digest`` refuses non-ASCII ``str`` operands; a header or a link
    parameter is attacker-controlled, so a Unicode token must read as *wrong*
    rather than crash the request.
    """
    try:
        return hmac.compare_digest(left, right)
    except TypeError:
        return False


def parse_signup_id(value: object) -> Optional[uuid.UUID]:
    """Parse the link's ``id`` as a UUID, or None when it is not one.

    The id is covered by the HMAC, so a non-UUID value can only come from the
    website itself; the column is nullable for exactly that case.
    """
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def verify_link(
    *,
    e: str,
    signup_id: str,
    exp: int,
    token: str,
    secret: str,
    now: Optional[float] = None,
) -> VerifiedLink:
    """Verify a link's signature and expiry; raise :class:`SandboxLinkError`.

    Every rejection after the secret check raises the same error with the same
    message: a caller must not learn whether the address, the id, the expiry
    or the signature was the part that failed.
    """
    if not secret:
        raise SandboxNotConfiguredError("Sandbox link secret is not set")

    moment = time.time() if now is None else float(now)

    try:
        exp_int = int(exp)
    except (TypeError, ValueError):
        raise SandboxLinkError() from None

    if exp_int < moment - CLOCK_SKEW_SECONDS:
        raise SandboxLinkError()
    if exp_int > moment + MAX_FUTURE_SECONDS:
        raise SandboxLinkError()

    email = (e or "").strip()
    if not email or "@" not in email:
        raise SandboxLinkError()

    expected = link_token(email, signup_id, exp_int, secret)
    if not _constant_time_equal(expected, (token or "").strip().lower()):
        raise SandboxLinkError()

    return VerifiedLink(
        email=email.lower(),
        email_hash=email_hash(email),
        signup_id=parse_signup_id(signup_id),
        exp=exp_int,
    )


def check_service_secret(provided: Optional[str]) -> None:
    """Require the ``X-Sandbox-Secret`` header chat-ui holds.

    Unset configuration is a 503 (the deployment is incomplete, not the
    caller wrong); a wrong or missing header is a 403.
    """
    expected = redeem_secret()
    if not expected:
        raise SandboxNotConfiguredError("Sandbox redeem secret is not set")
    if not provided or not _constant_time_equal(expected, provided.strip()):
        raise SandboxForbiddenError()


# ---------------------------------------------------------------------------
# Request metadata — hashed before it is ever stored
# ---------------------------------------------------------------------------


def _parse_ip(value: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Parse an address, tolerating a port and IPv4-mapped IPv6."""
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.startswith("["):
        raw = raw[1:].split("]", 1)[0]
    elif raw.count(":") == 1 and "." in raw:  # 127.0.0.1:5432
        raw = raw.rsplit(":", 1)[0]
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """The proxies whose ``X-Forwarded-For`` can be believed.

    Reuses the login throttle's deployment convention rather than inventing a
    second list (M16).
    """
    raw = os.getenv("LOGIN_TRUSTED_PROXY_IPS", "")
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("Ignoring an invalid LOGIN_TRUSTED_PROXY_IPS entry")
    return networks


def _ip_bucket(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """IPv4 exact; IPv6 by /64, because one host usually owns a whole /64."""
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def client_ip(request: object) -> str:
    """The client's address, honouring XFF only from a trusted direct peer.

    ``X-Forwarded-For`` is attacker-supplied until a proxy proves otherwise
    (M16).  When the socket peer is a configured trusted proxy, the header is
    walked from the right and the first non-proxy hop wins — the hop the
    nearest proxy saw.  When the peer is NOT trusted, the header is ignored
    and the peer itself is used.  With no peer at all (a unit-test request
    object), the historical first-hop behaviour is kept.
    """
    headers = getattr(request, "headers", {}) or {}
    forwarded = (
        headers.get("x-forwarded-for", "") if hasattr(headers, "get") else ""
    )
    client = getattr(request, "client", None)
    peer_raw = (getattr(client, "host", "") or "") if client else ""
    peer = _parse_ip(peer_raw)
    trusted = _trusted_proxy_networks()

    if peer is not None:
        if forwarded and trusted and any(peer in net for net in trusted):
            for part in reversed(
                [p.strip() for p in forwarded.split(",") if p.strip()]
            ):
                candidate = _parse_ip(part)
                if candidate is None:
                    continue
                if not any(candidate in net for net in trusted):
                    return _ip_bucket(candidate)
        return _ip_bucket(peer)
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return peer_raw[:64]


def hash_ip(ip: str, secret: str) -> Optional[str]:
    """``sha256(SANDBOX_REDEEM_SECRET + ip)`` — a per-deployment salt.

    Returns None when there is no address to hash, so the column stays NULL
    instead of holding a hash of the empty string that would collide across
    every caller.
    """
    if not ip:
        return None
    return hashlib.sha256(f"{secret}{ip}".encode("utf-8")).hexdigest()


def clip_user_agent(user_agent: Optional[str]) -> Optional[str]:
    """Keep a user agent inside ``VARCHAR(300)``; never reject for length."""
    if not user_agent:
        return None
    return user_agent.strip()[:USER_AGENT_MAX] or None


def _clamp_token_exp(exp: object) -> int:
    """Fit a supplied expiry into a BIGINT so a rejected link can be logged."""
    try:
        value = int(exp)
    except (TypeError, ValueError):
        return 0
    return max(0, min(value, _BIGINT_MAX))


# ---------------------------------------------------------------------------
# Rate limit — counted from the attempt rows themselves
# ---------------------------------------------------------------------------


async def count_recent_attempts(
    db: AsyncSession, ip_hash: Optional[str]
) -> int:
    """Attempts from this hashed address inside the window."""
    if not ip_hash:
        return 0
    since = datetime.now(timezone.utc) - timedelta(hours=REDEEM_WINDOW_HOURS)
    stmt = (
        select(func.count())
        .select_from(SandboxRedemption)
        .where(
            SandboxRedemption.ip_hash == ip_hash,
            SandboxRedemption.redeemed_at >= since,
        )
    )
    total = await db.scalar(stmt)
    return int(total or 0)


async def check_rate_limit(
    db: AsyncSession, ip_hash: Optional[str]
) -> None:
    """Raise :class:`SandboxRateLimitedError` beyond the window's budget."""
    if await count_recent_attempts(db, ip_hash) >= REDEEM_LIMIT_PER_WINDOW:
        raise SandboxRateLimitedError()


async def record_attempt(
    db: AsyncSession,
    *,
    email_hash: str,
    signup_id: Optional[uuid.UUID],
    token_exp: object,
    ip_hash: Optional[str],
    user_agent: Optional[str],
    user_id: Optional[uuid.UUID] = None,
) -> SandboxRedemption:
    """Write one attempt row. Failures pass ``user_id=None``.

    The row is written for **every** well-formed attempt, because the rate
    limit counts from this table: a failed guess has to cost the same as a
    successful one.
    """
    row = SandboxRedemption(
        signup_id=signup_id,
        email_hash=email_hash,
        user_id=user_id,
        token_exp=_clamp_token_exp(token_exp),
        ip_hash=ip_hash,
        user_agent=user_agent,
    )
    db.add(row)
    await db.commit()
    return row


async def record_failure(db: AsyncSession, **kwargs: object) -> None:
    """Record a failed attempt, never letting the audit row break the answer.

    The caller is about to return 401; a database hiccup here must not turn
    that into a 500 that tells an attacker their request reached a different
    branch than the one their previous guess did.
    """
    try:
        await record_attempt(db, **kwargs)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 — the 401 is the answer, not the row
        logger.warning("Could not record a failed sandbox redemption", exc_info=True)


# ---------------------------------------------------------------------------
# Redemption
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Redemption:
    """What a successful exchange hands back to the route."""

    user: User
    access_token: str
    expires_in: int


async def _user_for(db: AsyncSession, link: VerifiedLink) -> User:
    """Reuse the visitor's sandbox account, or create it.

    The unsuffixed address is the normal case. It is only reused while it is
    active and holds an allowed sandbox role; anything else (an owner row
    squatting the name, a deactivated account) moves to the next suffixed
    address. Nothing is ever promoted.
    """
    role = sandbox_role()
    for attempt in range(1, _MAX_SYNTHETIC_ADDRESSES + 1):
        addresses = synthetic_emails(link.email, attempt)
        user = None
        for address in addresses:
            result = await db.execute(select(User).where(User.email == address))
            user = result.scalar_one_or_none()
            if user is not None:
                break
        if user is None:
            # Create at the CURRENT address, never the legacy one.
            address = addresses[0]
            user = User(
                email=address,
                # A real random password, hashed, never returned and never
                # asked for: the account is entered through a link only.
                hashed_password=hash_password(secrets.token_urlsafe(32)),
                display_name=synthetic_display_name(link.email),
                role=role,
                is_active=True,
            )
            try:
                # A savepoint keeps the race narrow without poisoning the
                # session: two first-time clicks for the same address can
                # both pass the SELECT, and the loser must re-read the winner
                # rather than 500.
                async with db.begin_nested():
                    db.add(user)
                    await db.flush()
                return user
            except IntegrityError:
                result = await db.execute(
                    select(User).where(User.email == address)
                )
                user = result.scalar_one_or_none()
                if (
                    user is not None
                    and user.is_active
                    and user.role in SANDBOX_ROLES
                ):
                    return user
                continue
        if user.is_active and user.role in SANDBOX_ROLES:
            return user
        logger.info(
            "Sandbox address %s holds role %r / active=%s; trying the next "
            "suffix instead of elevating it",
            user.email,
            user.role,
            user.is_active,
        )
    raise SandboxNotConfiguredError(
        "No usable synthetic sandbox address is available"
    )


async def redeem(
    db: AsyncSession,
    link: VerifiedLink,
    *,
    ip_hash: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> Redemption:
    """Exchange a verified link for a session and record the attempt."""
    user = await _user_for(db, link)
    # The TTL is read at call time: a sandbox deployment sets 28800, and the
    # token and the reported ``expires_in`` must agree.
    expires_in = int(auth_service.ACCESS_TOKEN_TTL)
    access_token = auth_service.create_access_token(user.id, user.role)
    await record_attempt(
        db,
        email_hash=link.email_hash,
        signup_id=link.signup_id,
        token_exp=link.exp,
        ip_hash=ip_hash,
        user_agent=user_agent,
        user_id=user.id,
    )
    await db.refresh(user)
    return Redemption(user=user, access_token=access_token, expires_in=expires_in)
