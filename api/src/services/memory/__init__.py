"""Memory backend selection.

`MEMORY_BACKEND` picks one implementation for the whole process:

    postgres   the application database (default — no extra service)
    katra      the Katra MCP client (existing deployments)
    none       no durable memory; Redis session only

The choice is cached per name so a `ChatService` instance, a background task
and a test all see the same client.
"""

from __future__ import annotations

import os
from typing import Optional

from src.services.memory.base import MemoryBackend, NullMemory
from src.services.memory.katra import KatraMemory
from src.services.memory.postgres import PostgresMemory

DEFAULT_BACKEND = "postgres"

_IMPLEMENTATIONS = {
    "postgres": PostgresMemory,
    "katra": KatraMemory,
    "none": NullMemory,
}

_cache: dict[str, MemoryBackend] = {}


class UnknownMemoryBackend(ValueError):
    """`MEMORY_BACKEND` names something this build does not provide."""


def get_memory_backend(name: Optional[str] = None) -> MemoryBackend:
    """Return the configured backend (cached per name)."""
    requested = (name or os.getenv("MEMORY_BACKEND", DEFAULT_BACKEND)).strip().lower()
    key = requested or DEFAULT_BACKEND

    if key == "agmt":
        raise UnknownMemoryBackend(
            "MEMORY_BACKEND=agmt is not implemented in this build: the "
            "per-account AGMT store work is a separate tranche. Use "
            "'postgres' (free-tier default), 'katra', or 'none'."
        )
    if key not in _IMPLEMENTATIONS:
        raise UnknownMemoryBackend(
            f"Unknown MEMORY_BACKEND {requested!r}; choose from "
            f"{sorted(_IMPLEMENTATIONS)}"
        )
    if key not in _cache:
        _cache[key] = _IMPLEMENTATIONS[key]()
    return _cache[key]


def reset_memory_backends() -> None:
    """Drop cached instances (tests, or after changing the environment)."""
    _cache.clear()


__all__ = [
    "DEFAULT_BACKEND",
    "MemoryBackend",
    "NullMemory",
    "UnknownMemoryBackend",
    "get_memory_backend",
    "reset_memory_backends",
]
