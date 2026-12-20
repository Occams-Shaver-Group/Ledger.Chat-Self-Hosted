"""FastAPI router for authentication and user management endpoints."""

from __future__ import annotations

import hmac
import logging
import os
import time
import uuid
from collections import deque
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, get_optional_user, require_role
from src.models.user import User
from src.services.auth_service import (
    AuthService,
    BootstrapClosedError,
    DuplicateEmailError,
    InvalidCredentialsError,
    RoleEscalationError,
    UserNotFoundError,
)
from src.services.auth_service import create_access_token
from src.services import login_throttle
from src.services.login_throttle import LoginThrottled
from src.validators.auth import (
    SignupCreate,
    TokenResponse,
    UserCreate,
    UserListResponse,
    UserLogin,
    UserResponse,
    UserUpdate,
    MessageResponse,
)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])
_bearer_scheme = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)

#: The header an operator presents to create the FIRST user. This is a
#: deployment bootstrap secret, not an account password: without it, whoever
#: reaches a fresh internet-facing instance first becomes its owner.
SETUP_TOKEN_HEADER = "x-setup-token"


def _require_bootstrap_token(request: Request) -> None:
    """Fail closed unless the one-time setup token is configured and matched.

    The comparison is constant-time. An unset variable closes bootstrap
    rather than reverting to the old first-caller-wins behaviour; an operator
    sets ``SETUP_TOKEN`` in the environment (and may unset it after setup).
    """
    expected = os.getenv("SETUP_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail=(
                "First-user bootstrap is closed: set SETUP_TOKEN in the "
                "deployment environment and present it in the "
                f"{SETUP_TOKEN_HEADER} header"
            ),
        )
    supplied = request.headers.get(SETUP_TOKEN_HEADER, "")
    if not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=403,
            detail="A valid setup token is required to create the first user",
        )


#: Bootstrap attempts are also braked per caller. This is process-local (a
#: multi-worker deployment gets N windows), but it is enough to stop a script
#: hammering the unauthenticated door; the SETUP_TOKEN is the real gate.
_BOOTSTRAP_WINDOW_SECONDS = 900
_BOOTSTRAP_MAX_ATTEMPTS = 10
_bootstrap_attempts: dict[str, deque[float]] = {}


def _bootstrap_rate_limit(request: Request) -> None:
    client = getattr(request, "client", None)
    key = getattr(client, "host", None) or "unknown"
    now = time.monotonic()
    recent = _bootstrap_attempts.setdefault(key, deque())
    while recent and now - recent[0] >= _BOOTSTRAP_WINDOW_SECONDS:
        recent.popleft()
    if len(recent) >= _BOOTSTRAP_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many bootstrap attempts; try again later.",
            headers={"Retry-After": str(_BOOTSTRAP_WINDOW_SECONDS)},
        )
    recent.append(now)


