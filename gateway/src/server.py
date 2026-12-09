"""MCP Gateway Server — SSE transport + JSON-RPC handler for Agentic Accounting.

Exposes all 40+ accounting tools via the Model Context Protocol (MCP)
over Server-Sent Events (SSE) transport on port 3200.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, List, Optional, Union

import httpx
import secrets

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from src.tool_registry import get_registry

# ── Configuration ──────────────────────────────────────────────────────────

API_BASE_URL: str = os.environ.get("API_BASE_URL", "http://accounting-api:8000")
MCP_TRANSPORT: str = os.environ.get("MCP_TRANSPORT", "sse")
SERVER_NAME: str = "agentic-accounting-mcp"
SERVER_VERSION: str = "0.1.0"
PROTOCOL_VERSION: str = "0.1.0"

logger = logging.getLogger(__name__)

# ── Lifespan ───────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Startup / shutdown lifecycle."""
    if not MCP_AUTH_TOKEN and not MCP_ALLOW_UNAUTHENTICATED:
        raise RuntimeError(
            "MCP_AUTH_TOKEN is not set, so the gateway would serve every "
            "accounting tool to anyone who can reach the port. Set "
            "MCP_AUTH_TOKEN to a random secret (openssl rand -hex 32), or "
            "set MCP_ALLOW_UNAUTHENTICATED=1 to accept local trust on a "
            "single-user deployment."
        )
    if MCP_ALLOW_UNAUTHENTICATED and not MCP_AUTH_TOKEN:
        print(
            "WARNING: MCP gateway is running WITHOUT authentication "
            "(MCP_ALLOW_UNAUTHENTICATED=1). Anyone who can reach this port "
            "can post entries and read the ledger."
        )
    registry = get_registry()
    print(f"✓ MCP Gateway started — {registry.tool_count} tools loaded")
    print(f"  API backend: {API_BASE_URL}")
    print(f"  Transport: {MCP_TRANSPORT}")
    yield


# ── Application ────────────────────────────────────────────────────────────

app = FastAPI(
    title="Agentic Accounting MCP Gateway",
    description="MCP protocol gateway for Agentic Accounting — exposing 40+ tools via SSE transport",
    version=SERVER_VERSION,
    lifespan=lifespan,
)

_ui_origin = os.getenv("UI_ORIGIN", "http://localhost:3002")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _ui_origin.split(",") if o.strip()],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

MCP_AUTH_TOKEN = os.getenv("MCP_AUTH_TOKEN", "").strip()
# Local trust is a deliberate opt-in, never a fallback: an unconfigured
# gateway refuses to start rather than serving the ledger unauthenticated.
MCP_ALLOW_UNAUTHENTICATED = os.getenv(
    "MCP_ALLOW_UNAUTHENTICATED", ""
).strip().lower() in {"1", "true", "yes", "on"}

#: Per-client scopes: ``name:token:read|write``. When configured, the single
#: ``MCP_AUTH_TOKEN`` is no longer the only identity and a read client cannot
#: call a write tool even if write tools are otherwise enabled.
MCP_CLIENT_TOKENS_ENV = "MCP_CLIENT_TOKENS"
_MCP_SCOPE: ContextVar[str] = ContextVar("mcp_scope", default="")


def _parse_client_tokens(raw: str) -> Dict[str, str]:
    """Map token -> scope, refusing malformed or duplicate entries."""
    tokens: Dict[str, str] = {}
    for entry in (item.strip() for item in raw.split(",")):
        if not entry:
            continue
        parts = entry.split(":", 2)
        if len(parts) != 3 or parts[2] not in {"read", "write", "owner"}:
            raise RuntimeError(
                f"{MCP_CLIENT_TOKENS_ENV} entry {entry!r} must be "
                "name:token:read|write|owner"
            )
        _name, token, scope = parts
        if not token or token in tokens:
            raise RuntimeError(
                f"{MCP_CLIENT_TOKENS_ENV} has an empty or duplicate token"
            )
        tokens[token] = scope
    return tokens


MCP_CLIENT_TOKENS = _parse_client_tokens(
    os.getenv(MCP_CLIENT_TOKENS_ENV, "")
)


def auth_mode() -> str:
    """What the gateway will do with client credentials (reported by /health)."""
    if MCP_AUTH_TOKEN:
        return "token"
    if MCP_ALLOW_UNAUTHENTICATED:
        return "local-trust"
    return "unconfigured"


