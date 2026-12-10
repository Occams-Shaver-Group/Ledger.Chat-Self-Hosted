"""Business logic for Chart of Accounts — CoaService."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account, CATEGORY_CODE_RANGES
from src.services.entity_service import get_ledger_for_entity
from src.services.formance_client import formance_client
from src.validators.account import AccountCreate, AccountResponse, AccountUpdate

logger = logging.getLogger(__name__)

COA_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "coa_templates"

#: A template name is a filename stem, never a path (Kolega M6).  The value
#: reaches this service from the chat tool and from the entity setup body, so
#: it is attacker-controlled; anything outside this alphabet — dots, slashes,
#: NULs — is refused before a path is built, not merely contained after.
_TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9_]+$")


class CoaServiceError(Exception):
    """Base exception for COA service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class DuplicateCodeError(CoaServiceError):
    """Account code already exists."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Account code '{code}' already exists", status_code=409)


class AccountNotFoundError(CoaServiceError):
    """Account not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Account '{identifier}' not found", status_code=404)


class TemplateNotFoundError(CoaServiceError):
    """COA template not found."""

    def __init__(self, template_name: str) -> None:
        super().__init__(f"COA template '{template_name}' not found", status_code=404)


class InvalidTemplateNameError(CoaServiceError):
    """A template name that is not a plain filename stem (Kolega M6)."""

    def __init__(self, template_name: str) -> None:
        super().__init__(
            f"COA template name '{template_name}' is invalid",
            status_code=422,
        )


class InvalidCodeRangeError(CoaServiceError):
    """Account code not in valid range for its category."""

    def __init__(self, code: str, category: str) -> None:
        min_val, max_val = CATEGORY_CODE_RANGES.get(category, (0, 0))
        super().__init__(
            f"Code '{code}' is not in valid range {min_val}-{max_val} for category '{category}'",
            status_code=422,
        )


class ClearingAccountLockedError(CoaServiceError):
    """A posted migration batch owns this clearing account.

    Commit sets the account inactive; a generic COA edit must not reactivate
    it while the batch is posted. Rollback reactivates it.
    """

    def __init__(self, code: str) -> None:
        super().__init__(
            f"Account '{code}' is the locked clearing account of a posted "
            "migration batch; roll the batch back before reactivating it",
            status_code=409,
        )


class AccountInUseError(CoaServiceError):
    """Account has transactions and cannot be deleted (Contract F39)."""

    def __init__(self, code: str) -> None:
        super().__init__(
            f"Account '{code}' has transactions and cannot be deleted",
            status_code=409,
        )


async def _require_entity(
    db: AsyncSession, entity_id: Optional[uuid.UUID]
) -> None:
    """Refuse a COA scope that names no company (Kolega H9, 404).

    ``create_account`` and ``load_template`` used to stamp whatever UUID the
    query carried.  An unknown id must be a refusal, not an FK error or an
    invisible COA.
    """
    if entity_id is None:
        return

    from src.models.entity import Entity

    entity = await db.get(Entity, entity_id)
    if entity is None:
        raise CoaServiceError(
            f"entity '{entity_id}' not found", status_code=404
        )


def _template_path(template_name: str) -> Path:
    """Resolve a template stem inside :data:`COA_TEMPLATES_DIR` (Kolega M6).

    Two gates: the name must be a bare ``[a-z0-9_]`` stem, and the RESOLVED
    path must still sit under the templates directory (a symlink inside the
    directory could otherwise point outside it).  Both raise
    :class:`InvalidTemplateNameError`; nothing is opened first.
    """
    if not _TEMPLATE_NAME_RE.fullmatch(template_name):
        raise InvalidTemplateNameError(template_name)

    root = COA_TEMPLATES_DIR.resolve()
    path = (root / f"{template_name}.json").resolve()
    if not path.is_relative_to(root):
        raise InvalidTemplateNameError(template_name)
    return path


async def _load_scoped_account(
    db: AsyncSession,
    account_id: uuid.UUID,
    entity_id: Optional[uuid.UUID],
) -> Account:
    """Load an account that must belong EXACTLY to the given book (Kolega H9).

    ``entity_id=None`` means the legacy/global book, so an entity-owned
    account is just as out of reach as another company's.  The equality is
    re-checked in Python as well as in SQL: a session double that ignores
    the predicate must not turn the guard into a no-op.
    """
    stmt = select(Account).where(Account.id == account_id)
    if entity_id is not None:
        stmt = stmt.where(Account.entity_id == entity_id)
    result = await db.execute(stmt)
    account = result.scalar_one_or_none()
    if account is None or account.entity_id != entity_id:
        raise AccountNotFoundError(str(account_id))
    return account


