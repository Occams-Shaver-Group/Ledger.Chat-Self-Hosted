"""Authentication & Authorization service — password hashing, JWT, user CRUD."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from jwt import InvalidTokenError
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.user import User
from src.validators.auth import SignupCreate, UserCreate, UserResponse, UserUpdate

# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    """Return a bcrypt hash of the given plain-text password."""
    return _pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain-text password against its bcrypt hash."""
    return _pwd_context.verify(plain_password, hashed_password)


# ---------------------------------------------------------------------------
# JWT helpers
# ---------------------------------------------------------------------------

# RSA key pair from environment (generated once, shared across instances)
JWT_PRIVATE_KEY = os.getenv("JWT_PRIVATE_KEY", "").replace("\\n", "\n")
JWT_PUBLIC_KEY = os.getenv("JWT_PUBLIC_KEY", "").replace("\\n", "\n")
ACCESS_TOKEN_TTL = int(os.getenv("ACCESS_TOKEN_TTL", "900"))
ALGORITHM = "RS256"


def create_access_token(user_id: uuid.UUID, role: str) -> str:
    """Create a signed JWT access token for the given user.

    The token includes sub (user_id as string) and role claims.
    Expiration is controlled by the ACCESS_TOKEN_TTL environment variable
    (default 900 seconds = 15 minutes).
    """
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + timedelta(seconds=ACCESS_TOKEN_TTL),
    }
    return jwt.encode(payload, JWT_PRIVATE_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict | None:
    """Decode and validate a JWT access token.

    Returns the payload dict on success, or None if the token is
    expired, malformed, or has an invalid signature.
    """
    try:
        return jwt.decode(token, JWT_PUBLIC_KEY, algorithms=[ALGORITHM])
    except InvalidTokenError:
        return None


# ---------------------------------------------------------------------------
# AuthService — stateless async service
# ---------------------------------------------------------------------------

class AuthServiceError(Exception):
    """Base exception for auth service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class InvalidCredentialsError(AuthServiceError):
    """Wrong email or password."""

    def __init__(self) -> None:
        super().__init__("Invalid email or password", status_code=401)


class DuplicateEmailError(AuthServiceError):
    """Email already registered."""

    def __init__(self, email: str) -> None:
        super().__init__(f"Email '{email}' is already registered", status_code=409)


class UserNotFoundError(AuthServiceError):
    """User not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"User '{identifier}' not found", status_code=404)


class InsufficientPermissionsError(AuthServiceError):
    """Caller lacks required role."""

    def __init__(self, required: str, actual: str) -> None:
        super().__init__(
            f"Insufficient permissions: {required} required, {actual} granted",
            status_code=403,
        )


