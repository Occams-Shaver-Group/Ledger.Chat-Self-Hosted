"""Business logic for Entity CRUD — Contract F11."""

from __future__ import annotations

import logging
import os
import uuid
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.entity import Entity
from src.models.inventory import InventoryItem
from src.models.transaction import Transaction
from src.services.fiscal_year_service import FiscalYearError, FiscalYearService
from src.services.formance_client import formance_client
from src.services.jurisdiction_profiles import (
    profile_for,
    validate_currency,
    validate_framework,
    validate_legal_type,
)
from src.validators.entity import (
    EntityCreate,
    EntityUpdate,
    _fiscal_year_format,
    validate_ledger_name,
)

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


class EntityInUseError(EntityServiceError):
    """The entity has transactions, so it may not be deleted (issue #9).

    Deletion is the soft-delete flag, so there is no database FK to stop it.
    The guard is the contract the reporter asked for: an unused company can
    be removed, one with ANY transaction (draft or posted, Postgres or
    Formance) cannot.
    """

    def __init__(self, name: str) -> None:
        super().__init__(
            f"Entity '{name}' has transactions and cannot be deleted",
            status_code=409,
            error_type="entity_in_use",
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


class NoActiveEntityError(EntityServiceError):
    """Company rows exist but none is active — fail closed, never unscoped."""

    def __init__(self) -> None:
        super().__init__(
            "No active entity: activate or select an entity before reading "
            "or writing this resource",
            status_code=409,
            error_type="no_active_entity",
        )


class EntityService:
    """Stateless service for Entity CRUD."""

    @staticmethod
    async def _name_taken(
        db: AsyncSession,
        name: str,
        exclude_id: Optional[uuid.UUID] = None,
    ) -> bool:
        """True when an ACTIVE entity already uses this name.

        A soft-deleted company (issue #9) no longer holds its name: the user
        created it by mistake and must be able to create the corrected
        company under the same name. Migration 042 mirrors this rule in the
        database with a partial unique index over ``is_active``.
        """
        stmt = select(Entity).where(
            Entity.name == name,
            Entity.is_active.is_(True),
        )
        if exclude_id is not None:
            stmt = stmt.where(Entity.id != exclude_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none() is not None

    @staticmethod
    async def _ledger_holds_entries(ledger_name: str) -> bool:
        """True when Formance already holds transactions in this ledger.

        Kolega M31 — an explicit ``ledger_name`` can name a ledger this
        entity did not create: the legacy global one (``main``, refused by
        name), or a ledger left behind outside the ``entities`` table. The
        unique index only stops two entities in THIS database from sharing
        a name; it cannot see Formance. Posting into a ledger that already
        carries entries would merge two books, so an explicit name that
        demonstrably holds entries is refused.

        A ledger that does not exist (404) or is empty is safe: initial
        setup creates it for this entity. Formance being unreachable
        degrades to "not in use" — exactly like :meth:`entity_in_use` —
        because Postgres is authoritative and a company must be creatable
        before Formance starts. The probe only runs when the mirror itself
        is enabled (``FORNANCE_LEDGER_URL``); without it no entry is ever
        mirrored, so there is no ledger to collide with.
        """
        if not os.getenv("FORNANCE_LEDGER_URL"):
            return False
        try:
            result = await formance_client.list_transactions(
                ledger_name, page_size=1
            )
        except httpx.HTTPStatusError as exc:
            # 404: the ledger does not exist yet — initial setup creates it.
            if exc.response.status_code == 404:
                return False
            logger.warning(
                "Ledger check for '%s' returned HTTP %d; treating as unused "
                "(Postgres remains authoritative)",
                ledger_name,
                exc.response.status_code,
            )
            return False
        except Exception as exc:  # noqa: BLE001 — guard degrades, never blocks
            logger.warning(
                "Ledger check for '%s' failed (%s); treating as unused "
                "(Postgres remains authoritative)",
                ledger_name,
                exc,
            )
            return False
        return bool(result.get("data"))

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

        An explicit name is validated here as well as in the schema (Kolega
        M31): the column is spliced into Formance URL paths, so a value that
        skipped pydantic must not reach it. A name whose Formance ledger
        already holds entries belongs to another book and is refused too.
        """
        name = (data.name or "").strip()
        if not name:
            raise EntityServiceError("Entity name is required", status_code=400)

        if await EntityService._name_taken(db, name):
            raise DuplicateEntityNameError(name)

        explicit_ledger_name: Optional[str] = None
        if data.ledger_name:
            try:
                explicit_ledger_name = validate_ledger_name(data.ledger_name)
            except ValueError as exc:
                raise EntityServiceError(
                    str(exc),
                    status_code=422,
                    error_type="invalid_ledger_name",
                ) from exc
            if await EntityService._ledger_holds_entries(explicit_ledger_name):
                raise DuplicateLedgerNameError(explicit_ledger_name)

        max_attempts = 4  # initial + up to 3 retries
        entity: Entity | None = None
        for attempt in range(max_attempts):
            entity_id = uuid.uuid4()
            ledger_name = (
                explicit_ledger_name or f"entity-{entity_id.hex[:8]}"
            )
            entity = Entity(
                id=entity_id,
                name=name,
                legal_type=data.legal_type,
                framework=data.framework,
                fiscal_year_start=data.fiscal_year_start,
                accounting_reference_date=data.accounting_reference_date,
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
                # Issue #15 — the postal country the invoices print follows
                # the jurisdiction when the caller named none. The literal
                # that used to stand here ("United Kingdom") marked a US
                # company as British in the Company tab.
                country=data.country or profile_for(data.jurisdiction).name,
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
                if explicit_ledger_name or attempt == max_attempts - 1:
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
        """Partially update an entity. Raises EntityNotFoundError.

        A soft-deleted company (issue #9) is gone from the user's point of
        view and must not be editable — otherwise a direct PATCH could
        resurrect its name into the partial unique index.
        """
        entity = await EntityService.get_entity(db, entity_id)
        if entity is None or not entity.is_active:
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

        # Year-end close: once any close row exists, the fiscal year start is
        # immutable (changing it would reinterpret closed periods). The guard
        # only queries when the value actually changes.
        if (
            "fiscal_year_start" in update_data
            and update_data["fiscal_year_start"] != entity.fiscal_year_start
        ):
            try:
                await FiscalYearService.assert_fiscal_year_mutable(
                    db,
                    entity.id,
                    entity.fiscal_year_start,
                    update_data["fiscal_year_start"],
                )
            except FiscalYearError as exc:
                raise EntityServiceError(
                    exc.message,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                ) from exc

        # D8 caveat — setting the flag true is always allowed; clearing it is
        # allowed ONLY once the entity has at least one managed inventory item
        # (otherwise the P&L would silently lose its caveat with no engine
        # calculating COGS). Checked only on an actual true -> false change.
        if "inventory_unmanaged" in update_data:
            if update_data["inventory_unmanaged"] is None:
                # NOT NULL column: an explicit null leaves the stored flag alone.
                update_data.pop("inventory_unmanaged")
            else:
                new_unmanaged = bool(update_data["inventory_unmanaged"])
                if (
                    bool(getattr(entity, "inventory_unmanaged", False))
                    and not new_unmanaged
                ):
                    inventory = await db.execute(
                        select(InventoryItem.id)
                        .where(InventoryItem.entity_id == entity.id)
                        .limit(1)
                    )
                    if inventory.scalar_one_or_none() is None:
                        raise EntityServiceError(
                            "inventory_unmanaged can be cleared only when the entity "
                            "has managed inventory items",
                            status_code=422,
                            error_type="inventory_support_required",
                        )
                update_data["inventory_unmanaged"] = new_unmanaged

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

    @staticmethod
    async def entity_in_use(db: AsyncSession, entity: Entity) -> bool:
        """True when the company has ANY transaction (issue #9).

        Postgres is authoritative: every journal the app records is a
        ``transactions`` row stamped with the entity, drafts included. The
        Formance leg catches ledger postings the app has no row for; it is
        best-effort (a transport failure degrades to not-in-use) so the
        guard never blocks a delete merely because the ledger is
        unreachable, exactly like the account delete guard (Contract F39).
        """
        result = await db.execute(
            select(Transaction.id)
            .where(Transaction.entity_id == entity.id)
            .limit(1)
        )
        if result.scalar_one_or_none() is not None:
            return True

        try:
            formance = await formance_client.list_transactions(
                entity.ledger_name, page_size=1
            )
        except Exception as exc:  # noqa: BLE001 — guard degrades, never blocks
            logger.warning(
                "entity_in_use: Formance check for ledger '%s' failed (%s); "
                "treating as not in use (Postgres remains authoritative)",
                entity.ledger_name,
                exc,
            )
            return False
        return bool(formance.get("data"))

    @staticmethod
    async def delete_entity(
        db: AsyncSession,
        entity_id: uuid.UUID,
    ) -> Entity:
        """Delete an UNUSED company by clearing its soft-delete flag.

        Issue #9 — the user created a company by mistake and needs a way to
        remove it. Deletion is refused with :class:`EntityInUseError` (409)
        as soon as the company has any transaction; an already-deleted or
        unknown company is a 404. Nothing is erased: the row and its books
        remain for the audit trail, which is why the name is freed for
        reuse by the partial unique index (migration 042).
        """
        entity = await EntityService.get_entity(db, entity_id)
        if entity is None or not entity.is_active:
            raise EntityNotFoundError(entity_id)

        if await EntityService.entity_in_use(db, entity):
            raise EntityInUseError(entity.name)

        entity.is_active = False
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


async def resolve_required_entity_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID] = None,
) -> Optional[uuid.UUID]:
    """Resolve a scope for a resource route, failing closed.

    ``resolve_entity_scope`` deliberately returns None for a deployment with
    no company at all (legacy global book). It also returns None when every
    company row is inactive — but in that state a route must not fall through
    to an unscoped read/write that can reach an entity-owned row. Distinguish
    the two: any company row at all means the caller must activate/select one.
    """
    scope = await resolve_entity_scope(db, entity_id)
    if scope is not None:
        return scope
    try:
        existing = await db.execute(select(Entity.id).limit(1))
        row = existing.scalar_one_or_none()
    except Exception:  # noqa: BLE001 — same best-effort rule as the resolver
        return None
    if isinstance(row, (uuid.UUID, str)):
        raise NoActiveEntityError()
    return None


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