class CoaService:
    """Stateless service for Chart of Accounts CRUD operations."""

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _account_to_response(account: Account) -> AccountResponse:
        """Map an ORM Account instance to an AccountResponse Pydantic model."""
        return AccountResponse.model_validate(account)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    async def list_accounts(
        db: AsyncSession,
        *,
        include_inactive: bool = False,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[AccountResponse]:
        """Return all active (or all) accounts ordered by code.

        ``entity_id`` scopes the listing to one entity's COA; ``None`` (the
        default) keeps the legacy global listing (NO filter) so every
        existing caller behaves exactly as before (Contract F18).
        """
        stmt = select(Account)
        if entity_id is not None:
            stmt = stmt.where(Account.entity_id == entity_id)
        if not include_inactive:
            stmt = stmt.where(Account.is_active.is_(True))
        stmt = stmt.order_by(Account.code)
        result = await db.execute(stmt)
        accounts = result.scalars().all()
        return [CoaService._account_to_response(a) for a in accounts]

    @staticmethod
    async def get_account(
        db: AsyncSession,
        account_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AccountResponse | None:
        """Return a single account by ID, or None if not found.

        With ``entity_id`` the lookup is scoped to that company's COA, so
        another company's account answers exactly like a missing one.
        """
        stmt = select(Account).where(Account.id == account_id)
        if entity_id is not None:
            stmt = stmt.where(Account.entity_id == entity_id)
        result = await db.execute(stmt)
        account = result.scalar_one_or_none()
        return CoaService._account_to_response(account) if account else None

    @staticmethod
    async def get_account_by_code(
        db: AsyncSession,
        code: str,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AccountResponse | None:
        """Return a single account by code, or None if not found.

        With ``entity_id`` the lookup is scoped to that entity's COA (so
        duplicate codes across entities resolve to the right account);
        ``None`` keeps the legacy global lookup.
        """
        stmt = select(Account).where(Account.code == code)
        if entity_id is not None:
            stmt = stmt.where(Account.entity_id == entity_id)
        result = await db.execute(stmt)
        account = result.scalar_one_or_none()
        return CoaService._account_to_response(account) if account else None

    @staticmethod
    async def create_account(
        db: AsyncSession,
        data: AccountCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AccountResponse:
        """Create a new account after validating uniqueness and code range.

        With ``entity_id`` the account is stamped with it and the code
        uniqueness check is scoped to that entity (allowing the same code
        in different entities); ``None`` keeps the legacy global stamp
        (NULL) and global uniqueness check.  A named company must exist —
        an unknown id is a 404, not an invisible account (Kolega H9).
        """
        await _require_entity(db, entity_id)

        # Validate code uniqueness (scoped to the entity when one is given)
        existing = await CoaService.get_account_by_code(
            db, data.code, entity_id=entity_id
        )
        if existing:
            raise DuplicateCodeError(data.code)

        # Validate code range for category
        if not Account.validate_code_for_category(data.code, data.category):
            raise InvalidCodeRangeError(data.code, data.category)

        account = Account(
            entity_id=entity_id,
            code=data.code,
            name=data.name,
            category=data.category,
            type=data.type,
            vat_rate=data.vat_rate,
            parent_id=data.parent_id,
        )
        db.add(account)
        await db.commit()
        await db.refresh(account)
        return CoaService._account_to_response(account)

    @staticmethod
    async def update_account(
        db: AsyncSession,
        account_id: uuid.UUID,
        data: AccountUpdate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AccountResponse:
        """Partially update an account. Returns updated account.

        The account must belong exactly to ``entity_id``'s book (Kolega H9):
        an id copied from another company's COA is a 404, never an edit.
        """
        account = await _load_scoped_account(db, account_id, entity_id)

        update_data = data.model_dump(exclude_unset=True)

        if update_data.get("is_active") is True:
            from src.models.migration import MigrationBatch

            locked = await db.execute(
                select(MigrationBatch.id).where(
                    MigrationBatch.clearing_account_id == account.id,
                    MigrationBatch.status == "posted",
                )
            )
            if locked.scalars().first() is not None:
                raise ClearingAccountLockedError(account.code)

        # If category changes, validate code range
        if "category" in update_data:
            new_category = update_data["category"]
            if not Account.validate_code_for_category(account.code, new_category):
                raise InvalidCodeRangeError(account.code, new_category)

        for field, value in update_data.items():
            setattr(account, field, value)

        await db.commit()
        await db.refresh(account)
        return CoaService._account_to_response(account)

    @staticmethod
    async def account_in_use(
        db: AsyncSession,
        code: str,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> bool:
        """True when the account has ANY transactions (Postgres or Formance).

        Contract F39 — the delete guard behind ``soft_delete_account``.
        Postgres is checked via ``TransactionService.list_for_account``
        (posted + reversed scope, limit 1 = existence).  The Formance leg
        catches ledger postings the app has no Postgres row for; it needs
        the account's entity ledger, so legacy (NULL-scope) accounts check
        Postgres only.  A Formance transport failure degrades to
        not-in-use (Postgres remains authoritative) — the guard never
        blocks a delete because the ledger is unreachable.
        """
        from src.services.transaction_service import TransactionService

        postgres = await TransactionService.list_for_account(
            db, code, entity_id=entity_id, limit=1
        )
        if postgres is not None and postgres.get("items"):
            return True

        if entity_id is None:
            return False

        try:
            ledger = await get_ledger_for_entity(db, entity_id)
            formance = await formance_client.list_account_transactions(
                ledger, code, page_size=1
            )
        except Exception as exc:  # noqa: BLE001 — guard degrades, never blocks
            logger.warning(
                "account_in_use: Formance check for code '%s' failed (%s); "
                "treating as not in use (Postgres remains authoritative)",
                code,
                exc,
            )
            return False
        return bool(formance.get("data"))

    @staticmethod
    async def soft_delete_account(
        db: AsyncSession,
        account_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AccountResponse:
        """Soft-delete an account by setting is_active=False.

        Contract F39 — refuses with :class:`AccountInUseError` (409) when
        the account has ANY transactions (Postgres or Formance).  The
        account must belong exactly to ``entity_id``'s book (Kolega H9).
        """
        account = await _load_scoped_account(db, account_id, entity_id)

        if await CoaService.account_in_use(
            db, account.code, entity_id=account.entity_id
        ):
            raise AccountInUseError(account.code)

        account.is_active = False
        await db.commit()
        await db.refresh(account)
        return CoaService._account_to_response(account)

    @staticmethod
    async def set_vat_rate(
        db: AsyncSession,
        account_id: uuid.UUID,
        vat_rate: str,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AccountResponse:
        """Set or update the VAT rate on an account.

        The account must belong exactly to ``entity_id``'s book (Kolega H9).
        """
        account = await _load_scoped_account(db, account_id, entity_id)

        account.vat_rate = vat_rate
        await db.commit()
        await db.refresh(account)
        return CoaService._account_to_response(account)

    @staticmethod
    async def load_template(
        db: AsyncSession,
        template_name: str,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[AccountResponse]:
        """Load a COA template from JSON and bulk insert accounts.

        The template file is expected at:
            api/src/coa_templates/{template_name}.json

        Does fuzzy matching: 'uk_sole_trader' matches
        'uk_sole_trader_vat.json' or 'uk_sole_trader_no_vat.json'.

        With ``entity_id`` every created account is stamped with it and the
        duplicate-skip check is scoped to that entity (so two entities can
        both load the same template); ``None`` keeps the legacy global
        stamp (NULL) and global dedup.  An unknown company is a 404.

        The template name is untrusted input (the chat ``coa.load_template``
        tool and ``POST /entities/{id}/setup`` both carry it), so it is
        whitelisted and contained inside :data:`COA_TEMPLATES_DIR` before
        any file is opened (Kolega M6).
        """
        await _require_entity(db, entity_id)

        # Direct match first
        template_path = _template_path(template_name)
        if not template_path.exists():
            # Fuzzy match: look for files starting with template_name.
            # The stem is already whitelisted, so glob cannot escape; the
            # containment check is repeated on every candidate anyway —
            # a symlink inside the directory must not become an open().
            root = COA_TEMPLATES_DIR.resolve()
            candidates = sorted(
                path
                for path in COA_TEMPLATES_DIR.glob(f"{template_name}*.json")
                if path.resolve().is_relative_to(root)
            )
            if not candidates:
                # Try without VAT/no-VAT suffix
                for suffix in ("_vat", "_no_vat"):
                    alt = _template_path(f"{template_name}{suffix}")
                    if alt.exists():
                        candidates = [alt]
                        break
            if not candidates:
                raise TemplateNotFoundError(template_name)
            template_path = candidates[0]

        with open(template_path, encoding="utf-8") as fh:
            accounts_data = json.load(fh)

        created: list[Account] = []
        for item in accounts_data:
            # Check for an existing account by code to avoid duplicates
            # (scoped to the entity when one is given).
            dedup_stmt = select(Account).where(Account.code == item["code"])
            if entity_id is not None:
                dedup_stmt = dedup_stmt.where(Account.entity_id == entity_id)
            existing = await db.execute(dedup_stmt)
            if existing.scalar_one_or_none():
                # Skip if account already exists (idempotent template load)
                continue

            account = Account(
                entity_id=entity_id,
                code=item["code"],
                name=item["name"],
                category=item["category"],
                type=item["type"],
                vat_rate=item.get("vat_rate"),
            )
            db.add(account)
            created.append(account)

        if created:
            await db.commit()
            for acct in created:
                await db.refresh(acct)

        return [CoaService._account_to_response(a) for a in created]

    @staticmethod
    def validate_account_code(code: str, category: str) -> bool:
        """Validate that an account code is in the correct range for its category.

        Returns True if valid, False otherwise.
        """
        return Account.validate_code_for_category(code, category)

    @staticmethod
    def list_available_templates() -> list[str]:
        """Return the names of available COA template files."""
        if not COA_TEMPLATES_DIR.exists():
            return []
        return sorted(
            path.stem
            for path in COA_TEMPLATES_DIR.glob("*.json")
        )