def _check_auth(authorization: Optional[str]) -> None:
    """Authenticate the MCP client (review finding 11).

    Fail closed: no token and no explicit ``MCP_ALLOW_UNAUTHENTICATED=1``
    means the request is refused, so a forgotten secret cannot silently turn
    the gateway into an open proxy for postings and ledger reads.
    """
    if MCP_CLIENT_TOKENS:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="unauthorized")
        presented = authorization[7:].strip()
        for token, scope in MCP_CLIENT_TOKENS.items():
            if secrets.compare_digest(presented, token):
                _MCP_SCOPE.set(scope)
                return
        raise HTTPException(status_code=401, detail="unauthorized")
    if not MCP_AUTH_TOKEN:
        if MCP_ALLOW_UNAUTHENTICATED:
            return
        raise HTTPException(
            status_code=503,
            detail=(
                "MCP gateway is not configured: set MCP_AUTH_TOKEN "
                "(or MCP_ALLOW_UNAUTHENTICATED=1 for local trust)"
            ),
        )
    expected = f"Bearer {MCP_AUTH_TOKEN}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="unauthorized")


#: Write tools are a deliberate opt-in. A single shared MCP token previously
#: carried the full capability set of the gateway's service account, so a
#: read-only client could post journals. The default is now read-only;
#: ``MCP_ALLOW_WRITES=1`` restores the old surface, and ``MCP_WRITE_TOOLS``
#: can name an explicit subset without opening everything.
MCP_ALLOW_WRITES = os.getenv("MCP_ALLOW_WRITES", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
MCP_WRITE_TOOLS = {
    item.strip()
    for item in os.getenv("MCP_WRITE_TOOLS", "").split(",")
    if item.strip()
}
#: The explicit read-only tool allow-list (review finding aed27f32).
#:
#: Authorisation must not be derived from a name suffix: ``.run`` and
#: ``.preview`` are plausible names for mutating tools (``vat.preview_return``
#: calculates AND STORES a return, and a future ``recon.run`` would post),
#: while ``report.run`` is genuinely read-only. The set is the intersection of
#: this gateway's registry with the API's authoritative ``_READ_ONLY_TOOLS``
#: in ``api/src/services/tool_executor.py`` — the component that actually
#: executes the tool. Every name outside it is a write, including a name the
#: gateway has never seen, so a new registry entry is refused for a read-scope
#: client rather than silently allowed.
_READ_ONLY_TOOLS = frozenset(
    {
        "coa.list",
        "coa.detail",
        "gl.list_transactions",
        "gl.transaction_detail",
        "contact.list",
        "contact.detail",
        "bank.list_accounts",
        "bank.transactions",
        "recon.status",
        "recon.report",
        "invoice.list",
        "invoice.overdue",
        "vat.transaction_detail",
        "vat.audit_trail",
        "report.run",
        "report.list",
        "report.trial_balance",
        "migration.capabilities",
        "migration.validate",
        "migration.verify",
    }
)

#: Tools that mutate. Kept explicit for auditability and for the error message;
#: unlisted names are writes too (fail closed).
_WRITE_TOOLS = frozenset(
    {
        "business.set_profile",
        "coa.add_account",
        "coa.edit_account",
        "coa.set_vat_rate",
        "coa.load_template",
        "gl.record_expense",
        "gl.record_income",
        "gl.record_transfer",
        "gl.journal_entry",
        "gl.undo_transaction",
        "contact.create",
        "contact.edit",
        "contact.archive",
        "bank.import_csv",
        "bank.import_ofx",
        "bank.add_account",
        "bank.categorize",
        "recon.start",
        "recon.match",
        "recon.create_and_match",
        "invoice.create",
        "invoice.send",
        "invoice.mark_paid",
        "invoice.credit_note",
        # Calculating a return stores it, whatever the name suggests.
        "vat.preview_return",
        "vat.adjustment",
        "report.schedule",
        "migration.stage_bundle",
        "migration.approve",
        "migration.commit",
        "migration.rollback",
        # Settling an opening item posts a receipt/payment journal.
        "migration.settle_opening_item",
    }
)


def tool_requires_write(tool_name: str) -> bool:
    """Whether a tool can mutate the ledger or master data.

    Only the explicit read-only allow-list is exempt. Anything else — an
    explicitly mutating tool or a name nobody classified — is a write, so the
    read-only posture fails closed. Never derive this from the tool's name.
    """
    if tool_name in _READ_ONLY_TOOLS:
        return False
    if tool_name in _WRITE_TOOLS:
        return True
    # Not classified anywhere: treat it as a write (fail closed).
    return True


def tool_is_enabled(tool_name: str, scope: str = "") -> bool:
    if not tool_requires_write(tool_name):
        return True
    if scope in {"write", "owner"}:
        return True
    if scope == "read":
        return False
    return MCP_ALLOW_WRITES or tool_name in MCP_WRITE_TOOLS


# ── Models ─────────────────────────────────────────────────────────────────


class JSONRPCRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: Optional[Union[int, str]] = None
    method: str
    params: Optional[Dict[str, Any]] = None


# ── Resources ──────────────────────────────────────────────────────────────

COA_TEMPLATES: List[str] = [
    "uk_sole_trader_no_vat",
    "uk_sole_trader_vat",
    "uk_limited_company_no_vat",
    "uk_limited_company_vat",
    "uk_partnership_no_vat",
    "uk_partnership_vat",
    "micro_entity_simplified",
    "property_landlord_vat",
]

BANK_TEMPLATES: List[str] = [
    "barclays",
    "hsbc",
    "lloyds",
    "natwest",
    "monzo",
    "starling",
    "revolut",
]


def build_resources() -> List[Dict[str, Any]]:
    """Build the static resources list for MCP resources/list."""
    resources: List[Dict[str, Any]] = []

    for tmpl in COA_TEMPLATES:
        resources.append({
            "uri": f"coa://templates/{tmpl}",
            "name": f"COA Template: {tmpl}",
            "description": f"Chart of Accounts template: {tmpl.replace('_', ' ').title()}",
            "mimeType": "application/json",
        })

    for tmpl in BANK_TEMPLATES:
        resources.append({
            "uri": f"bank://templates/{tmpl}",
            "name": f"Bank Template: {tmpl}",
            "description": f"Bank statement import template for {tmpl.title()}",
            "mimeType": "application/json",
        })

    return resources


# ── MCP JSON-RPC Handler ──────────────────────────────────────────────────


def jsonrpc_response(id: Optional[Union[int, str]], result: Any) -> Dict[str, Any]:
    """Build a JSON-RPC 2.0 success response."""
    return {"jsonrpc": "2.0", "id": id, "result": result}


def jsonrpc_error(
    id: Optional[Union[int, str]],
    code: int,
    message: str,
    data: Any = None,
) -> Dict[str, Any]:
    """Build a JSON-RPC 2.0 error response."""
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id, "error": err}


