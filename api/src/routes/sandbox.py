"""FastAPI router for the F1 sandbox redeem endpoint.

Included **without** the app-wide ``_AUTH`` dependency: a visitor has no
session yet — this call is how they get one. That does not make it public.
In the sandbox deployment the API listens on loopback and this route still
demands the ``X-Sandbox-Secret`` header only chat-ui holds, compared in
constant time; without the header it answers 403 before reading the body.

The order of the checks is the security property:

1. ``SANDBOX_MODE=1`` or 404 — a self-hosted install has no such door.
2. The service secret or 403/503.
3. The per-address rate limit or 429 (counted from the attempt rows).
4. The link's HMAC and expiry or 401 — never saying which failed.
5. Redeem.

A failure at step 4 still writes an attempt row, so guessing costs the same
as succeeding.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services import sandbox_service
from src.services.sandbox_service import SandboxError
from src.validators.auth import UserResponse
from src.validators.sandbox import SandboxLinkRequest, SandboxRedeemResponse
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

async def require_sandbox_mode() -> None:
    """A normal install must not acknowledge the route, even for a bad body."""
    if not sandbox_service.sandbox_enabled():
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(
    prefix="/api/v1/sandbox",
    tags=["Sandbox"],
    dependencies=[Depends(require_sandbox_mode)],
    route_class=PermissionRoute,
)


@router.post(
    "/redeem",
    response_model=SandboxRedeemResponse,
    status_code=status.HTTP_200_OK,
    summary="Exchange a signed sandbox link for a session",
    responses={
        401: {"description": "Invalid or expired link"},
        403: {"description": "Missing or wrong service secret"},
        404: {"description": "Sandbox mode is not enabled"},
        429: {"description": "Too many redemption attempts"},
        503: {"description": "Sandbox is not configured"},
    },
)
@isolated(auth="public", scope="tenant", module="sandbox", access="write")
async def redeem_sandbox_link(
    data: SandboxLinkRequest,
    request: Request,
    x_sandbox_secret: Optional[str] = Header(
        default=None, alias="X-Sandbox-Secret"
    ),
    db: AsyncSession = Depends(get_db),
) -> SandboxRedeemResponse:
    """Verify the link, mint or reuse the synthetic user, return a JWT."""
    if not sandbox_service.sandbox_enabled():
        # A normal install must not even acknowledge the route exists.
        raise HTTPException(status_code=404, detail="Not Found")

    ip_hash = sandbox_service.hash_ip(
        sandbox_service.client_ip(request),
        sandbox_service.redeem_secret(),
    )
    user_agent = sandbox_service.clip_user_agent(
        request.headers.get("user-agent")
    )

    try:
        sandbox_service.check_service_secret(x_sandbox_secret)
        await sandbox_service.check_rate_limit(db, ip_hash)
    except SandboxError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    try:
        link = sandbox_service.verify_link(
            e=data.e,
            signup_id=data.id,
            exp=data.exp,
            token=data.t,
            secret=sandbox_service.link_secret(),
        )
    except SandboxError as exc:
        await sandbox_service.record_failure(
            db,
            email_hash=sandbox_service.email_hash(data.e),
            signup_id=sandbox_service.parse_signup_id(data.id),
            token_exp=data.exp,
            ip_hash=ip_hash,
            user_agent=user_agent,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    try:
        redemption = await sandbox_service.redeem(
            db, link, ip_hash=ip_hash, user_agent=user_agent
        )
    except SandboxError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    return SandboxRedeemResponse(
        access_token=redemption.access_token,
        token_type="bearer",
        expires_in=redemption.expires_in,
        user=UserResponse.model_validate(redemption.user),
    )
