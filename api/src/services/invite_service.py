"""Invitation service (T5b) — mint, list, revoke and redeem one-use invites.

TOKEN RULES
-----------
The raw token is 32 bytes from :func:`secrets.token_urlsafe` (~256 bits of
entropy).  It is returned exactly once, by :func:`create_invite`, and is
**never** stored and **never** logged: this module imports no logger at all, so
there is no call site that could emit it.  At rest only ``sha256(raw).hexdigest()``
is kept, so a database dump — or a log that captures the row — yields no usable
invitation.

NO RATE LIMIT ON ACCEPT, DELIBERATELY
-------------------------------------
Guessing a 256-bit token is infeasible, so a throttle would buy nothing while
adding a denial-of-service lever an attacker could pull against a legitimate
invitee.  A password needs a rate limit because humans pick low-entropy values;
a random token does not.

SINGLE USE UNDER CONCURRENCY
----------------------------
:func:`accept_invite` claims the invite with a conditional ``UPDATE ... WHERE
accepted_at IS NULL AND revoked_at IS NULL`` and checks the affected row count
*before* creating the user.  Two concurrent accepts race on that UPDATE, exactly
one gets ``rowcount == 1``, and the loser is rejected — the database, not a
Python ``if``, decides the winner.

THE ACCEPT ERROR IS NOT AN ORACLE
---------------------------------
Unknown, malformed, expired, revoked and already-accepted tokens all raise the
same :class:`InviteRejectedError` with the same message and status.  The invite
for an address that has since gained an account is rejected the same way.

DISCLOSURE, STATED PLAINLY
--------------------------
``create_invite`` answers 409 when the address already has an active user, so a
caller *can* learn whether an address exists.  That is accepted: the endpoint is
admin-only, signup already reveals existence, and the escalation guard already
reveals the caller's own privilege level.  The 409 exists to prevent a duplicate
account, not to claim opacity.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.middleware.auth import ROLE_HIERARCHY
from src.models.invite import UserInvite
from src.models.user import VALID_ROLES, User
from src.services.auth_service import hash_password

#: Lifetime of an invite, in days.  Seven days is long enough to reach an
#: external accountant and short enough that a leaked link dies on its own.
INVITE_TTL_DAYS = int(os.getenv("INVITE_TTL_DAYS", "7"))

#: 32 bytes -> 43 URL-safe characters, ~256 bits of entropy.
TOKEN_BYTES = 32

# Role ordering has exactly one definition in this codebase: ``ROLE_HIERARCHY``
# in ``src.middleware.auth``, the same map ``has_permission`` uses for every
# module gate.  This module deliberately defines no rank of its own: a second
# map would let the invite guard and the permission gate disagree about who
# outranks whom the moment a role is added.

#: Roles that may invite at all.  The route's module gate (the ``admin`` row's
#: write level is ``admin``) refuses everyone below this before the service is
#: called; the check here is the belt to that braces.
INVITING_ROLES = frozenset({"owner", "admin"})


# ---------------------------------------------------------------------------
# Errors — the route maps these to HTTP status codes
# ---------------------------------------------------------------------------


class InviteError(Exception):
    """Base exception for invite service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class InvalidRoleError(InviteError):
    """The requested role is not one this system knows."""

    def __init__(self, role: str) -> None:
        super().__init__(f"Unknown role '{role}'", status_code=400)


class EscalationError(InviteError):
    """The inviter may not grant that role (T5b's escalation guard)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=403)


class EmailAlreadyRegisteredError(InviteError):
    """The address already belongs to an active user (see the module docstring)."""

    def __init__(self, email: str) -> None:
        super().__init__(f"Email '{email}' is already registered", status_code=409)


class InviteNotFoundError(InviteError):
    """No invite with that id."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Invite '{identifier}' not found", status_code=404)


class InviteAlreadyAcceptedError(InviteError):
    """An accepted invite cannot be revoked; it is the new account's provenance."""

    def __init__(self) -> None:
        super().__init__("Invite has already been accepted", status_code=409)


