"""FastAPI router for LLM Chat Interface — WebSocket + REST skill endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
import logging

logger = logging.getLogger("accounting-api.chat")
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services import llm_config as llm_cfg
from src.services.chat_service import ChatService
from src.services.llm_credential import use_llm_credential
from src.services.skill_registry import SkillRegistry
from src.validators.chat import (
    ErrorMessage,
    ToolCall,
    ToolResult,
    UserMessage,
)
from src.tenancy.scope import isolated
from src.tenancy.context import resolve_entity_id, websocket_entity_scope
from src.tenancy.scope_enforcement import current_entity_scope
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1", tags=["Chat"], route_class=PermissionRoute)
# The socket cannot use the HTTP dependency: ``HTTPBearer`` needs a Request,
# and a websocket scope has none — the app-level ``Depends(get_current_user)``
# turns the handshake into a 500. It authenticates itself in
# ``_authenticate_websocket`` and is mounted without that dependency.
ws_router = APIRouter(prefix="/api/v1", tags=["Chat"], route_class=PermissionRoute)

_chat_service = ChatService()
_registry = SkillRegistry()


# ---------------------------------------------------------------------------
# WebSocket /ws/chat/{session_id}
# ---------------------------------------------------------------------------
async def _authenticate_websocket(websocket: WebSocket) -> "User | None":
    """Resolve the user for a WebSocket handshake, or None.

    Router-level ``Depends(get_current_user)`` does not apply to websockets,
    so this endpoint used to accept any socket and run tools for it — the
    same second path around the posting gate as the tool executor (finding
    20). Browsers cannot set headers on a WebSocket, so the token may arrive
    as ``?token=`` as well as ``Authorization: Bearer``.
    """
    from src.config.database import get_db
    from src.services.auth_service import decode_access_token

    token = websocket.query_params.get("token")
    if not token:
        header = websocket.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            token = header[7:]
    if not token:
        return None
    try:
        payload = decode_access_token(token)
    except Exception:  # noqa: BLE001 — an unreadable token is simply unauthorised
        return None
    if not payload or not payload.get("sub"):
        return None
    try:
        user_id = uuid.UUID(str(payload["sub"]))
    except (TypeError, ValueError):
        return None
    async for db in get_db():
        return await db.get(User, user_id)
    return None


def _websocket_permitted(user: "User") -> bool:
    """Enforce the socket's declared ``module``/``access`` in-band.

    ``PermissionRoute`` is an ``APIRoute``; a WebSocket route is a different
    class and receives none of its dependencies, so ``module="chat",
    access="read"`` was declared in the manifest and checked nowhere.  This is
    the T4 half of the gap T6a found while binding the entity scope.

    Mirrors ``permission_mode()`` exactly: ``off`` adds nothing, ``log`` records
    a would-be denial and allows, ``enforce`` refuses.  Refusing closes the
    socket with 4403 -- a WebSocket has no status code to answer with.
    """
    from src.middleware.auth import check_module_permission
    from src.middleware.permissions import permission_mode, record_would_be_denial

    mode = permission_mode()
    if mode == "off":
        return True
    role = getattr(user, "role", "<unknown>")
    if check_module_permission(role, "chat", "read"):
        return True
    if mode == "log":
        record_would_be_denial(
            module="chat", access="read", role=role, path="/api/v1/ws/chat/{session_id}"
        )
        return True
    return False


@asynccontextmanager
async def _ws_llm_context(user: User, websocket: WebSocket) -> AsyncIterator[None]:
    """One DB session for this message, one request-scoped key, always reset.

    The REST route wraps its pipeline call in ``use_llm_credential``; the
    socket does the same, but *per message* rather than per connection, so a
    key rotated between two messages takes effect on the next one and no
    override outlives the message that installed it.

    The entity comes from the scope ``websocket_entity_scope`` bound (absent
    when ``ENTITY_SCOPE_MODE=off``); otherwise it is read from the socket's
    own signals.  A malformed or ambiguous signal is treated as no entity --
    the user-level key still resolves, and the socket is not dropped over it.
    """
    entity_id = current_entity_scope.get()
    if entity_id is None:
        try:
            entity_id = resolve_entity_id(websocket, required=False)
        except HTTPException:
            entity_id = None

    gen = get_db()
    db = await anext(gen)
    try:
        async with use_llm_credential(db, user_id=user.id, entity_id=entity_id):
            yield
    finally:
        await gen.aclose()


@ws_router.websocket("/ws/chat/{session_id}")
@websocket_entity_scope
@isolated(auth="public", scope="entity:required", module="chat", access="read")
async def chat_websocket(websocket: WebSocket, session_id: str) -> None:
    """WebSocket endpoint for multi-turn LLM chat."""
    user = await _authenticate_websocket(websocket)
    if user is None:
        await websocket.close(code=4401)
        return
    if not _websocket_permitted(user):
        await websocket.close(code=4403)
        return
    await websocket.accept()
    PROCESSING_TIMEOUT = float(os.getenv("WS_PROCESSING_TIMEOUT", "120"))
    _cancel_current = False  # flag for stop requests

    try:
        cancel_event: "asyncio.Event | None" = None

        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                err = ErrorMessage(
                    session_id=session_id,
                    code="INVALID_JSON",
                    message="Could not parse message as JSON.",
                )
                await websocket.send_text(err.model_dump_json())
                continue

            msg_type = data.get("type", "")
            content = data.get("content", "")

            # ── Handle stop/cancel requests ──────────────────────────
            if msg_type == "stop":
                if cancel_event is not None:
                    cancel_event.set()
                _cancel_current = True
                logger.info("Stop requested for session %s", session_id)
                await websocket.send_text(json.dumps({
                    "type": "cancelled",
                    "content": "Processing cancelled.",
                }))
                continue

            if not content or msg_type != "user_message":
                err = ErrorMessage(
                    session_id=session_id,
                    code="BAD_REQUEST",
                    message="Expected a 'user_message' with non-empty 'content'.",
                )
                await websocket.send_text(err.model_dump_json())
                continue

            # Process the message through the chat pipeline (with timeout)
            _cancel_current = False
            cancel_event = asyncio.Event()

            # Progress callback — sends intermediate tool-call notifications
            async def _send_progress(skill_id: str, params: dict, step: int, total: int) -> None:
                await websocket.send_text(json.dumps({
                    "type": "tool_calls",
                    "content": f"Step {step}/{total}: {skill_id}...",
                    "tools": [{"id": "", "name": skill_id, "args": params}],
                }))

            try:
                async with _ws_llm_context(user, websocket):
                    result = await asyncio.wait_for(
                        _chat_service.process_message(
                            session_id, content,
                            user_id=user.id,
                            cancel_event=cancel_event,
                            on_tool_start=_send_progress,
                        ),
                        timeout=PROCESSING_TIMEOUT,
                    )
            except HTTPException:
                # A stored credential that cannot be opened is a 503 from
                # ``use_llm_credential``; on a socket there is no status code,
                # so it is a typed error and the loop continues.  It is not a
                # pipeline failure and never falls back to the config key.
                logger.error("LLM credential unavailable (session %s)", session_id)
                await websocket.send_text(json.dumps({
                    "type": "error",
                    "code": "VAULT_UNAVAILABLE",
                    "content": "Credential vault unavailable; ask an owner to check the key.",
                }))
                continue
            except asyncio.TimeoutError:
                logger.warning("Processing timed out (session %s)", session_id)
                await websocket.send_text(json.dumps({
                    "type": "error",
                    "content": "Request timed out — please try a shorter query.",
                }))
                continue
            except asyncio.CancelledError:
                logger.info("Processing cancelled by user (session %s)", session_id)
                await websocket.send_text(json.dumps({
                    "type": "cancelled",
                    "content": "Processing stopped.",
                }))
                continue
            except Exception as exc:
                logger.error("Chat processing failed (session %s): %s", session_id, exc)
                await websocket.send_text(json.dumps({
                    "type": "error",
                    "content": f"LLM processing failed: {exc}",
                }))
                continue

            # Send response — may be a text reply or a tool call
            response_text = result.get("message", {}).get("text", "")
            tc = result.get("tool_call")

            if tc and tc.get("skill_id"):
                # Tool call was executed — send tool call + result
                tool_call = ToolCall(
                    session_id=session_id,
                    skill_id=tc["skill_id"],
                    params=tc.get("params", {}),
                    confidence=tc.get("confidence", 1.0),
                )
                await websocket.send_text(tool_call.model_dump_json())

                tool_result = ToolResult(
                    session_id=session_id,
                    tool_call_id=tool_call.tool_call_id,
                    success=tc.get("result", {}).get("success", False),
                    result={
                        "response": response_text,
                        "persona": result.get("message", {}).get("persona", "professional"),
                        "detail": tc.get("result", {}).get("result"),
                    },
                )
                await websocket.send_text(tool_result.model_dump_json())
            else:
                # Text response (no tool call) — send as a chat message
                await websocket.send_text(json.dumps({
                    "type": "assistant_message",
                    "session_id": session_id,
                    "content": response_text,
                }))

    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected (session %s)", session_id)


# ---------------------------------------------------------------------------
# GET /skills — list all skills
# ---------------------------------------------------------------------------
class SkillListResponse(BaseModel):
    skills: list[dict[str, Any]]
    total: int


@router.get(
    "/skills",
    response_model=SkillListResponse,
    summary="List all registered skills",
)
@isolated(auth="authenticated", scope="entity:required", module="chat", access="read")
async def list_skills(category: Optional[str] = None) -> SkillListResponse:
    """Return all skills, optionally filtered by category."""
    skills = _registry.list_skills(category)
    return SkillListResponse(skills=skills, total=len(skills))


# ---------------------------------------------------------------------------
# GET /skills/{skill_id} — skill detail
# ---------------------------------------------------------------------------
@router.get(
    "/skills/{skill_id}",
    summary="Get skill detail",
)
@isolated(auth="authenticated", scope="entity:required", module="chat", access="read")
async def get_skill(skill_id: str) -> dict[str, Any]:
    """Return a single skill definition by ID."""
    skill = _registry.get_skill(skill_id)
    if skill is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
    return skill


# ---------------------------------------------------------------------------
# POST /chat/message — REST endpoint for chat messages
# ---------------------------------------------------------------------------
class ChatMessageRequest(BaseModel):
    session_id: str
    message: str
    persona: str = "professional"


class ChatMessageResponse(BaseModel):
    session_id: str
    message: dict[str, Any]
    tool_call: Optional[dict[str, Any]] = None


@router.post(
    "/chat/message",
    response_model=ChatMessageResponse,
    summary="Process a chat message via REST (fallback for WS-unavailable clients)",
)
@isolated(auth="authenticated", scope="entity:required", module="chat", access="write")
async def chat_message(
    body: ChatMessageRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ChatMessageResponse:
    """Process a chat message through the same pipeline as the WebSocket endpoint.

    This is the fallback REST endpoint used by the Chat UI when WebSocket
    bridging is unavailable.  It returns the full pipeline result including the
    formatted response and tool-call metadata.

    The LLM credential override is installed around the pipeline call, so the
    model is called with the acting user's stored key when one exists.  A
    helper 503 (an unopenable stored credential) propagates unchanged; only a
    pipeline failure becomes a 502.
    """
    entity_id = resolve_entity_id(request, required=False)
    async with use_llm_credential(
        db, user_id=current_user.id, entity_id=entity_id
    ):
        try:
            result = await _chat_service.process_message(
                body.session_id, body.message, user_id=current_user.id
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(
                "Chat processing failed (session %s): %s", body.session_id, exc
            )
            raise HTTPException(status_code=502, detail=f"LLM processing failed: {exc}")
    return ChatMessageResponse(
        session_id=result["session_id"],
        message=result["message"],
        tool_call=result["tool_call"],
    )


# ---------------------------------------------------------------------------
# POST /skills/reload — reload registry from YAML
# ---------------------------------------------------------------------------
class ReloadResponse(BaseModel):
    skills: list[dict[str, Any]]
    total: int
    message: str


@router.post(
    "/skills/reload",
    response_model=ReloadResponse,
    summary="Reload skill registry from YAML",
)
@isolated(auth="authenticated", scope="entity:required", module="chat", access="write")
async def reload_skills() -> ReloadResponse:
    """Force a reload of the skill registry from the YAML file on disk."""
    skills = _registry.reload()
    return ReloadResponse(
        skills=skills,
        total=len(skills),
        message=f"Reloaded {len(skills)} skills from registry.yaml",
    )


# ---------------------------------------------------------------------------
# LLM configuration (Contract F33) — runtime store with optional persistence
# ---------------------------------------------------------------------------


class LLMConfigUpdate(BaseModel):
    api_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None


def _masked_config() -> dict[str, Any]:
    cfg = llm_cfg.get_config()
    key = llm_cfg.get_api_key()  # "" in vault mode: the key is not ours to show
    source = llm_cfg.key_source()
    return {
        "api_url": cfg["api_url"],
        "model": cfg["model"],
        "has_key": bool(key) or source == "katra-vault",
        "api_key": (key[:8] + "***") if key else "",
        "key_source": source,
    }


@router.get("/chat/llm-config")
@isolated(auth="authenticated", scope="entity:required", module="chat", access="read")
async def get_llm_config() -> dict[str, Any]:
    """Current LLM configuration (key masked)."""
    return _masked_config()


@router.post("/chat/llm-config")
@isolated(auth="authenticated", scope="entity:required", module="chat", access="write")
async def update_llm_config(body: LLMConfigUpdate) -> dict[str, Any]:
    """Update the runtime LLM configuration; takes effect immediately."""
    llm_cfg.update_config(
        {
            k: v
            for k, v in {
                "api_url": body.api_url,
                "model": body.model,
                "api_key": body.api_key,
            }.items()
            if v
        }
    )
    return {"status": "ok", "config": _masked_config()}
