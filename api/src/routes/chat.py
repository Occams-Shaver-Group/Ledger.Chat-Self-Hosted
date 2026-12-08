"""FastAPI router for LLM Chat Interface — WebSocket + REST skill endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import deque
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
import logging

logger = logging.getLogger("accounting-api.chat")
from pydantic import BaseModel

from src.middleware.auth import get_current_user, require_module_access
from src.models.user import User
from src.services import llm_config as llm_cfg
from src.services.chat_gate_service import ChatGateError, MAX_MESSAGE_CHARS
from src.services.chat_service import ChatService, ChatSessionOwnershipError
from src.services.skill_registry import SkillRegistry
from src.validators.chat import (
    ErrorMessage,
    ToolCall,
    ToolResult,
    UserMessage,
)

router = APIRouter(prefix="/api/v1", tags=["Chat"])
# The socket cannot use the HTTP dependency: ``HTTPBearer`` needs a Request,
# and a websocket scope has none — the app-level ``Depends(get_current_user)``
# turns the handshake into a 500. It authenticates itself in
# ``_authenticate_websocket`` and is mounted without that dependency.
ws_router = APIRouter(prefix="/api/v1", tags=["Chat"])

_chat_service = ChatService()
_registry = SkillRegistry()

#: Cookie chat-ui sets with the API access token (Chat UI server.py).
#: ``HttpOnly`` means JavaScript cannot read it, and the browser attaches it
#: to the same-origin WebSocket handshake — so a socket can authenticate
#: without ever putting the bearer token in a URL (M19).
_SESSION_COOKIE = os.getenv("CHAT_SESSION_COOKIE", "aa_session")



#: Per-connection inbound rate limit for user messages. One socket could
#: otherwise push an unbounded number of messages, each one an LLM call and
#: possibly a tool run. The window is a sliding one; ``0`` disables the cap.
WS_RATE_LIMIT_MESSAGES = int(os.getenv("WS_RATE_LIMIT_MESSAGES", "20"))
WS_RATE_LIMIT_WINDOW_SECONDS = float(os.getenv("WS_RATE_LIMIT_WINDOW_SECONDS", "60"))

#: A chat frame is JSON around one bounded message. Uvicorn's own default is
#: 16 MiB, which is far more than this endpoint can ever need; the application
#: also refuses an oversized frame immediately after receiving it and before
#: ``json.loads``. Keep the values aligned (the Docker entrypoint passes
#: ``--ws-max-size``) so the protocol layer drops the frame before it is
#: buffered, and this check catches any deployment that starts uvicorn
#: without the flag.
WS_MAX_FRAME_BYTES = max(
    1024, int(os.getenv("WS_MAX_FRAME_BYTES", str(1024 * 1024)))
)
WS_MAX_CONNECTIONS_PER_USER = max(
    1, int(os.getenv("WS_MAX_CONNECTIONS_PER_USER", "5"))
)
_ws_connections: dict[uuid.UUID, int] = {}


def _acquire_ws_slot(user_id: uuid.UUID) -> bool:
    """Take one per-user socket slot, or refuse when the ceiling is reached.

    The counter is process-local: a multi-worker deployment gets N times the
    nominal cap, which is still a bound and is enough to stop one account
    holding every socket in a worker. It is released in the handler's
    ``finally`` so a disconnect cannot leak a slot.
    """
    current = _ws_connections.get(user_id, 0)
    if current >= WS_MAX_CONNECTIONS_PER_USER:
        return False
    _ws_connections[user_id] = current + 1
    return True


def _release_ws_slot(user_id: uuid.UUID) -> None:
    current = _ws_connections.get(user_id, 0)
    if current <= 1:
        _ws_connections.pop(user_id, None)
    else:
        _ws_connections[user_id] = current - 1


def _origin_allowed(websocket: WebSocket) -> bool:
    """Whether a browser handshake comes from an origin we trust (CSWSH).

    WebSockets are not protected by the same-origin policy, so a cookie the
    browser attaches to a cross-site handshake would authenticate the
    attacker's page. ``CHAT_UI_ORIGIN`` is an explicit comma-separated
    allow-list; otherwise ``CORS_ALLOW_ORIGINS`` is reused; otherwise the
    handshake must be same-origin with the ``Host`` the client addressed.
    A missing ``Origin`` is allowed for non-browser clients — a browser cannot
    omit it on a WebSocket handshake, so this does not reopen the attack.
    """
    raw = (websocket.headers.get("origin") or "").strip()
    if not raw:
        return True
    if raw == "null":
        return False

    configured = [
        item.strip().rstrip("/")
        for item in os.getenv("CHAT_UI_ORIGIN", "").split(",")
        if item.strip()
    ]
    if not configured:
        configured = [
            item.strip().rstrip("/")
            for item in os.getenv("CORS_ALLOW_ORIGINS", "").split(",")
            if item.strip()
        ]
    if configured:
        if "*" in configured:
            # A wildcard CORS policy must not become a wildcard WebSocket
            # policy: cookies are attached to cross-site handshakes. Fall
            # through to the same-origin check instead.
            configured = []
        else:
            return raw.rstrip("/") in configured

    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    host = (websocket.headers.get("host") or "").strip()
    if not host:
        return False
    forwarded = (websocket.headers.get("x-forwarded-proto") or "").split(",", 1)[0]
    scheme = forwarded.strip().lower() or (
        "https" if websocket.url.scheme in ("wss", "https") else "http"
    )
    return f"{parsed.scheme}://{parsed.netloc}" == f"{scheme}://{host}"


def _rate_limited(recent: "deque[float]") -> bool:
    """Record a message and say whether this one is over the limit.

    ``recent`` is the connection's own timestamps, so one noisy socket cannot
    throttle another. The timestamp is recorded only when the message is
    allowed, so a client that retries after a refusal does not extend its own
    ban until it succeeds at the boundary again.
    """
    now = time.monotonic()
    while recent and now - recent[0] >= WS_RATE_LIMIT_WINDOW_SECONDS:
        recent.popleft()
    if WS_RATE_LIMIT_MESSAGES > 0 and len(recent) >= WS_RATE_LIMIT_MESSAGES:
        return True
    recent.append(now)
    return False


# ---------------------------------------------------------------------------
# WebSocket /ws/chat/{session_id}
# ---------------------------------------------------------------------------
async def _authenticate_websocket(websocket: WebSocket) -> "User | None":
    """Resolve the user for a WebSocket handshake, or None.

    Router-level ``Depends(get_current_user)`` does not apply to websockets,
    so this endpoint used to accept any socket and run tools for it — the
    same second path around the posting gate as the tool executor (finding
    20). Identity comes from the ``Authorization: Bearer`` header or the
    HttpOnly session cookie chat-ui sets. The query-string form (``?token=``)
    is refused unconditionally — not merely disabled by default: a bearer
    token in a URL lands in proxy access logs, browser history and
    ``Referer`` headers, so there is no deployment switch that reopens it.

    A deactivated user is refused like the HTTP dependency refuses one (M34).
    """
    from src.config.database import get_db
    from src.services.auth_service import decode_access_token

    token = ""
    header = websocket.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
    if not token:
        token = (websocket.cookies.get(_SESSION_COOKIE) or "").strip()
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
        user = await db.get(User, user_id)
        # M34 — ``get_current_user`` rejects an inactive account; the socket
        # must not be a second door for an unexpired token issued before the
        # deactivation.
        if user is None or not user.is_active:
            return None
        return user
    return None


@ws_router.websocket("/ws/chat/{session_id}")
async def chat_websocket(websocket: WebSocket, session_id: str) -> None:
    """WebSocket endpoint for multi-turn LLM chat."""
    if not _origin_allowed(websocket):
        # Refuse before authentication and before accept: a cross-site page
        # never gets a usable socket, even if the victim's cookie is attached.
        logger.warning(
            "WebSocket origin refused (session %s, origin %r, host %r)",
            session_id,
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
        )
        await websocket.close(code=4403)
        return
    user = await _authenticate_websocket(websocket)
    if user is None:
        await websocket.close(code=4401)
        return
    # H1 — a session id belongs to the user who claimed it. Refuse before
    # accepting so a second user cannot continue someone else's conversation.
    try:
        await _chat_service.claim_session(session_id, user.id)
    except ChatSessionOwnershipError:
        logger.warning(
            "WebSocket session ownership refused (session %s, user %s)",
            session_id,
            user.id,
        )
        await websocket.close(code=4403)
        return
    if not _acquire_ws_slot(user.id):
        await websocket.close(code=4429)
        return
    PROCESSING_TIMEOUT = float(os.getenv("WS_PROCESSING_TIMEOUT", "120"))
    _cancel_current = False  # flag for stop requests

    try:
        await websocket.accept()
        cancel_event: "asyncio.Event | None" = None
        recent_messages: "deque[float]" = deque()

        while True:
            raw = await websocket.receive_text()
            # Enforce the frame cap BEFORE parsing. Uvicorn's --ws-max-size
            # drops a larger frame at the protocol layer; this check covers
            # deployments started without it and keeps the JSON parser away
            # from a payload the endpoint can never accept.
            if len(raw.encode("utf-8")) > WS_MAX_FRAME_BYTES:
                logger.warning(
                    "WebSocket frame over cap (%s bytes, session %s); closing",
                    len(raw.encode("utf-8")),
                    session_id,
                )
                await websocket.close(code=1009)
                return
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

            if not content or msg_type != "user_message" or not isinstance(content, str):
                err = ErrorMessage(
                    session_id=session_id,
                    code="BAD_REQUEST",
                    message="Expected a 'user_message' with non-empty 'content'.",
                )
                await websocket.send_text(err.model_dump_json())
                continue

            # ── Bounded input: size, then rate ───────────────────────
            # Both refusals are structured and cheap: neither reaches the
            # gate, the LLM or the tool executor.
            if len(content) > MAX_MESSAGE_CHARS:
                err = ErrorMessage(
                    session_id=session_id,
                    code="MESSAGE_TOO_LONG",
                    message=(
                        "Messages are limited to "
                        f"{MAX_MESSAGE_CHARS:,} characters."
                    ),
                )
                await websocket.send_text(err.model_dump_json())
                continue
            if _rate_limited(recent_messages):
                err = ErrorMessage(
                    session_id=session_id,
                    code="RATE_LIMITED",
                    message="Too many messages; wait a moment and try again.",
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
                result = await asyncio.wait_for(
                    _chat_service.process_message(
                        session_id, content,
                        user_id=user.id,
                        cancel_event=cancel_event,
                        on_tool_start=_send_progress,
                    ),
                    timeout=PROCESSING_TIMEOUT,
                )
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
            except ChatGateError as exc:
                # F66 — the gate's verdict is user-facing; its mapping is the
                # same one the REST door returns (422 injection, 503 gate
                # unavailable, 422-too-long). Nothing internal is added.
                err = ErrorMessage(
                    session_id=session_id,
                    code=exc.error_type,
                    message=exc.message,
                )
                await websocket.send_text(err.model_dump_json())
                continue
            except Exception:
                # The detail (driver messages, DSNs, stack text) belongs in the
                # log, not on the wire; the client gets a stable code.
                logger.exception("Chat processing failed (session %s)", session_id)
                err = ErrorMessage(
                    session_id=session_id,
                    code="chat_processing_failed",
                    message=(
                        "The assistant could not process that message. "
                        "Please try again."
                    ),
                )
                await websocket.send_text(err.model_dump_json())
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
    finally:
        _release_ws_slot(user.id)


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
async def chat_message(
    body: ChatMessageRequest,
    current_user: User = Depends(get_current_user),
) -> ChatMessageResponse:
    """Process a chat message through the same pipeline as the WebSocket endpoint.

    This is the fallback REST endpoint used by the Chat UI when WebSocket
    bridging is unavailable.  It returns the full pipeline result including the
    formatted response and tool-call metadata.
    """
    try:
        result = await _chat_service.process_message(
            body.session_id, body.message, user_id=current_user.id
        )
    except ChatGateError as exc:
        # F66 — the same gate the orchestrator uses. ``ChatGateError`` carries
        # its own HTTP mapping (422 prompt_injection / message_too_long,
        # 503 security_check_unavailable); the message is the gate's own
        # user-facing text, so nothing internal travels with it.
        raise HTTPException(
            status_code=exc.status_code,
            detail={"type": exc.error_type, "message": exc.message},
        )
    except ChatSessionOwnershipError:
        # H1 — another user already owns this client-supplied session id.
        raise HTTPException(
            status_code=403,
            detail="Chat session belongs to another user",
        )
    except Exception:
        # Driver text, DSNs and stack details stay in the log. The client gets
        # a stable 502 and a message it can act on.
        logger.exception("Chat processing failed (session %s)", body.session_id)
        raise HTTPException(status_code=502, detail="LLM processing failed")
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
    jev_api_url: Optional[str] = None
    jev_model: Optional[str] = None
    jev_api_key: Optional[str] = None
    clear_jev_api_key: bool = False


def _masked_jev_config() -> dict[str, Any]:
    """The JEV view: the key is reduced to its first eight characters.

    The full key is never returned — not even in broker mode, where the
    process does not hold one.
    """
    cfg = llm_cfg.get_jev_config()
    key = llm_cfg.get_jev_api_key()  # "" when only the broker can supply it
    source = llm_cfg.jev_key_source()
    # A key shorter than the visible prefix is masked entirely: "first eight
    # characters" must never become the whole secret.
    masked = (key[:8] + "***") if len(key) > 8 else ("***" if key else "")
    return {
        "api_url": cfg["api_url"],
        "model": cfg["model"],
        "has_key": bool(key) or source == "katra-vault",
        "api_key": masked,
        "key_source": source,
    }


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
        "jev": _masked_jev_config(),
    }


@router.get("/chat/llm-config")
async def get_llm_config(
    current_user: User = Depends(require_module_access("admin", "read")),
) -> dict[str, Any]:
    """Current LLM configuration (key masked to its first eight characters).

    SEC-F3 — this is a DEPLOYMENT view, not a book view. The runtime config is
    a process global shared by every request the process serves, and the
    response names the provider, the model and eight characters of the key.
    Declaring it under ``chat`` (read: viewer) asked the wrong question: "may
    this person use the chat" is per-book, "which provider does this
    deployment talk to" is per-process. Owner/admin only.
    """
    return _masked_config()


@router.post("/chat/llm-config")
async def update_llm_config(
    body: LLMConfigUpdate,
    current_user: User = Depends(require_module_access("admin", "write")),
) -> dict[str, Any]:
    """Update the runtime LLM configuration; takes effect immediately.

    SEC-F3 — the same scope correction as the read, plus a WARNING when the
    URL moves: every later LLM call now goes there and the deployment's
    provider key rides along.

    The URL is validated BEFORE it is applied (SSRF): http/https only, no
    credentials in the authority, and no loopback/private/link-local/metadata
    target. ``llm_config.update_config`` enforces the same rule for callers
    that do not come through this route. The JEV (safety model) fields obey
    the same rule and are applied to the live triage config immediately; only
    a URL change is logged, with the actor, never the key.
    """
    previous_url = llm_cfg.get_api_url()
    previous_jev_url = llm_cfg.get_jev_api_url()
    fields = {
        k: v
        for k, v in {
            "api_url": body.api_url,
            "model": body.model,
            "api_key": body.api_key,
        }.items()
        if v
    }
    jev_fields = {
        k: v
        for k, v in {
            "jev_api_url": body.jev_api_url,
            "jev_model": body.jev_model,
            "jev_api_key": body.jev_api_key,
        }.items()
        if isinstance(v, str) and v.strip()
    }
    if fields.get("api_url"):
        try:
            llm_cfg.validate_api_url(fields["api_url"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    if jev_fields.get("jev_api_url"):
        try:
            llm_cfg.validate_api_url(jev_fields["jev_api_url"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    # Apply JEV first: it validates the model before mutating, so a refused
    # model cannot leave the main-LLM fields half-applied by this request.
    if jev_fields or body.clear_jev_api_key:
        try:
            llm_cfg.update_jev_config(
                jev_fields, clear_key=body.clear_jev_api_key
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    try:
        llm_cfg.update_config(fields)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    new_url = llm_cfg.get_api_url()
    if new_url != previous_url:
        logger.warning(
            "LLM api_url changed by user %s: %s -> %s",
            getattr(current_user, "id", None),
            previous_url,
            new_url,
        )
    new_jev_url = llm_cfg.get_jev_api_url()
    if new_jev_url != previous_jev_url:
        logger.warning(
            "JEV api_url changed by user %s: %s -> %s",
            getattr(current_user, "id", None),
            previous_jev_url,
            new_jev_url,
        )
    return {"status": "ok", "config": _masked_config()}
