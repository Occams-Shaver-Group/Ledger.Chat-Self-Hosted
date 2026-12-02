"""Login throttling (T7): a password endpoint needs a ceiling.

WHY THIS EXISTS
---------------
`POST /auth/login` takes a password and had no limit of any kind.  Invite tokens
deliberately have none -- 256 bits of randomness makes guessing infeasible, and
a throttle there is only a denial-of-service lever.  A password is the opposite:
users choose them, they are reused across sites, and an attacker with a leaked
list can try millions.  The two endpoints need opposite answers, and T5b's
docstring already says which is which.

WHAT IS COUNTED, AND WHY BOTH KEYS
----------------------------------
Failures are counted against **two** keys, and an attempt is refused if either
is over the limit:

* ``pair`` -- (client, email).  Ten wrong guesses at one account from one place.
* ``ip``   -- (client) alone.  Credential stuffing: one password tried against
  many accounts.  A per-pair counter never sees that, because every pair is new.

A single key cannot do both jobs.  Keying only on the email lets an attacker lock
a victim out by failing against their address from anywhere; keying only on the
IP lets a botnet spread its attempts.  Both keys, both limits.

Only **failures** are recorded, and a success clears the ``pair`` key.  Counting
attempts rather than failures would throttle a busy-but-correct client.

BOUNDED, LIKE EVERY OTHER IN-PROCESS BUFFER
-------------------------------------------
The table is capped and evicted least-recently-used; each key keeps at most
``max_failures`` timestamps, pruned to the window.  An attacker who can choose
the key -- and here they can, by choosing an email -- must not be able to grow a
dict without limit.  This is the same lesson as the entity-scope evidence
bucket: an unbounded diagnostic is a future outage.

HONEST LIMITS
-------------
* **Per worker, not global.**  Four uvicorn workers give an attacker four times
  the attempts.  A shared counter needs Redis, which this deployment has but
  this slice does not depend on; the limit is a speed bump, and the number in
  ``Retry-After`` is honest about the single-worker case only.
* **In memory.**  A restart forgets every counter.  That is acceptable for a
  brake and unacceptable for a lockout, which is why this is not a lockout.
* **``X-Forwarded-For`` is not trusted by default.**  It is client-supplied, so
  honouring it would let an attacker rotate the key and bypass the limit.  It is
  read only when ``TRUST_PROXY_HEADERS=1`` says a proxy rewrites it -- the same
  decision T6b made about ``Host``.
* **Identity, not behaviour.**  A slow, distributed attack under both limits is
  not detected here.  That is a detection problem, not a counter.
"""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

#: Default failures allowed per key per window.  Generous on purpose: this must
#: not interfere with a person who has genuinely forgotten which password they
#: used, and 10 failures in 15 minutes is already far past "typo".
DEFAULT_MAX_FAILURES = 10
DEFAULT_WINDOW_SECONDS = 15 * 60

#: Default cap on tracked keys.  512 attackers' emails plus 512 client keys is
#: far more than a real deployment sees, and bounds memory to a few hundred KiB.
DEFAULT_MAX_KEYS = 4096

_ENABLED_ENV = "LOGIN_THROTTLE_ENABLED"
_MAX_FAILURES_ENV = "LOGIN_THROTTLE_MAX_FAILURES"
_WINDOW_ENV = "LOGIN_THROTTLE_WINDOW_SECONDS"
_TRUST_PROXY_ENV = "TRUST_PROXY_HEADERS"


def throttle_enabled() -> bool:
    """Return whether throttling is on.  ``0``/``false``/``no`` disable it."""
    value = (os.getenv(_ENABLED_ENV) or "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not an integer") from None
    if parsed <= 0:
        raise ValueError(f"{name} must be positive, got {parsed}")
    return parsed


