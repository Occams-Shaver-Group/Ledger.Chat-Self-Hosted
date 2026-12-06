"""``PERMISSION_MODE`` — one switch for the whole permission posture.

The deployment's routes and the tool executor read the same variable:

* ``enforce`` (default) — a denied caller is refused;
* ``log``               — the request is allowed and a would-be denial is
                          recorded for a test or an operator;
* ``off``               — the check is skipped.

Read at call time, never cached: a test or an operator can switch it in one
process. An unknown value raises ``ValueError`` naming it rather than silently
falling back to enforcing (or not).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal, cast

PermissionMode = Literal["off", "log", "enforce"]

VALID_PERMISSION_MODES: frozenset[str] = frozenset({"off", "log", "enforce"})
_DEFAULT_PERMISSION_MODE = "enforce"
_ENV_VAR = "PERMISSION_MODE"


def permission_mode() -> PermissionMode:
    """Return ``off`` / ``log`` / ``enforce`` from the environment, at call time."""
    value = os.environ.get(_ENV_VAR, _DEFAULT_PERMISSION_MODE)
    if value not in VALID_PERMISSION_MODES:
        raise ValueError(
            f"{_ENV_VAR}={value!r} is not a valid permission mode; "
            f"expected one of {sorted(VALID_PERMISSION_MODES)}"
        )
    return cast(PermissionMode, value)


@dataclass(frozen=True)
class WouldBeDenial:
    """One request ``log`` mode let through although the matrix would deny it."""

    module: str
    access: str
    role: str
    path: str


_WOULD_BE_DENIALS: list[WouldBeDenial] = []


def record_would_be_denial(
    *, module: str, access: str, role: str, path: str
) -> None:
    """Keep evidence of a denial ``log`` mode allowed through."""
    _WOULD_BE_DENIALS.append(
        WouldBeDenial(module=module, access=access, role=role, path=path)
    )


def would_be_denials() -> tuple[WouldBeDenial, ...]:
    """Return the denials recorded so far (copy, oldest first)."""
    return tuple(_WOULD_BE_DENIALS)


def clear_would_be_denials() -> None:
    """Forget every recorded would-be denial. Tests call this before asserting."""
    _WOULD_BE_DENIALS.clear()