class RoleEscalationError(AuthServiceError):
    """The caller may not grant, or act on, a role of this rank.

    Distinct from ``InsufficientPermissionsError``: the caller's role is
    sufficient to reach the operation (``admin`` passes ``require_role``), but
    not sufficient for *this* role — the subject's or the one being granted.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=403)


class BootstrapClosedError(AuthServiceError):
    """First-user bootstrap attempted on a deployment that already has users."""

    def __init__(self) -> None:
        super().__init__(
            "Registration is closed: this deployment already has a user",
            status_code=409,
        )


#: The one key every bootstrap takes before counting users. A transaction-scoped
#: advisory lock (released by COMMIT/ROLLBACK, never leaked by a crashed
#: request) serialises the count-then-insert: two first registrations cannot
#: both see an empty table. The value is arbitrary but must never change, or
#: two deployments' bootstraps would stop excluding each other.
BOOTSTRAP_LOCK_KEY = 7_431_000_001


class AuthService:
    """Stateless service for user authentication and management."""

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _user_to_response(user: User) -> UserResponse:
        """Map an ORM User instance to a UserResponse Pydantic model."""
        return UserResponse.model_validate(user)

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    @staticmethod
    async def authenticate(
        db: AsyncSession,
        email: str,
        password: str,
    ) -> User:
        """Validate credentials and return the User on success.

        Raises:
            InvalidCredentialsError: if email not found or password wrong.
        """
        stmt = select(User).where(User.email == email)
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()

        if user is None:
            raise InvalidCredentialsError()

        if not verify_password(password, user.hashed_password):
            raise InvalidCredentialsError()

        if not user.is_active:
            raise InvalidCredentialsError()

        return user

    # ------------------------------------------------------------------
    # Role guards — the rule lives here so every door reaches it
    # ------------------------------------------------------------------

    @staticmethod
    def assert_may_grant(actor: User, role: str) -> None:
        """Refuse unless ``actor`` may grant ``role``.

        The granted role must be *strictly* below the actor's own. An
        ``admin`` may grant ``bookkeeper`` or ``accountant`` but not ``admin``
        (two admins minting each other) and not ``owner``; an ``owner`` may
        grant ``admin`` but not a second ``owner``.

        ``actor`` is required at every call site — register and PATCH both
        pass the authenticated user — because a check the caller can omit by
        staying silent is not a check.
        """
        # Local import: ``src.middleware.auth`` imports ``decode_access_token``
        # from this module, so a module-level import here is a cycle.
        from src.middleware.auth import outranks

        if not outranks(actor.role, role):
            raise RoleEscalationError(
                f"Role '{actor.role}' may not grant '{role}': a role may only "
                "be granted below your own"
            )

    @staticmethod
    def assert_may_manage(actor: User, subject: User) -> None:
        """Refuse unless ``actor`` may modify ``subject``.

        An actor may modify a user *strictly below* their own rank, or
        themselves. Equal rank is refused so that no single admin can disable
        or demote a peer, and no role can touch a role above it — which is what
        stops an admin setting ``is_active=false`` on the owner.

        Self-service survives: editing your own display name is not escalation,
        and a role change is still bounded by ``assert_may_grant``.
        """
        if subject.id is not None and subject.id == actor.id:
            return

        from src.middleware.auth import outranks

        if not outranks(actor.role, subject.role):
            raise RoleEscalationError(
                f"Role '{actor.role}' may not modify a user with role "
                f"'{subject.role}': only a role below your own is in reach"
            )

    # ------------------------------------------------------------------
    # User CRUD
    # ------------------------------------------------------------------

    @staticmethod
    async def create_user(
        db: AsyncSession,
        data: UserCreate,
        *,
        actor: User,
    ) -> UserResponse:
        """Create a user whose role ``actor`` is entitled to grant.

        Raises:
            RoleEscalationError: if ``actor`` may not grant ``data.role``.
            DuplicateEmailError: if the email is already in use.
        """
        AuthService.assert_may_grant(actor, data.role)
        return await AuthService._insert_user(db, data)

    @staticmethod
    async def self_signup(
        db: AsyncSession,
        data: SignupCreate,
    ) -> UserResponse:
        """Create a self-service account with the least-privileged active role."""
        return await AuthService._insert_user(
            db,
            UserCreate(
                email=data.email,
                password=data.password,
                display_name=data.display_name,
                role="viewer",
            ),
        )

    @staticmethod
    async def bootstrap_first_user(
        db: AsyncSession,
        data: UserCreate,
    ) -> UserResponse:
        """Create the deployment's first user as its owner.

        The only path that may mint an owner, so it is fenced rather than
        ranked: it refuses unless the users table is empty, and it forces the
        role to ``owner`` whatever the payload asked for. The fence is checked
        here, at the sink, and again by the route — a concurrent double
        bootstrap cannot create a second owner because the count and the
        insert happen under one transaction-scoped advisory lock. Taking the
        lock *before* the count is what makes the fence atomic: without it,
        both statements could see zero users and both commit an owner row.

        Raises:
            BootstrapClosedError: if any user already exists.
            DuplicateEmailError: if the email is already in use.
        """
        from sqlalchemy import func, text

        # The lock is held until ``_insert_user`` commits; a second bootstrap
        # blocks here, then counts one user and closes. ``pg_advisory_xact_lock``
        # rather than ``pg_advisory_lock`` because a session-scoped lock would
        # outlive the request that failed to release it.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": BOOTSTRAP_LOCK_KEY},
        )

        total = await db.scalar(select(func.count()).select_from(User))
        if total:
            raise BootstrapClosedError()
        return await AuthService._insert_user(
            db, data.model_copy(update={"role": "owner"})
        )

    @staticmethod
    async def _insert_user(db: AsyncSession, data: UserCreate) -> UserResponse:
        """Insert a user row. Policy is the caller's; this is the mechanism."""
        # Check for duplicate email
        stmt = select(User).where(User.email == data.email)
        result = await db.execute(stmt)
        if result.scalar_one_or_none() is not None:
            raise DuplicateEmailError(data.email)

        user = User(
            email=data.email,
            hashed_password=hash_password(data.password),
            display_name=data.display_name,
            role=data.role,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return AuthService._user_to_response(user)

    @staticmethod
    async def list_users(
        db: AsyncSession,
        *,
        include_inactive: bool = False,
    ) -> list[UserResponse]:
        """Return all active (or all) users ordered by email."""
        stmt = select(User)
        if not include_inactive:
            stmt = stmt.where(User.is_active.is_(True))
        stmt = stmt.order_by(User.email)
        result = await db.execute(stmt)
        users = result.scalars().all()
        return [AuthService._user_to_response(u) for u in users]

    @staticmethod
    async def get_user(
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> UserResponse | None:
        """Return a single user by ID, or None if not found."""
        stmt = select(User).where(User.id == user_id)
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()
        return AuthService._user_to_response(user) if user else None

    @staticmethod
    async def get_user_by_email(
        db: AsyncSession,
        email: str,
    ) -> UserResponse | None:
        """Return a single user by email, or None if not found."""
        stmt = select(User).where(User.email == email)
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()
        return AuthService._user_to_response(user) if user else None

    @staticmethod
    async def update_user(
        db: AsyncSession,
        user_id: uuid.UUID,
        data: UserUpdate,
        *,
        actor: User,
    ) -> UserResponse:
        """Partially update a user. Returns updated user.

        Two guards, both at the sink so a second caller cannot skip them:
        ``assert_may_manage`` bounds *who* may be modified, and, when the
        payload sets a role, ``assert_may_grant`` bounds *what* may be
        granted. The first is what stops an admin disabling the owner; the
        second stops an admin promoting themselves or anyone else to owner.

        Raises:
            UserNotFoundError: if user does not exist.
            RoleEscalationError: if ``actor`` may not modify ``user`` or
                grant the requested role.
        """
        stmt = select(User).where(User.id == user_id)
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(str(user_id))

        update_data = data.model_dump(exclude_unset=True)
        if "role" in update_data:
            AuthService.assert_may_grant(actor, update_data["role"])
        AuthService.assert_may_manage(actor, user)

        for field, value in update_data.items():
            setattr(user, field, value)

        await db.commit()
        await db.refresh(user)
        return AuthService._user_to_response(user)

    @staticmethod
    async def deactivate_user(
        db: AsyncSession,
        user_id: uuid.UUID,
        *,
        actor: User,
    ) -> UserResponse:
        """Deactivate a user by setting is_active=False.

        Uses the same rank guard as ``update_user``'s ``is_active`` field:
        the DELETE route is owner-only, but that gate only says the caller is
        an owner — not that the *subject* is below them, so an owner could
        otherwise disable a peer owner.

        Raises:
            UserNotFoundError: if user does not exist.
            RoleEscalationError: if ``actor`` may not modify ``user``.
        """
        stmt = select(User).where(User.id == user_id)
        result = await db.execute(stmt)
        user = result.scalar_one_or_none()
        if user is None:
            raise UserNotFoundError(str(user_id))

        AuthService.assert_may_manage(actor, user)

        user.is_active = False
        await db.commit()
        await db.refresh(user)
        return AuthService._user_to_response(user)
