"""Entity-scoped ``migration_mode`` switch (Contract F1).

``migration_mode`` is a cutover-only bypass: while it is true, posting
approval, counterparty and duplicate-document gates are skipped for that
entity's transactions. The switch is owned by this service — entity create
and update never accept it — and is cleared automatically when a Mode A
migration batch commits successfully.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from src.models.entity import Entity

logger = logging.getLogger(__name__)


class MigrationModeError(Exception):
    """A typed refusal from the migration-mode switch.

    Mirrors :class:`MigrationBatchError` / :class:`CMIFImportError` so the
    route's ``_http_error`` mapping serves all of them.
    """

    status_code: int = 404
    error_type: str = "entity_not_found"

    def __init__(
        self,
        error_type: str = "entity_not_found",
        message: Optional[str] = None,
        *,
        status_code: Optional[int] = None,
        details: Optional[dict] = None,
    ) -> None:
        self.error_type = error_type
        self.message = message or error_type
        self.details = details
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)


class MigrationModeService:
    """Stateless toggle for ``entities.migration_mode``."""

    @staticmethod
    async def _load_active_entity(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> Entity:
        entity = await db.get(Entity, entity_id)
        if entity is None or not getattr(entity, "is_active", False):
            raise MigrationModeError(
                "entity_not_found",
                f"entity {entity_id} does not exist or is not active",
                status_code=404,
            )
        return entity

    @staticmethod
    async def set_mode(
        db: AsyncSession,
        entity_id: uuid.UUID,
        enabled: bool,
        *,
        actor_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
    ) -> tuple[Entity, bool]:
        """Enable or disable ``migration_mode`` for one active entity.

        Idempotent: requesting the current state changes nothing and returns
        ``changed=False``. Otherwise the new value is committed and the
        entity refreshed; the change is logged with entity/actor/reason.
        """
        entity = await MigrationModeService._load_active_entity(db, entity_id)
        target = bool(enabled)
        current = bool(getattr(entity, "migration_mode", False))
        if current == target:
            return entity, False
        entity.migration_mode = target
        await db.commit()
        await db.refresh(entity)
        logger.info(
            "migration_mode set to %s for entity %s (actor=%s, reason=%s)",
            target,
            entity.id,
            actor_id,
            reason,
        )
        return entity, True

    @staticmethod
    async def get_mode(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> tuple[Entity, bool]:
        """Return an active entity and its current migration-mode flag."""
        entity = await MigrationModeService._load_active_entity(db, entity_id)
        return entity, bool(getattr(entity, "migration_mode", False))


__all__ = ["MigrationModeError", "MigrationModeService"]