# ---------------------------------------------------------------------------
# POST /register — Create a new user (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.post(
    "/register",
    response_model=UserResponse,
    summary="Register a new user",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "Email already registered"}, 403: {"description": "Forbidden"}},
)
async def register(
    data: UserCreate,
    request: Request,
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Register a user.

    The FIRST user bootstraps an empty deployment and is always an owner;
    every later registration requires an owner/admin token *and* may grant
    only a role strictly below the caller's own — the same rule the profile
    PATCH applies, so an admin cannot register the owner they could not
    promote to. Both checks live in ``AuthService``, not here.
    """
    from sqlalchemy import func, select

    from src.middleware.auth import has_permission
    from src.models.user import User as UserModel

    total = await db.scalar(select(func.count()).select_from(UserModel))
    if not total:
        _bootstrap_rate_limit(request)
        _require_bootstrap_token(request)
        try:
            return await AuthService.bootstrap_first_user(db, data)
        except (BootstrapClosedError, DuplicateEmailError) as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)

    if current_user is None or not has_permission(current_user.role, "admin"):
        raise HTTPException(status_code=403, detail="Registration requires an owner or admin")

    try:
        return await AuthService.create_user(db, data, actor=current_user)
    except (DuplicateEmailError, RoleEscalationError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


#: Self-service sign-up is braked per caller like bootstrap. An unauthenticated
#: account-creation door needs a ceiling; the deployment can close it entirely
#: with SELF_SIGNUP_ENABLED=0.
_SIGNUP_WINDOW_SECONDS = 900
_SIGNUP_MAX_ATTEMPTS = 20
_signup_attempts: dict[str, deque[float]] = {}


def _signup_rate_limit(request: Request) -> None:
    client = getattr(request, "client", None)
    key = getattr(client, "host", None) or "unknown"
    now = time.monotonic()
    recent = _signup_attempts.setdefault(key, deque())
    while recent and now - recent[0] >= _SIGNUP_WINDOW_SECONDS:
        recent.popleft()
    if len(recent) >= _SIGNUP_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many sign-up attempts; try again later.",
            headers={"Retry-After": str(_SIGNUP_WINDOW_SECONDS)},
        )
    recent.append(now)


# ---------------------------------------------------------------------------
# POST /signup — Create an account and sign in
# ---------------------------------------------------------------------------

@router.post(
    "/signup",
    response_model=TokenResponse,
    summary="Create a new account and receive a session token",
    status_code=status.HTTP_201_CREATED,
    responses={
        403: {"description": "Self-service sign-up is disabled"},
        409: {"description": "Email already registered"},
        503: {"description": "First-user setup token not configured"},
    },
)
async def signup(
    data: SignupCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """Create a self-service account and return a JWT.

    On an empty deployment the first sign-up is the owner bootstrap and must
    carry the deployment's X-Setup-Token. On an existing deployment the account
    is always created with the least-privileged ``viewer`` role; any role in a
    caller's payload is ignored by ``SignupCreate``. Set SELF_SIGNUP_ENABLED=0
    to close self-service sign-up for a deployment.
    """
    if os.getenv("SELF_SIGNUP_ENABLED", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        raise HTTPException(
            status_code=403,
            detail="Self-service sign-up is disabled on this deployment",
        )
    _signup_rate_limit(request)

    from sqlalchemy import func, select

    from src.models.user import User as UserModel

    total = await db.scalar(select(func.count()).select_from(UserModel))
    if not total:
        _require_bootstrap_token(request)
        try:
            user = await AuthService.bootstrap_first_user(
                db,
                UserCreate(
                    email=data.email,
                    password=data.password,
                    display_name=data.display_name,
                    role="owner",
                ),
            )
        except (BootstrapClosedError, DuplicateEmailError) as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
    else:
        try:
            user = await AuthService.self_signup(db, data)
        except DuplicateEmailError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)

    token = create_access_token(user.id, user.role)
    return TokenResponse(access_token=token, user=user)


# ---------------------------------------------------------------------------
# POST /login — Authenticate and return JWT
# ---------------------------------------------------------------------------

@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Login and receive JWT token",
    status_code=status.HTTP_200_OK,
    responses={
        401: {"description": "Invalid credentials"},
        429: {"description": "Too many login attempts"},
    },
)
async def login(
    data: UserLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """Authenticate with email and password. Returns a JWT access token.

    Every attempt is counted per submitted account and per caller BEFORE the
    password is verified (CWE-307). A caller over its window gets 429 with
    ``Retry-After`` and no bcrypt work; a failed verification leaves the
    attempt row as a failure, and a success resets the account's window.
    """
    ip = login_throttle.client_bucket(request)
    try:
        attempt = await login_throttle.enforce(db, email=data.email, ip=ip)
    except LoginThrottled as exc:
        logger.warning(
            "login_throttled email_hash=%s ip_hash=%s retry_after=%s",
            login_throttle.email_hash(data.email)[:12],
            (login_throttle.ip_hash(ip) or "-")[:12],
            exc.retry_after,
        )
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Try again later.",
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc

    try:
        user = await AuthService.authenticate(db, data.email, data.password)
    except InvalidCredentialsError as exc:
        logger.warning(
            "login_failed email_hash=%s ip_hash=%s",
            attempt.email_hash[:12],
            (attempt.ip_hash or "-")[:12],
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    await login_throttle.record_success(db, attempt)
    token = create_access_token(user.id, user.role)
    user_response = AuthService._user_to_response(user)
    return TokenResponse(access_token=token, user=user_response)


# ---------------------------------------------------------------------------
# GET /me — Current user info
# ---------------------------------------------------------------------------

@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get current user",
    status_code=status.HTTP_200_OK,
)
async def get_me(
    current_user: User = Depends(get_current_user),
) -> UserResponse:
    """Return the currently authenticated user's information."""
    return AuthService._user_to_response(current_user)


# ---------------------------------------------------------------------------
# GET /users — List users (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.get(
    "/users",
    response_model=UserListResponse,
    summary="List all users",
    status_code=status.HTTP_200_OK,
)
async def list_users(
    include_inactive: bool = False,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> UserListResponse:
    """List all users. Requires Owner or Admin role."""
    users = await AuthService.list_users(db, include_inactive=include_inactive)
    return UserListResponse(users=users, total=len(users))


# ---------------------------------------------------------------------------
# GET /users/{user_id} — Get a single user (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.get(
    "/users/{user_id}",
    response_model=UserResponse,
    summary="Get user by ID",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "User not found"}},
)
async def get_user(
    user_id: uuid.UUID,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Return a single user by ID. Requires Owner or Admin role."""
    user = await AuthService.get_user(db, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail=f"User '{user_id}' not found")
    return user


# ---------------------------------------------------------------------------
# PATCH /users/{user_id} — Update user (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.patch(
    "/users/{user_id}",
    response_model=UserResponse,
    summary="Update a user",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "User not found"}, 403: {"description": "Forbidden"}},
)
async def update_user(
    user_id: uuid.UUID,
    data: UserUpdate,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Partially update a user. Requires Owner or Admin role.

    The role gate above says the caller may administer accounts; it does not
    say *which* accounts or *which* roles. ``AuthService.update_user`` adds
    both: a user may be modified only by someone strictly senior to them (or
    by themselves), and a role may be granted only below the caller's own.
    """
    try:
        return await AuthService.update_user(
            db, user_id, data, actor=current_user
        )
    except (UserNotFoundError, RoleEscalationError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# DELETE /users/{user_id} — Deactivate user (Owner only)
# ---------------------------------------------------------------------------

@router.delete(
    "/users/{user_id}",
    response_model=UserResponse,
    summary="Deactivate a user",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "User not found"}, 403: {"description": "Forbidden"}},
)
async def deactivate_user(
    user_id: uuid.UUID,
    current_user: User = Depends(require_role("owner")),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Deactivate a user (Owner only). Admins cannot delete users.

    Owner-only is a coarse gate: ``AuthService.deactivate_user`` also refuses
    a subject at or above the caller's rank, so one owner cannot disable
    another.
    """
    try:
        return await AuthService.deactivate_user(db, user_id, actor=current_user)
    except (UserNotFoundError, RoleEscalationError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