class InviteRejectedError(InviteError):
    """The one and only accept-time failure, whatever the reason.

    Every failure mode raises this, with this message and this status, so the
    endpoint cannot be used to tell "unknown" from "expired" from "revoked"
    from "already used".  Do not add a reason to the message.
    """

    MESSAGE = "This invitation is invalid or has expired"

    def __init__(self) -> None:
        super().__init__(self.MESSAGE, status_code=400)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def hash_invite_token(raw_token: str) -> str:
    """Return the sha256 hex digest that is stored for ``raw_token``."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _as_utc(value: datetime) -> datetime:
    """Normalise a DB datetime to UTC-aware.

    PostgreSQL returns aware datetimes for ``timestamptz``; SQLite (used by the
    tests) returns naive ones.  Comparing the two would raise ``TypeError``.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _escalation_message(inviter_role: str, role: str) -> str:
    return (
        f"An inviter with role '{inviter_role}' may not grant '{role}': "
        "an invite must grant a role strictly below the inviter's own"
    )


# ---------------------------------------------------------------------------
# InviteService
# ---------------------------------------------------------------------------


class InviteService:
    """Stateless async service for invitations."""

    @staticmethod
    def assert_may_invite(inviter: User) -> None:
        """Raise :class:`EscalationError` unless ``inviter`` is an admin or owner."""
        if inviter.role not in INVITING_ROLES:
            raise EscalationError(
                f"Role '{inviter.role}' may not create invitations; "
                "an owner or admin is required"
            )

    @staticmethod
    def assert_may_grant(inviter: User, role: str) -> None:
        """Apply T5b's escalation guard.

        The rule is one comparison: the granted role's rank must be *strictly*
        below the inviter's own, using the shared ``ROLE_HIERARCHY`` -- the
        same map the permission gate uses, so the two can never disagree.
        ``admin`` (3) therefore cannot grant ``admin`` or ``owner`` (4);
        ``owner`` (4) can grant ``admin`` but not ``owner``.  The strictness is
        the point — an admin minting a peer would let two admins mint each
        other, a loop a "not above me" check would not stop.
        """
        if role not in VALID_ROLES:
            raise InvalidRoleError(role)
        inviter_rank = ROLE_HIERARCHY[inviter.role]
        if ROLE_HIERARCHY[role] >= inviter_rank:
            raise EscalationError(_escalation_message(inviter.role, role))

    @staticmethod
    async def create_invite(
        db: AsyncSession,
        inviter: User,
        email: str,
        role: str,
        ttl_days: int = INVITE_TTL_DAYS,
    ) -> tuple[UserInvite, str]:
        """Create an invite and return ``(invite, raw_token)``.

        The raw token is in the return value and nowhere else: not in the row,
        not in a log line, not in an exception.

        Raises:
            EscalationError: inviter is not admin/owner, or may not grant ``role``.
            InvalidRoleError: ``role`` is not a known role.
            EmailAlreadyRegisteredError: an active user already has that address.
        """
        InviteService.assert_may_invite(inviter)
        InviteService.assert_may_grant(inviter, role)
        if ttl_days <= 0:
            raise ValueError("ttl_days must be positive")

        normalised_email = email.strip().lower()
        existing = await db.scalar(
            select(User.id).where(
                func.lower(User.email) == normalised_email,
                User.is_active.is_(True),
            )
        )
        if existing is not None:
            raise EmailAlreadyRegisteredError(normalised_email)

        raw_token = secrets.token_urlsafe(TOKEN_BYTES)
        now = datetime.now(timezone.utc)
        invite = UserInvite(
            email=normalised_email,
            role=role,
            token_sha256=hash_invite_token(raw_token),
            created_by=inviter.id,
            created_at=now,
            expires_at=now + timedelta(days=ttl_days),
        )
        db.add(invite)
        await db.commit()
        await db.refresh(invite)
        return invite, raw_token

    @staticmethod
    async def accept_invite(
        db: AsyncSession,
        raw_token: str,
        password: str,
        display_name: str,
    ) -> User:
        """Redeem ``raw_token`` and create the invited account.

        Raises:
            InviteRejectedError: for every failure — unknown/malformed token,
                expired, revoked, already accepted, or the address has since
                gained an account.  One message, one status, deliberately.
        """
        if not raw_token:
            raise InviteRejectedError()

        token_hash = hash_invite_token(raw_token)
        invite = await db.scalar(
            select(UserInvite).where(UserInvite.token_sha256 == token_hash)
        )
        if invite is None:
            raise InviteRejectedError()

        now = datetime.now(timezone.utc)
        if invite.accepted_at is not None or invite.revoked_at is not None:
            raise InviteRejectedError()
        if _as_utc(invite.expires_at) <= now:
            raise InviteRejectedError()

        # The address may have been registered between invite and accept; a
        # duplicate account is not a valid redemption and must not leak why.
        already_a_user = await db.scalar(
            select(User.id).where(func.lower(User.email) == invite.email)
        )
        if already_a_user is not None:
            raise InviteRejectedError()

        claimed_user_id = uuid.uuid4()
        # The claim: only a row still unaccepted and unrevoked can be taken.
        # Two concurrent accepts both issue this UPDATE; exactly one affects a
        # row, so exactly one proceeds to create the user.
        claim = await db.execute(
            update(UserInvite)
            .where(
                UserInvite.id == invite.id,
                UserInvite.accepted_at.is_(None),
                UserInvite.revoked_at.is_(None),
            )
            .values(accepted_at=now, accepted_user_id=claimed_user_id)
            .execution_options(synchronize_session=False)
        )
        if claim.rowcount != 1:
            await db.rollback()
            raise InviteRejectedError()

        user = User(
            id=claimed_user_id,
            email=invite.email,
            hashed_password=hash_password(password),
            display_name=display_name,
            role=invite.role,
            is_active=True,
        )
        db.add(user)
        try:
            await db.commit()
        except IntegrityError:
            # Lost a race with a concurrent registration of the same address.
            await db.rollback()
            raise InviteRejectedError() from None
        await db.refresh(user)
        # A session with expire_on_commit=False still holds the pre-claim row;
        # refresh so the caller sees accepted_at / accepted_user_id as stored.
        await db.refresh(invite)
        return user

    @staticmethod
    async def list_invites(db: AsyncSession) -> list[UserInvite]:
        """Return pending invites (not accepted, not revoked), newest first.

        The rows still carry ``token_sha256``; the route maps them through
        :class:`src.validators.invite.InviteResponse`, which has no token field,
        so neither the hash nor a raw token can reach the client.
        """
        result = await db.execute(
            select(UserInvite)
            .where(
                UserInvite.accepted_at.is_(None),
                UserInvite.revoked_at.is_(None),
            )
            .order_by(UserInvite.created_at.desc())
        )
        return list(result.scalars().all())

    @staticmethod
    async def revoke_invite(db: AsyncSession, invite_id: uuid.UUID) -> UserInvite:
        """Mark an invite revoked.  Idempotent for an already-revoked invite.

        Raises:
            InviteNotFoundError: no such invite.
            InviteAlreadyAcceptedError: the invite produced an account; revoking
                it would erase that account's provenance.
        """
        invite = await db.scalar(select(UserInvite).where(UserInvite.id == invite_id))
        if invite is None:
            raise InviteNotFoundError(str(invite_id))
        if invite.accepted_at is not None:
            raise InviteAlreadyAcceptedError()
        if invite.revoked_at is None:
            invite.revoked_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(invite)
        return invite


__all__ = [
    "INVITE_TTL_DAYS",
    "INVITING_ROLES",
    "TOKEN_BYTES",
    "EmailAlreadyRegisteredError",
    "EscalationError",
    "InvalidRoleError",
    "InviteAlreadyAcceptedError",
    "InviteError",
    "InviteNotFoundError",
    "InviteRejectedError",
    "InviteService",
    "hash_invite_token",
]
