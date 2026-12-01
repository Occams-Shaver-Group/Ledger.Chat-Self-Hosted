"""The starting tax jurisdictions a new installation is seeded with — F63.

These are **approximate blended defaults**, not tax advice. A US state row is
the state rate plus a typical local rate folded into one number, and its label
says "blended"; a real company's rate depends on the county and city it
actually sells from and to, and on registrations it may not hold. The point of
the table is that a company starts from something editable instead of from an
empty list, so every rate here can be replaced with the figure on the
company's own permit.

Rates are integer basis points (2000 = 20%, 825 = 8.25%). ``recoverable`` is
whether tax paid under the jurisdiction is normally reclaimable: VAT is,
US sales tax is not.

The F63-1 unique index is on ``(country, COALESCE(state,''),
COALESCE(locality,''), label)``, so the four UK labels are four rows at the
same country scope and all 17 seed rows can coexist.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tax import TaxJurisdiction


def _row(
    country: str,
    state: str | None,
    label: str,
    rate_bp: int,
    recoverable: bool,
    locality: str | None = None,
) -> dict:
    return {
        "country": country,
        "state": state,
        "locality": locality,
        "label": label,
        "rate_bp": rate_bp,
        "recoverable": recoverable,
    }


#: ``(country, state, locality)``-scoped rates; see the module docstring for
#: how approximate the blended US figures are.
SEED: tuple[dict, ...] = (
    # UK VAT — the four labels the existing engine already speaks.
    _row("GB", None, "20%", 2000, True),
    _row("GB", None, "5%", 500, True),
    _row("GB", None, "0%", 0, True),
    _row("GB", None, "exempt", 0, False),
    # US sales tax — state + local, blended into one approximate rate.
    _row("US", "OH", "Ohio (state + local, blended)", 725, False),
    _row("US", "CA", "California (state + local, blended)", 875, False),
    _row("US", "NY", "New York (state + local, blended)", 850, False),
    _row("US", "TX", "Texas (state + local, blended)", 825, False),
    _row("US", "FL", "Florida (state + local, blended)", 700, False),
    _row("US", "WA", "Washington (state + local, blended)", 890, False),
    # EU VAT — the label IS the rate, so the entity-scoped prompt and the
    # facts validator can offer these directly. Germany also carries its
    # reduced and zero rates; a German book must not be told only UK rates.
    _row("DE", None, "19%", 1900, True),
    _row("DE", None, "7%", 700, True),
    _row("DE", None, "0%", 0, True),
    _row("DE", None, "exempt", 0, False),
    _row("FR", None, "20%", 2000, True),
    _row("IE", None, "23%", 2300, True),
    _row("NL", None, "21%", 2100, True),
)


def _scope(
    country: str, state: str | None, locality: str | None, label: str
) -> tuple[str, str, str, str]:
    """The unique key, with "no state" and "no locality" as values.

    This is the same COALESCE rule as the ``ux_tax_jurisdictions_scope``
    index, which also includes ``label``: a country has several rates, and a
    new rate (Germany's 7%) must still be inserted when the country already
    has rows. Matching without the label silently skipped every added rate.
    """
    return country, state or "", locality or "", label


async def seed_tax_jurisdictions(db: AsyncSession) -> tuple[int, int]:
    """Insert any missing seed rows; return ``(inserted, already_present)``.

    Idempotent: matching is on ``(country, COALESCE(state,''),
    COALESCE(locality,''), label)``, so running it again inserts nothing and
    reports every row as already present. Existing rows are never updated — a
    company that edited its rate keeps its edit.
    """
    result = await db.execute(
        select(
            TaxJurisdiction.country,
            TaxJurisdiction.state,
            TaxJurisdiction.locality,
            TaxJurisdiction.label,
        )
    )
    existing = {
        _scope(country, state, locality, label)
        for country, state, locality, label in result.all()
    }

    inserted = 0
    for row in SEED:
        key = _scope(row["country"], row["state"], row["locality"], row["label"])
        if key in existing:
            continue
        db.add(TaxJurisdiction(**row))
        inserted += 1

    if inserted:
        await db.commit()
    return inserted, len(SEED) - inserted


async def seed_tax_jurisdictions_safely() -> tuple[int, int]:
    """Seed the default rates at boot; a failure must not stop the API.

    A fresh self-host install used to need a manual step that had no command:
    the rates come from a service, not a migration, and without them a US
    company starts with no rates to choose. Seeding is idempotent and never
    overwrites an edited row, so running it on every boot is safe.
    """
    import logging

    from src.config.database import get_session_factory

    log = logging.getLogger("uvicorn.error")
    try:
        async with get_session_factory()() as db:
            inserted, present = await seed_tax_jurisdictions(db)
    except Exception:  # noqa: BLE001 — the API must still start
        log.warning("Tax jurisdiction seed skipped", exc_info=True)
        return 0, 0
    if inserted:
        log.info("Seeded %s default tax jurisdiction rate(s)", inserted)
    return inserted, present
