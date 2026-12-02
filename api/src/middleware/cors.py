"""CORS configuration (T7): `*` and credentials together is not "open".

WHAT WAS WRONG
--------------
The app shipped ``allow_origins=["*"]`` with ``allow_credentials=True``.  That
combination does not mean "public".  A browser refuses to send credentials to a
wildcard origin, so Starlette **echoes the caller's own Origin** instead and adds
``Access-Control-Allow-Credentials: true`` -- which is precisely the thing the
wildcard was supposed to prevent: *any* website may make a credentialed
cross-origin request and read the response.

The practical blast radius here is small because this API authenticates with a
bearer token in a header, not a cookie, so a browser has no ambient credential
to attach.  It is fixed anyway, for two reasons: the margin is a coincidence of
today's auth scheme rather than a decision, and the first time somebody adds a
session cookie the hole becomes live and silent.

THE RULE
--------
* ``CORS_ORIGINS`` unset -> ``["*"]`` with **``allow_credentials=False``**.  Open
  reads, no credentialed cross-origin.  This is what a self-hosted install with
  an unknown hostname gets, and it does not break anything that worked before.
* ``CORS_ORIGINS`` set to a comma-separated list -> exactly those origins, and
  credentials are allowed.  An explicit list is the only case where echoing the
  caller's origin is intended.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

CORS_ORIGINS_ENV = "CORS_ORIGINS"


@dataclass(frozen=True)
class CorsSettings:
    """What ``CORSMiddleware`` should be given, and why."""

    allow_origins: list[str]
    allow_credentials: bool

    @property
    def is_wildcard(self) -> bool:
        return self.allow_origins == ["*"]


def cors_settings(raw: str | None = None) -> CorsSettings:
    """Return the CORS settings implied by ``CORS_ORIGINS``.

    ``raw`` is accepted so a test can assert the parse without touching the
    environment, and so an operator can see the rule in one screen.
    """
    value = (os.getenv(CORS_ORIGINS_ENV) if raw is None else raw) or ""
    origins = [origin.strip() for origin in value.split(",") if origin.strip()]
    if not origins:
        # No configured origin: serve any origin for plain reads, and refuse to
        # let it carry credentials.  ``*`` + credentials is the bug, not ``*``.
        return CorsSettings(allow_origins=["*"], allow_credentials=False)
    return CorsSettings(allow_origins=origins, allow_credentials=True)


__all__ = ["CORS_ORIGINS_ENV", "CorsSettings", "cors_settings"]
