"""The MCP gateway's execution path — one implementation, not a re-description.

The gateway exposes the same 44 tools the chat uses. Proxying each tool to a
REST route made the tool schema and the route contract disagree (a tool that
promises ``description``/``amount`` posted to an endpoint that requires
``postings``; ``vat.*`` passed a period id where the route wanted a return id).
There is exactly one implementation of the tool semantics —
``ToolExecutor`` — and the chat and the gateway both call it.

This route is that seam. It does not add capability: every tool it runs is one
the chat already runs for the same authenticated user, through the same
approval gate (money tools are refused without a user, and check it before
creating a draft).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.tool_executor import ToolExecutor
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/tools", tags=["Tools"], route_class=PermissionRoute)


class ToolExecuteRequest(BaseModel):
    """A tool id and its arguments — the registry's own schema."""

    tool: str = Field(..., min_length=1, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post(
    "/execute",
    summary="Execute a chat/MCP tool",
    responses={
        404: {"description": "No such tool"},
    },
)
@isolated(auth="authenticated", scope="entity:optional", module="tools", access="write")
async def execute_tool(
    data: ToolExecuteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Run one registry tool and return its ``{success, result|error}`` envelope.

    A tool-level failure is a 200 with ``success: false``: it is an answer
    about the book (a refusal, a validation message), not a transport error,
    and the MCP client must see the reason rather than a bare HTTP code.
    """
    if data.tool not in ToolExecutor.SUPPORTED_TOOLS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown tool: {data.tool}",
        )

    result = await ToolExecutor.execute(
        db, data.tool, data.arguments, user_id=current_user.id
    )
    if not isinstance(result, dict):
        result = {"success": True, "result": result}
    return result
