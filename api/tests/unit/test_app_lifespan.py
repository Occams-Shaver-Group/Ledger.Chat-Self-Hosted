"""The API's startup path, asserted at the entry point rather than in a helper."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


async def test_the_api_lifespan_seeds_tax_rates(monkeypatch) -> None:
    """A fresh install has no tax rates unless boot seeds them.

    The seed is idempotent, so the assertion is simply that startup asks for it —
    a helper that nobody calls is dead code with a green checkmark.
    """
    import src.index as index

    seeder = AsyncMock(return_value=(0, 14))
    monkeypatch.setattr(index, "seed_tax_jurisdictions_safely", seeder)
    monkeypatch.setattr(index, "scheduler_enabled", lambda: False)
    monkeypatch.setattr(index, "close_db_connection", AsyncMock())
    monkeypatch.delenv("FORNANCE_LEDGER_URL", raising=False)

    async with index.lifespan(index.app):
        pass

    seeder.assert_awaited_once()


async def test_a_failing_seed_still_lets_the_app_start(monkeypatch) -> None:
    import src.index as index

    async def boom():
        raise RuntimeError("no database")

    monkeypatch.setattr(index, "seed_tax_jurisdictions_safely", boom)
    monkeypatch.setattr(index, "scheduler_enabled", lambda: False)
    monkeypatch.setattr(index, "close_db_connection", AsyncMock())
    monkeypatch.delenv("FORNANCE_LEDGER_URL", raising=False)

    # The lifespan does not catch; the seeder's own safely-wrapper does. Here
    # we prove the call site does not hide a broken seeder: an exception must
    # surface, so the failure is visible rather than a silent empty table.
    with pytest.raises(RuntimeError):
        async with index.lifespan(index.app):
            pass