async def handle_initialize(
    request_id: Optional[Union[int, str]],
    params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Handle MCP initialize request."""
    return jsonrpc_response(request_id, {
        "protocolVersion": PROTOCOL_VERSION,
        "serverInfo": {
            "name": SERVER_NAME,
            "version": SERVER_VERSION,
        },
        "capabilities": {
            "tools": {},
            "resources": {},
        },
    })


async def handle_tools_list(
    request_id: Optional[Union[int, str]],
    params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Handle MCP tools/list."""
    registry = get_registry()
    tools = registry.list_tools()
    return jsonrpc_response(request_id, {"tools": tools})


async def handle_tools_call(
    request_id: Optional[Union[int, str]],
    params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Handle MCP tools/call — proxy to accounting API."""
    if not params:
        return jsonrpc_error(request_id, -32602, "Missing params")

    tool_name = params.get("name", "")
    arguments = params.get("arguments", {}) or {}

    if not tool_name:
        return jsonrpc_error(request_id, -32602, "Missing tool name")

    registry = get_registry()
    endpoint_info = registry.get_endpoint(tool_name)

    if not endpoint_info:
        # Unknown names are denied here, before the write/read gate: they are
        # never forwarded to the API, whatever scope the caller holds.
        return jsonrpc_error(request_id, -32601, f"Unknown tool: {tool_name}")

    if not tool_is_enabled(tool_name, _MCP_SCOPE.get()):
        return jsonrpc_error(
            request_id,
            -32003,
            (
                f"Tool {tool_name!r} can modify the ledger, but this gateway "
                "is read-only. Set MCP_ALLOW_WRITES=1 (or name the tool in "
                "MCP_WRITE_TOOLS) to enable write tools."
            ),
        )

    try:
        result = await proxy_to_api(tool_name, endpoint_info, arguments)
        content_text = json.dumps(result, default=str) if not isinstance(result, str) else result
        payload: Dict[str, Any] = {
            "content": [{"type": "text", "text": content_text}]
        }
        # A tool-level refusal (missing counterparty, an unbalanced journal)
        # is an answer with a reason, not a transport failure. MCP clients
        # still need to see that the call did not succeed.
        if isinstance(result, dict) and result.get("success") is False:
            payload["isError"] = True
        return jsonrpc_response(request_id, payload)
    except Exception as exc:
        logger.exception("Tool %s execution failed", tool_name)
        # The exception can contain an upstream URL, a token-bearing header
        # or a database message. Log it; return only a stable refusal.
        return jsonrpc_error(request_id, -32000, "Tool execution failed")


async def handle_resources_list(
    request_id: Optional[Union[int, str]],
    params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Handle MCP resources/list."""
    resources = build_resources()
    return jsonrpc_response(request_id, {"resources": resources})


async def handle_resources_read(
    request_id: Optional[Union[int, str]],
    params: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Handle MCP resources/read."""
    if not params or "uri" not in params:
        return jsonrpc_error(request_id, -32602, "Missing uri parameter")

    uri: str = params["uri"]
    resource_text = f"Resource: {uri}\n\nThis resource is available through the accounting API."

    return jsonrpc_response(request_id, {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": resource_text,
            }
        ]
    })


# ── API Proxy ──────────────────────────────────────────────────────────────


_API_TOKEN: str | None = None


async def _api_auth_headers() -> Dict[str, str]:
    """Service credential for the accounting API.

    The API requires a JWT on every business route. Prefer a pre-minted
    service token (``API_TOKEN``) — the gateway is a long-running service and
    the owner's password is not stored where it could read it. Otherwise log
    in with ``API_AUTH_EMAIL``/``API_AUTH_PASSWORD`` and cache the result.
    No credentials configured -> no header (local-trust deployments).
    """
    global _API_TOKEN
    if _API_TOKEN:
        return {"Authorization": f"Bearer {_API_TOKEN}"}
    static = os.getenv("API_TOKEN", "").strip()
    if static:
        _API_TOKEN = static
        return {"Authorization": f"Bearer {_API_TOKEN}"}
    email = os.getenv("API_AUTH_EMAIL", "")
    password = os.getenv("API_AUTH_PASSWORD", "")
    if not email or not password:
        return {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{API_BASE_URL}/api/v1/auth/login",
                json={"email": email, "password": password},
            )
        if resp.status_code == 200:
            _API_TOKEN = resp.json().get("access_token")
    except (httpx.HTTPError, ValueError):
        return {}
    return {"Authorization": f"Bearer {_API_TOKEN}"} if _API_TOKEN else {}


async def proxy_to_api(
    tool_name: str,
    endpoint_info: Dict[str, Any],
    arguments: Dict[str, Any],
) -> Any:
    """Proxy a tool call to the accounting API."""
    method = endpoint_info["method"]
    path_template = endpoint_info["path"]
    param_map = endpoint_info.get("param_map", {})
    query_params = endpoint_info.get("query_params", [])
    body_as = endpoint_info.get("body_as", {})
    special = endpoint_info.get("special")

    # Handle special flows. The executor path is the normal one: the API
    # owns the tool semantics and the gateway must not re-describe them.
    if special == "tool_executor":
        return await _execute_tool(tool_name, arguments)

    # 1) Substitute path placeholders before renaming arguments, then map
    #    the remaining names into the API's vocabulary (review finding 14).
    path = path_template
    remaining = dict(arguments)
    mapped_args: Dict[str, Any] = {
        param_map.get(k, k): v for k, v in remaining.items()
    }

    # 3) Split into query params and body. Query params apply to every
    #    method: bank imports carry a required account_id in the query even
    #    though they POST (review finding 14).
    query_dict: Dict[str, str] = {}
    body: Dict[str, Any] = {}

    for k, v in mapped_args.items():
        if k in query_params:
            if v is not None:
                query_dict[k] = str(v)
        else:
            body[k] = v

    # Build body for body_as mappings
    if body_as:
        body = {}
        for api_key, tool_key in body_as.items():
            if tool_key in mapped_args:
                body[api_key] = mapped_args[tool_key]

    url = f"{API_BASE_URL}{path}"
    auth = await _api_auth_headers()

    async with httpx.AsyncClient(timeout=30.0) as client:
        if method == "GET":
            resp = await client.get(url, params=query_dict if query_dict else None, headers=auth)
        elif method == "POST":
            resp = await client.post(url, json=body if body else None, params=query_dict if query_dict else None, headers=auth)
        elif method == "PATCH":
            resp = await client.patch(url, json=body if body else None, headers=auth)
        elif method == "PUT":
            resp = await client.put(url, json=body if body else None, headers=auth)
        elif method == "POST_FILE":
            return await _proxy_file_upload(url, mapped_args, query_dict, arguments)
        else:
            resp = await client.post(url, json=body if body else None, params=query_dict if query_dict else None)

        if resp.status_code >= 400:
            # The body can echo an upstream token, URL or record; log the
            # status only and return a stable refusal to the MCP client.
            logger.warning(
                "API tool call failed with HTTP %s", resp.status_code
            )
            raise RuntimeError(f"API returned HTTP {resp.status_code}")

        try:
            return resp.json()
        except Exception:
            return resp.text


async def _proxy_file_upload(
    url: str,
    mapped_args: Dict[str, Any],
    query_dict: Dict[str, str],
    original_args: Dict[str, Any],
) -> Any:
    """Handle file upload proxy."""
    file_path = original_args.get("file_path", "")
    if not file_path:
        raise RuntimeError("file_path is required for file import tools")

    # Confine reads to the import directory: the gateway must not become an
    # arbitrary local-file reader (review finding 11).
    import_root = os.path.realpath(os.getenv("IMPORT_DIR", "/app/imports"))
    resolved = os.path.realpath(file_path)
    if os.path.commonpath([import_root, resolved]) != import_root:
        raise RuntimeError(
            f"file_path must be inside {import_root}; refused"
        )

    try:
        with open(resolved, "rb") as f:
            file_content = f.read()
    except FileNotFoundError:
        raise RuntimeError(f"File not found: {file_path}")

    filename = os.path.basename(file_path)

    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            url,
            params=query_dict if query_dict else None,
            files={"file": (filename, file_content)},
            headers=await _api_auth_headers(),
        )

        if resp.status_code >= 400:
            logger.warning(
                "File import failed with HTTP %s", resp.status_code
            )
            raise RuntimeError(
                f"File import API returned HTTP {resp.status_code}"
            )

        try:
            return resp.json()
        except Exception:
            return resp.text


async def _execute_tool(tool_name: str, arguments: Dict[str, Any]) -> Any:
    """Run one tool through the API's ToolExecutor.

    The API route is the single implementation of the tool semantics (chat
    and MCP both call it), and it applies the same approval gate: the gateway
    authenticates as its own user, so a money tool is decided as that user.
    """
    url = f"{API_BASE_URL}{get_registry().EXECUTOR_PATH}"
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            url,
            json={"tool": tool_name, "arguments": arguments},
            headers=await _api_auth_headers(),
        )
    if resp.status_code >= 400:
        logger.warning("API tool call failed with HTTP %s", resp.status_code)
        raise RuntimeError(f"API returned HTTP {resp.status_code}")
    try:
        return resp.json()
    except Exception:
        return resp.text


# ── Route Handlers ─────────────────────────────────────────────────────────


@app.get("/")
async def root() -> Dict[str, Any]:
    """Root endpoint — return service information."""
    registry = get_registry()
    return {
        "service": "Agentic Accounting MCP Gateway",
        "version": SERVER_VERSION,
        "protocol": "MCP (Model Context Protocol)",
        "transport": MCP_TRANSPORT,
        "endpoints": {
            "sse": "/sse",
            "message": "/message",
            "health": "/health",
        },
        "tools_count": registry.tool_count,
        "api_backend": API_BASE_URL,
        "docs": "/docs",
    }


async def _probe_backend(timeout: float = 2.0) -> tuple[bool, Optional[int], Optional[str]]:
    """Is the accounting API actually answering?

    Short timeout on purpose: a hung backend must not hang the gateway's
    own health check.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{API_BASE_URL}/health")
    except Exception as exc:  # noqa: BLE001 — reported, not raised
        return False, None, str(exc)[:200]
    return resp.status_code == 200, resp.status_code, None


@app.get("/health")
async def health(response: Response) -> Dict[str, Any]:
    """Liveness AND backend reachability (review finding 31).

    A gateway that answers ``ok`` while its backend is unreachable lies to
    every supervisor that trusts it — the compose healthcheck, a systemd
    watchdog, and the operator reading it. The response is 503 with
    ``status: degraded`` when the API cannot be reached, and names the
    backend it probed either way.
    """
    ok, backend_status, error = await _probe_backend()
    if not ok:
        response.status_code = 503
        return {
            "status": "degraded",
            "backend": API_BASE_URL,
            "backend_status": backend_status,
            "error": error,
            "auth": auth_mode(),
        }
    return {
        "status": "ok",
        "backend": API_BASE_URL,
        "backend_status": backend_status,
        "auth": auth_mode(),
    }


@app.get("/sse")
async def sse_endpoint(request: Request) -> StreamingResponse:
    """SSE endpoint — persistent connection for MCP notifications.

    Uses Starlette's native StreamingResponse instead of sse-starlette
    to avoid EventSourceResponse background-task issues with ASGI test
    transports.  The wire protocol is identical — standard
    ``text/event-stream`` with ``event:`` / ``data:`` fields.
    """
    _check_auth(request.headers.get("authorization"))

    async def event_stream() -> AsyncGenerator[str, None]:
        import asyncio

        # 1) Tell the client where to POST JSON-RPC messages
        yield _sse_event("endpoint", json.dumps({"uri": "/message"}))

        # 2) Server metadata
        registry = get_registry()
        yield _sse_event(
            "server_info",
            json.dumps({
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
                "tools": registry.tool_count,
                "connected_at": datetime.now(timezone.utc).isoformat(),
            }),
        )

        # 3) Keep-alive heartbeats every 30 s
        while True:
            try:
                if await request.is_disconnected():
                    break
                yield _sse_event(
                    "heartbeat",
                    json.dumps({"timestamp": datetime.now(timezone.utc).isoformat()}),
                )
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                break
            except Exception:
                break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse_event(event: str, data: str) -> str:
    """Format a single SSE event as a wire-format string."""
    return f"event: {event}\ndata: {data}\n\n"


@app.post("/message")
async def message_handler(request: Request) -> JSONResponse:
    """MCP JSON-RPC message handler."""
    try:
        _check_auth(request.headers.get("authorization"))
    except HTTPException as exc:
        return JSONResponse(
            content=jsonrpc_error(None, -32001, str(exc.detail)),
            status_code=exc.status_code,
        )
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            content=jsonrpc_error(None, -32700, "Parse error"),
            status_code=400,
        )

    try:
        req = JSONRPCRequest(**body)
    except Exception:
        # A body whose shape does not match the request model is the client's
        # error, not an internal failure: answer with the stable JSON-RPC
        # refusal rather than letting FastAPI surface validator internals.
        return JSONResponse(
            content=jsonrpc_error(None, -32600, "Invalid Request"),
            status_code=200,
        )

    method = req.method
    rid = req.id
    params = req.params

    handlers: Dict[str, Any] = {
        "initialize": handle_initialize,
        "tools/list": handle_tools_list,
        "tools/call": handle_tools_call,
        "resources/list": handle_resources_list,
        "resources/read": handle_resources_read,
    }

    handler = handlers.get(method)
    if handler is None:
        return JSONResponse(
            content=jsonrpc_error(rid, -32601, f"Method not found: {method}"),
            status_code=200,
        )

    try:
        result = await handler(rid, params)
        return JSONResponse(content=result, status_code=200)
    except Exception:
        # Handler inputs are untrusted. The exception text can contain an
        # upstream URL, a token-bearing header or a database message — the
        # same reason handle_tools_call and proxy_to_api return only stable
        # refusals. Log it here, never in the JSON-RPC error (CWE-200).
        logger.exception("JSON-RPC method %r failed", method)
        return JSONResponse(
            content=jsonrpc_error(rid, -32603, "Internal error"),
            status_code=200,
        )