def trust_proxy_headers() -> bool:
    value = (os.getenv(_TRUST_PROXY_ENV) or "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ThrottleDecision:
    """Whether an attempt may proceed, and how long to wait if not."""

    allowed: bool
    retry_after: int = 0
    detail: str = ""


class LoginThrottle:
    """A bounded, windowed failure counter over one or more keys."""

    def __init__(
        self,
        *,
        max_failures: int = DEFAULT_MAX_FAILURES,
        window_seconds: int = DEFAULT_WINDOW_SECONDS,
        max_keys: int = DEFAULT_MAX_KEYS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_failures = max_failures
        self._window = window_seconds
        self._max_keys = max_keys
        self._clock = clock or time.monotonic
        self._failures: OrderedDict[str, list[float]] = OrderedDict()

    # -- reading ---------------------------------------------------------

    def _recent(self, key: str) -> list[float]:
        """Return the failures for ``key`` inside the window, pruning as it goes."""
        stamps = self._failures.get(key)
        if not stamps:
            return []
        cutoff = self._clock() - self._window
        live = [stamp for stamp in stamps if stamp > cutoff]
        if live:
            self._failures[key] = live
        else:
            self._failures.pop(key, None)
        return live

    def check(self, keys: Sequence[str]) -> ThrottleDecision:
        """Return whether an attempt with these keys may proceed.

        Does not record anything: the caller decides, after the attempt, whether
        it was a failure.  A successful login must not count against its own
        limit.
        """
        if not throttle_enabled():
            return ThrottleDecision(allowed=True)

        now = self._clock()
        for key in keys:
            live = self._recent(key)
            if len(live) < self._max_failures:
                continue
            self._failures.move_to_end(key)
            # The oldest failure in the window is the one that has to expire
            # before this key is usable again.
            retry_after = max(1, round(live[0] + self._window - now))
            return ThrottleDecision(
                allowed=False,
                retry_after=retry_after,
                detail="Too many failed sign-in attempts. Try again later.",
            )
        return ThrottleDecision(allowed=True)

    # -- writing ---------------------------------------------------------

    def record_failure(self, keys: Sequence[str]) -> None:
        """Record one failed attempt against every key."""
        if not throttle_enabled():
            return
        now = self._clock()
        for key in keys:
            live = self._recent(key)
            live.append(now)
            # Keeping more than the limit is pointless: the key is refused from
            # the moment it reaches it.
            self._failures[key] = live[-self._max_failures :]
            self._failures.move_to_end(key)
        while len(self._failures) > self._max_keys:
            self._failures.popitem(last=False)

    def record_success(self, keys: Sequence[str]) -> None:
        """Clear the counters an ordinary successful sign-in should forgive.

        Only the ``pair`` key: a success proves that *this* client knows *this*
        password, which says nothing about the other accounts the same client
        may be trying, so the client-wide count stays.
        """
        if not throttle_enabled():
            return
        for key in keys:
            if key.startswith("pair:"):
                self._failures.pop(key, None)

    def reset(self) -> None:
        """Forget every counter.  Tests call this; operators restart instead."""
        self._failures.clear()

    def tracked_keys(self) -> int:
        """Return how many keys are held.  A test reads this."""
        return len(self._failures)


#: The process-wide limiter.  A module singleton so the route and the tests read
#: the same object; ``reset`` exists because it is process state.
login_throttle = LoginThrottle()


def client_address(headers: dict[str, str], client_host: str | None) -> str:
    """Return the client key for throttling.

    ``X-Forwarded-For`` is honoured **only** when ``TRUST_PROXY_HEADERS`` says a
    proxy rewrites it.  Trusting it unconditionally would let anyone rotate the
    key with a header and defeat the limit entirely.
    """
    if trust_proxy_headers():
        forwarded = (headers.get("x-forwarded-for") or "").strip()
        if forwarded:
            # The left-most entry is the original client as the proxy saw it.
            return forwarded.split(",")[0].strip() or "unknown"
    return client_host or "unknown"


def login_keys(*, address: str, email: str) -> tuple[str, str]:
    """Return the two keys a login attempt is counted against."""
    return (f"pair:{address}|{email.strip().lower()}", f"ip:{address}")


def login_throttle_from_env() -> LoginThrottle:
    """Build a limiter from the environment.  Used by tests and by operators."""
    return LoginThrottle(
        max_failures=_int_env(_MAX_FAILURES_ENV, DEFAULT_MAX_FAILURES),
        window_seconds=_int_env(_WINDOW_ENV, DEFAULT_WINDOW_SECONDS),
    )


def throttle_keys_for(request: Any, email: str) -> tuple[str, str]:
    """Convenience adapter for a Starlette request."""
    address = client_address(
        {key.lower(): value for key, value in request.headers.items()},
        request.client.host if request.client else None,
    )
    return login_keys(address=address, email=email)


__all__ = [
    "DEFAULT_MAX_FAILURES",
    "DEFAULT_MAX_KEYS",
    "DEFAULT_WINDOW_SECONDS",
    "LoginThrottle",
    "ThrottleDecision",
    "client_address",
    "login_keys",
    "login_throttle",
    "login_throttle_from_env",
    "throttle_enabled",
    "throttle_keys_for",
    "trust_proxy_headers",
]
