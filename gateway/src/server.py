"""MCP Gateway Server — SSE transport + JSON-RPC handler for Agentic Accounting.

Exposes all 40+ accounting tools via the Model Context Protocol (MCP)
over Server-Sent Events (SSE) transport on port 3200.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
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
        return jsonrpc_error(request_id, -32601, f"Unknown tool: {tool_name}")

    try:
        result = await proxy_to_api(tool_name, endpoint_info, arguments)
        content_text = json.dumps(result, default=str) if not isinstance(result, str) else result
        return jsonrpc_response(request_id, {
            "content": [{"type": "text", "text": content_text}]
        })
    except Exception as exc:
        return jsonrpc_error(request_id, -32000, f"Tool execution failed: {exc}")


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

    The API requires a JWT on every business route, so the gateway logs in
    with API_AUTH_EMAIL/API_AUTH_PASSWORD (set in compose) and caches the
    token. No credentials configured -> no header (local-trust deployments).
    """
    global _API_TOKEN
    if _API_TOKEN:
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


def _build_path(
    path_template: str,
    arguments: Dict[str, Any],
    param_map: Dict[str, str],
) -> tuple[str, Dict[str, Any]]:
    """Substitute path placeholders before applying param_map names.

    Applying param_map first left a literal ``{vat_period_id}`` in the URL
    (review finding 14). Returns the path and the arguments still unused.
    """
    remaining: Dict[str, Any] = dict(arguments)
    path = path_template
    for key in list(remaining):
        placeholder = f"{{{key}}}"
        if placeholder in path:
            path = path.replace(placeholder, str(remaining.pop(key)))
    for key in list(remaining):
        api_key = param_map.get(key, key)
        placeholder = f"{{{api_key}}}"
        if placeholder in path:
            path = path.replace(placeholder, str(remaining.pop(key)))
    return path, remaining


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

    # Handle special multi-step flows
    if special == "vat_preview":
        return await _handle_vat_preview(arguments)

    # 1) Substitute path placeholders before renaming arguments, then map
    #    the remaining names into the API's vocabulary (review finding 14).
    path, remaining = _build_path(path_template, arguments, param_map)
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
            detail = resp.text[:500]
            raise RuntimeError(f"API returned {resp.status_code}: {detail}")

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
            detail = resp.text[:500]
            raise RuntimeError(f"File import API returned {resp.status_code}: {detail}")

        try:
            return resp.json()
        except Exception:
            return resp.text


async def _handle_vat_preview(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Handle VAT preview: create period + calculate return."""
    start_date = arguments.get("start_date", "")
    end_date = arguments.get("end_date", "")

    if not start_date or not end_date:
        raise RuntimeError("start_date and end_date are required for VAT preview")

    auth = await _api_auth_headers()
    async with httpx.AsyncClient(timeout=60.0) as client:
        # Step 1: Create VAT period
        create_url = f"{API_BASE_URL}/api/v1/vat/periods"
        create_resp = await client.post(create_url, json={
            "start_date": start_date,
            "end_date": end_date,
            "scheme": "standard",
        }, headers=auth)

        if create_resp.status_code >= 400:
            raise RuntimeError(f"Failed to create VAT period: {create_resp.text[:300]}")

        period = create_resp.json()
        period_id = period.get("id")

        if not period_id:
            raise RuntimeError("VAT period created but no ID returned")

        # Step 2: Calculate the return
        calc_url = f"{API_BASE_URL}/api/v1/vat/periods/{period_id}/calculate"
        calc_resp = await client.post(calc_url, headers=auth)

        if calc_resp.status_code >= 400:
            raise RuntimeError(f"Failed to calculate VAT return: {calc_resp.text[:300]}")

        result = calc_resp.json()
        result["period_id"] = period_id
        result["period"] = period
        return result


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

    req = JSONRPCRequest(**body)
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
    except Exception as exc:
        return JSONResponse(
            content=jsonrpc_error(rid, -32603, f"Internal error: {exc}"),
            status_code=200,
        )
