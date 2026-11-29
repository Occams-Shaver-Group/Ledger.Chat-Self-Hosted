"""Writing an entity's tax registrations — F63-3.

A registration is the entity's own fact: "this company collects VAT in GB" or
"this company is registered for sales tax in Ohio". It is written AFTER a
successful ledger setup, never before, so a company that failed to get books
does not also claim a registration.

Two shapes, because the tax systems differ:

* ``states`` (US) — one row per chosen state. The permit number would be a
  state sales-tax permit, not the entity's VAT number, so it is left empty.
* ``vat_number`` / ``vat_id`` (GB/EU) — one country-level row when the
  company is VAT registered AND has a VAT number. The number is stored as the
  registration number in every country-level row.

The table's UNIQUE ``(entity_id, tax_jurisdiction_id)`` is the idempotency
key: re-running a create/resume adds nothing.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.entity import Entity
from src.models.tax import EntityTaxRegistration, TaxJurisdiction


class TaxRegistrationError(Exception):
    """A requested state does not resolve to a seeded tax jurisdiction."""

    def __init__(self, message: str, missing: list[str] | None = None) -> None:
        self.message = message
        self.missing = missing or []
        super().__init__(message)


def _normalize_codes(state_codes: list[str] | None) -> list[str]:
    """Upper-case, strip and de-duplicate state codes, preserving order."""
    seen: list[str] = []
    for code in state_codes or []:
        normalized = (code or "").strip().upper()
        if normalized and normalized not in seen:
            seen.append(normalized)
    return seen


async def resolve_state_jurisdictions(
    db: AsyncSession,
    country: str,
    state_codes: list[str],
) -> list[TaxJurisdiction]:
    """Resolve every requested state code; any unknown code refuses the batch.

    All-or-nothing on purpose: a create that registered Ohio but silently
    dropped a typo'd "OOH" would look successful and be wrong. The create
    route calls this BEFORE the entity row is written, which is the F63-3
    ordering fix.
    """
    codes = _normalize_codes(state_codes)
    if not codes:
        return []
    result = await db.execute(
        select(TaxJurisdiction)
        .where(
            TaxJurisdiction.country == country,
            TaxJurisdiction.state.in_(codes),
        )
        .order_by(TaxJurisdiction.state)
    )
    rows = list(result.scalars().all())
    found = {row.state for row in rows}
    missing = [code for code in codes if code not in found]
    if missing:
        raise TaxRegistrationError(
            "No tax jurisdiction for "
            + ", ".join(f"{country}-{code}" for code in missing),
            missing=missing,
        )
    return rows


async def _country_level_jurisdiction(
    db: AsyncSession, country: str
) -> TaxJurisdiction | None:
    """The country-level rate row for a VAT jurisdiction.

    A real database currently holds exactly one country-level row per country;
    ordering by rate descending picks the standard rate deterministically if a
    later migration ever lets the four UK labels coexist.
    """
    result = await db.execute(
        select(TaxJurisdiction)
        .where(
            TaxJurisdiction.country == country,
            TaxJurisdiction.state.is_(None),
        )
        .order_by(TaxJurisdiction.rate_bp.desc())
        .limit(1)
    )
    return result.scalars().first()


async def register(
    db: AsyncSession,
    entity: Entity,
    country: str,
    state_codes: list[str] | None = None,
) -> list[EntityTaxRegistration]:
    """Insert the entity's registrations; returns only the newly created rows.

    ``state_codes`` is the US path. Without them this is the VAT path, which
    registers the country level only when the entity has both the flag and a
    number — there is nothing to register a company *under* otherwise.
    """
    if state_codes:
        jurisdictions = await resolve_state_jurisdictions(db, country, state_codes)
        registration_number = None
    else:
        if not (entity.vat_registered and entity.vat_number):
            return []
        jurisdiction = await _country_level_jurisdiction(db, country)
        jurisdictions = [jurisdiction] if jurisdiction is not None else []
        registration_number = entity.vat_number
    if not jurisdictions:
        return []

    result = await db.execute(
        select(EntityTaxRegistration.tax_jurisdiction_id).where(
            EntityTaxRegistration.entity_id == entity.id
        )
    )
    already = set(result.scalars().all())

    created: list[EntityTaxRegistration] = []
    for jurisdiction in jurisdictions:
        if jurisdiction.id in already:
            continue
        registration = EntityTaxRegistration(
            entity_id=entity.id,
            tax_jurisdiction_id=jurisdiction.id,
            registration_number=registration_number,
        )
        db.add(registration)
        created.append(registration)
    if created:
        await db.commit()
    return created
