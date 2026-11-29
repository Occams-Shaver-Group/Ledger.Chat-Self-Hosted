"""Business logic for Entity CRUD — Contract F11."""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.entity import Entity
from src.services.jurisdiction_profiles import (
    profile_for,
    validate_currency,
    validate_framework,
    validate_legal_type,
)
from src.validators.entity import EntityCreate, EntityUpdate, _fiscal_year_format

logger = logging.getLogger(__name__)


class EntityServiceError(Exception):
    """Base exception for entity service errors."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: Optional[str] = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


class EntityNotFoundError(EntityServiceError):
    """Entity not found."""

    def __init__(self, entity_id: uuid.UUID) -> None:
        super().__init__(
            f"Entity '{entity_id}' not found",
            status_code=404,
            error_type="entity_not_found",
        )


class DuplicateEntityNameError(EntityServiceError):
    """An entity with this name already exists."""

    def __init__(self, name: str) -> None:
        super().__init__(f"An entity named '{name}' already exists", status_code=409)


class DuplicateLedgerNameError(EntityServiceError):
    """An entity with this ledger_name already exists."""

    def __init__(self, ledger_name: str) -> None:
        super().__init__(
            f"A ledger named '{ledger_name}' already exists",
            status_code=409,
            error_type="duplicate_ledger_name",
        )


class AmbiguousEntityError(EntityServiceError):
    """More than one active entity — an explicit entity_id is required."""

    def __init__(self, active_ids: Optional[list[uuid.UUID]] = None) -> None:
        super().__init__(
            "Multiple active entities found — an explicit entity_id is required",
            status_code=409,
            error_type="ambiguous_entity",
        )
        self.active_ids = active_ids or []


class EntityService:
    """Stateless service for Entity CRUD."""

    @staticmethod
    async def _name_taken(
        db: AsyncSession,
        name: str,
        exclude_id: Optional[uuid.UUID] = None,
    ) -> bool:
        stmt = select(Entity).where(Entity.name == name)
        if exclude_id is not None:
            stmt = stmt.where(Entity.id != exclude_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def create_entity(
        db: AsyncSession,
        data: EntityCreate,
        *,
        created_by: uuid.UUID,
    ) -> Entity:
        """Create a new entity with the given user as admin owner.

        Derives ``ledger_name`` as ``entity-<uuid4hex[:8]>`` from the
        entity's own id unless an explicit ledger name is supplied.

        A colliding AUTO-DERIVED ledger name triggers a regenerate-and-retry
        (up to 3 retries); an explicit ledger name that collides raises
        :class:`DuplicateLedgerNameError` (409) immediately.
        """
        name = (data.name or "").strip()
        if not name:
            raise EntityServiceError("Entity name is required", status_code=400)

        if await EntityService._name_taken(db, name):
            raise DuplicateEntityNameError(name)

        explicit_ledger = bool(data.ledger_name)
        max_attempts = 4  # initial + up to 3 retries
        entity: Entity | None = None
        for attempt in range(max_attempts):
            entity_id = uuid.uuid4()
            ledger_name = data.ledger_name or f"entity-{entity_id.hex[:8]}"
            entity = Entity(
                id=entity_id,
                name=name,
                legal_type=data.legal_type,
                framework=data.framework,
                fiscal_year_start=data.fiscal_year_start,
                vat_registered=data.vat_registered,
                vat_number=data.vat_number,
                vat_scheme=data.vat_scheme,
                # F63 — where and how the entity is taxed. The validator
                # defaults these, so an old client still gets GB/vat/accrual.
                jurisdiction=data.jurisdiction,
                tax_system=data.tax_system,
                accounting_basis=data.accounting_basis,
                # F52 — the seller identity printed on invoices. A field on
                # the validator that is never assigned here is dropped
                # silently (pydantic v2 ignores unknown kwargs too).
                address_line1=data.address_line1,
                address_line2=data.address_line2,
                city=data.city,
                postcode=data.postcode,
                country=data.country or "United Kingdom",
                company_number=data.company_number,
                email=data.email,
                phone=data.phone,
                currency=data.currency,
                ledger_name=ledger_name,
                created_by=created_by,
            )
            db.add(entity)
            try:
                await db.commit()
                break
            except IntegrityError:
                await db.rollback()
                if explicit_ledger or attempt == max_attempts - 1:
                    raise DuplicateLedgerNameError(ledger_name) from None
                logger.warning(
                    "Auto-derived ledger name '%s' collided — regenerating (attempt %d)",
                    ledger_name,
                    attempt + 1,
                )

        await db.refresh(entity)
        return entity

    @staticmethod
    async def get_entity(
        db: AsyncSession,
        entity_id: uuid.UUID,
    ) -> Optional[Entity]:
        """Return a single entity by ID, or None if not found."""
        result = await db.execute(select(Entity).where(Entity.id == entity_id))
        return result.scalar_one_or_none()

    @staticmethod
    async def list_entities(
        db: AsyncSession, include_inactive: bool = False
    ) -> list[Entity]:
        """List entities, newest first. Active-only by default."""
        stmt = select(Entity).order_by(Entity.created_at.desc())
        if not include_inactive:
            stmt = stmt.where(Entity.is_active == True)  # noqa: E712
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def update_entity(
        db: AsyncSession,
        entity_id: uuid.UUID,
        data: EntityUpdate,
    ) -> Entity:
        """Partially update an entity. Raises EntityNotFoundError."""
        entity = await EntityService.get_entity(db, entity_id)
        if entity is None:
            raise EntityNotFoundError(entity_id)

        update_data = data.model_dump(exclude_unset=True)

        # PATCH is partial, so validating only the sent fields would let
        # ``{"jurisdiction": "US"}`` leave a GB legal type, framework and
        # currency behind — and migration 037 dropped the database CHECK, so
        # nothing else refuses the combination. Validate the values the row
        # will actually hold after the update.
        try:
            profile = profile_for(update_data.get("jurisdiction", entity.jurisdiction))
            validate_legal_type(
                profile.code, update_data.get("legal_type", entity.legal_type)
            )
            validate_framework(
                profile.code, update_data.get("framework", entity.framework)
            )
            validate_currency(
                profile.code, update_data.get("currency", entity.currency)
            )
            tax_system = update_data.get("tax_system", entity.tax_system) or ""
            if tax_system.strip().lower() != profile.tax_system:
                raise ValueError(
                    f"tax_system must be '{profile.tax_system}' for "
                    f"jurisdiction {profile.code}; got '{tax_system}'"
                )
            fiscal_year_start = update_data.get(
                "fiscal_year_start", entity.fiscal_year_start
            )
            if fiscal_year_start is not None:
                _fiscal_year_format(fiscal_year_start)
        except ValueError as exc:
            # ValueError covers JurisdictionProfileError and the fiscal-year
            # format rule; the route maps EntityServiceError to its status.
            raise EntityServiceError(
                str(exc),
                status_code=422,
                error_type="entity_validation_error",
            ) from exc

        if "name" in update_data:
            new_name = (update_data["name"] or "").strip()
            if not new_name:
                raise EntityServiceError("Entity name is required", status_code=400)
            if await EntityService._name_taken(db, new_name, exclude_id=entity_id):
                raise DuplicateEntityNameError(new_name)
            update_data["name"] = new_name

        # ``country`` is free text (the printed postal country) and is NOT
        # NULL. F63: a caller that sets it is obeyed — it is no longer forced
        # back to "United Kingdom". An explicit null leaves the stored value
        # alone instead of writing a null into a NOT NULL column.
        if "country" in update_data and not update_data["country"]:
            update_data.pop("country")

        for field, value in update_data.items():
            setattr(entity, field, value)

        await db.commit()
        await db.refresh(entity)
        return entity


async def get_active_entity(db: AsyncSession) -> Optional[Entity]:
    """Return the single active entity, None when there is none, or raise.

    Exactly one active entity (``is_active=True``) → it; zero → ``None``
    (legacy global mode); MORE than one → :class:`AmbiguousEntityError`
    (409) — an explicit ``entity_id`` is then required (Contract F18).
    """
    result = await db.execute(
        select(Entity).where(Entity.is_active.is_(True))
    )
    entities = list(result.scalars().all())
    if len(entities) > 1:
        raise AmbiguousEntityError([e.id for e in entities])
    return entities[0] if entities else None


async def get_ledger_for_entity(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> str:
    """Return the entity's ledger_name, or ``"main"`` for a NULL scope.

    A NULL entity_id is the legacy global ledger and returns ``"main"``
    without a query. An UNKNOWN or unreadable entity raises instead of
    falling back: silently posting one company's entry into ``main`` is a
    data-integrity fault (review finding 27).
    """
    if entity_id is None:
        return "main"
    try:
        result = await db.execute(select(Entity).where(Entity.id == entity_id))
        entity = result.scalar_one_or_none()
    except Exception as exc:  # noqa: BLE001 — surface, never fail open
        raise EntityServiceError(
            f"ledger resolution failed for entity {entity_id}: {exc}"
        ) from exc
    if entity is None:
        raise EntityNotFoundError(entity_id)
    return entity.ledger_name


async def get_active_ledger(db: AsyncSession) -> str:
    """Return the single active entity's ledger name, else ``"main"``.

    Deterministic resolution used for posting, parity and reports:
    exactly one active entity (``is_active=True``) → its ``ledger_name``;
    zero → ``"main"`` (legacy global mode); MORE than one →
    :class:`AmbiguousEntityError` (409) — an explicit ``entity_id`` is then
    required (Contract F19: fail-loud, never a silent ``"main"``).  Any
    lookup failure (e.g. a pre-F11 schema without the ``entities`` table)
    degrades to ``"main"`` so the no-entity system keeps behaving exactly
    as before.

    Delegates to :func:`get_active_entity`; the multi-active case is
    DELIBERATELY no longer swallowed here.
    """
    try:
        entity = await get_active_entity(db)
    except AmbiguousEntityError:
        raise
    except Exception as exc:  # noqa: BLE001 — resolution is best-effort
        logger.warning(
            "get_active_ledger: active-entity lookup failed (%s); "
            "falling back to 'main'",
            exc,
        )
        return "main"
    if entity is None:
        return "main"
    return entity.ledger_name


async def resolve_entity_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID] = None,
) -> Optional[uuid.UUID]:
    """Resolve the entity scope for a request (Contract F19).

    Explicit ``entity_id`` wins without a query; otherwise the single
    active entity (``get_active_entity``); none → ``None`` (legacy global
    scope).  MORE than one active entity raises
    :class:`AmbiguousEntityError` (fail-loud, never silent).  Non-ambiguous
    lookup failures (e.g. a pre-F11 schema without the ``entities`` table)
    degrade to ``None`` so the no-entity system keeps behaving exactly as
    before.

    NOTE (Contract F20): this pure resolver does NOT validate an explicit
    id — callers that must refuse unknown/inactive explicit ids (the
    orchestrator + report routes) run :func:`require_active_entity` first.
    """
    if entity_id is not None:
        return entity_id
    try:
        active = await get_active_entity(db)
    except AmbiguousEntityError:
        raise
    except Exception as exc:  # noqa: BLE001 — resolution is best-effort
        logger.warning(
            "resolve_entity_scope: active-entity lookup failed (%s); "
            "falling back to legacy scope",
            exc,
        )
        return None
    return active.id if active is not None else None


async def require_active_entity(
    db: AsyncSession,
    entity_id: uuid.UUID,
) -> Entity:
    """Validate an explicit ``entity_id`` (Contract F20): must exist AND be
    active, else :class:`EntityNotFoundError` (404, ``entity_not_found``).

    Used by the orchestrator + report routes' ``_resolve_scope`` so an
    unknown explicit id is refused loudly instead of silently degrading to
    the legacy ``"main"`` scope.
    """
    entity = await EntityService.get_entity(db, entity_id)
    if entity is None or not entity.is_active:
        raise EntityNotFoundError(entity_id)
    return entity
