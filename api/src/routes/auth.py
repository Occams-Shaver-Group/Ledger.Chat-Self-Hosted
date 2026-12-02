"""FastAPI router for authentication and user management endpoints."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, get_optional_user, require_role
from src.models.user import User
from src.services.auth_service import (
    AuthService,
    DuplicateEmailError,
    InvalidCredentialsError,
    UserNotFoundError,
)
from src.services.auth_service import create_access_token
from src.services.invite_service import InviteError, InviteService
from src.validators.auth import (
    TokenResponse,
    UserCreate,
    UserListResponse,
    UserLogin,
    UserResponse,
    UserUpdate,
    MessageResponse,
)
from src.validators.invite import (
    InviteAccept,
    InviteCreate,
    InviteCreatedResponse,
    InviteListResponse,
    InviteResponse,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute
from src.middleware.throttle import login_throttle, throttle_keys_for

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"], route_class=PermissionRoute)
_bearer_scheme = HTTPBearer(auto_error=False)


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
@isolated(auth="public", scope="self", module="auth", access="write")
async def register(
    data: UserCreate,
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Register a user.

    The FIRST user bootstraps an empty deployment and is always an owner;
    every later registration requires an owner/admin token.
    """
    from sqlalchemy import func, select

    from src.middleware.auth import get_current_user, has_permission
    from src.models.user import User as UserModel

    total = await db.scalar(select(func.count()).select_from(UserModel))
    if not total:
        data = data.model_copy(update={"role": "owner"})
        try:
            return await AuthService.create_user(db, data)
        except DuplicateEmailError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)

    if current_user is None or not has_permission(current_user.role, "admin"):
        raise HTTPException(status_code=403, detail="Registration requires an owner or admin")

    try:
        return await AuthService.create_user(db, data)
    except DuplicateEmailError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /login — Authenticate and return JWT
# ---------------------------------------------------------------------------

@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Login and receive JWT token",
    status_code=status.HTTP_200_OK,
    responses={401: {"description": "Invalid credentials"}},
)
@isolated(auth="public", scope="self", module="auth", access="write")
async def login(
    data: UserLogin,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """Authenticate with email and password. Returns a JWT access token.

    Throttled (T7): a wrong password counts against both the (client, email)
    pair and the client alone, and either being over its limit is a 429.  See
    ``src/middleware/throttle.py`` for why it is two keys and not one.
    """
    keys = throttle_keys_for(request, data.email)
    decision = login_throttle.check(keys)
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=decision.detail,
            headers={"Retry-After": str(decision.retry_after)},
        )

    try:
        user = await AuthService.authenticate(db, data.email, data.password)
    except InvalidCredentialsError as exc:
        # Recorded for an unknown address exactly as for a known one, so the
        # throttle is not an account-existence oracle.
        login_throttle.record_failure(keys)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    login_throttle.record_success(keys)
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
@isolated(auth="authenticated", scope="self", module="auth", access="read")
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
@isolated(auth="authenticated", scope="self", module="auth", access="read")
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
@isolated(auth="authenticated", scope="self", module="auth", access="read")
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
@isolated(auth="authenticated", scope="self", module="auth", access="write")
async def update_user(
    user_id: uuid.UUID,
    data: UserUpdate,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Partially update a user. Requires Owner or Admin role."""
    try:
        return await AuthService.update_user(db, user_id, data)
    except UserNotFoundError as exc:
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
@isolated(auth="authenticated", scope="self", module="auth", access="write")
async def deactivate_user(
    user_id: uuid.UUID,
    current_user: User = Depends(require_role("owner")),
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Deactivate a user (Owner only). Admins cannot delete users."""
    try:
        return await AuthService.deactivate_user(db, user_id)
    except UserNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /invites — Create an invitation (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.post(
    "/invites",
    response_model=InviteCreatedResponse,
    summary="Create an invitation",
    status_code=status.HTTP_201_CREATED,
    responses={
        403: {"description": "Forbidden (role escalation guard)"},
        409: {"description": "Email already registered"},
    },
)
@isolated(auth="authenticated", scope="self", module="admin", access="write")
async def create_invite(
    data: InviteCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InviteCreatedResponse:
    """Create an invite and return the raw token — exactly once.

    The response body contains a bearer credential that creates an account.
    It must not be logged.  The token is not stored; only its SHA-256 is.

    An inviter may grant only a role strictly below their own: an ``admin``
    cannot create an ``admin`` or ``owner`` invite, an ``owner`` can create an
    ``admin`` invite but not another ``owner``.  A caller below ``admin`` is
    refused by this route's ``admin`` write declaration before the handler runs.
    """
    try:
        invite, raw_token = await InviteService.create_invite(
            db, current_user, data.email, data.role
        )
    except InviteError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return InviteCreatedResponse(
        invite=InviteResponse.model_validate(invite),
        token=raw_token,
    )


# ---------------------------------------------------------------------------
# GET /invites — List pending invitations (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.get(
    "/invites",
    response_model=InviteListResponse,
    summary="List pending invitations",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="self", module="admin", access="read")
async def list_invites(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InviteListResponse:
    """List pending invites. Requires Admin or Owner.

    Declared under the ``admin`` module, whose read level is ``admin``, so the
    normal GET⇒read rule gates this route: ``/auth`` keeps read=viewer for
    self-service ``/auth/me`` without carving out an exception here.  Neither a
    raw token nor ``token_sha256`` can appear in the response —
    ``InviteResponse`` has no field for either.
    """
    invites = [
        InviteResponse.model_validate(invite)
        for invite in await InviteService.list_invites(db)
    ]
    return InviteListResponse(invites=invites, total=len(invites))


# ---------------------------------------------------------------------------
# DELETE /invites/{invite_id} — Revoke an invitation (Admin/Owner only)
# ---------------------------------------------------------------------------

@router.delete(
    "/invites/{invite_id}",
    response_model=InviteResponse,
    summary="Revoke an invitation",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Invite not found"},
        409: {"description": "Invite already accepted"},
    },
)
@isolated(auth="authenticated", scope="self", module="admin", access="write")
async def revoke_invite(
    invite_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InviteResponse:
    """Revoke a pending invite. Requires Admin or Owner."""
    try:
        invite = await InviteService.revoke_invite(db, invite_id)
    except InviteError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return InviteResponse.model_validate(invite)


# ---------------------------------------------------------------------------
# POST /invites/accept — Redeem an invitation (public)
# ---------------------------------------------------------------------------

@router.post(
    "/invites/accept",
    response_model=UserResponse,
    summary="Accept an invitation",
    status_code=status.HTTP_201_CREATED,
    responses={400: {"description": "Invitation invalid or expired"}},
)
@isolated(auth="public", scope="self", module="auth", access="write")
async def accept_invite(
    data: InviteAccept,
    db: AsyncSession = Depends(get_db),
) -> UserResponse:
    """Create the invited account from a token, password and display name.

    Public by design: the invitee has no account yet, so there is nothing to
    authenticate with.  Unknown, malformed, expired, revoked and
    already-accepted tokens all return the same 400 body, so this endpoint is
    not an oracle.  No rate limit is applied — a 256-bit random token cannot be
    guessed, and a throttle would only create a denial-of-service lever.
    """
    try:
        user = await InviteService.accept_invite(
            db, data.token, data.password, data.display_name
        )
    except InviteError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return AuthService._user_to_response(user)
