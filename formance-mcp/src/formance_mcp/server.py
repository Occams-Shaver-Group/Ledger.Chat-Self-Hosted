"""MCP server exposing the Formance Ledger HTTP API as tools.

Built on the official ``mcp`` SDK (``MCPServer``, the v2 successor of
FastMCP).  Self-contained: only this package's own ``client.py`` talks to
Formance.
"""

from __future__ import annotations

import functools
import json
import os
import re
import secrets
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Optional, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from . import __version__
from .client import (
    ACCOUNT_ADDRESS_PATTERN,
    ASSET_PATTERN,
    FormanceClient,
    FormanceError,
    is_account_address,
    is_asset,
)

__all__ = [
    "AMOUNT_RE",
    "BearerAuthMiddleware",
    "FormanceToolError",
    "MCP_AUTH_TOKEN_ENV",
    "MCP_AUTH_TOKENS_ENV",
    "SCOPE_ORDER",
    "auth_token",
    "build_http_app",
    "client_tokens",
    "create_server",
    "current_client_scope",
    "get_client",
    "get_transport",
    "host_is_loopback",
    "main",
    "mcp",
    "parse_client_tokens",
    "require_auth_for_http",
]

AMOUNT_PATTERN = r"^\d+(\.\d{1,2})?$"
AMOUNT_RE = re.compile(AMOUNT_PATTERN)

SUPPORTED_TRANSPORTS = ("stdio", "streamable-http")

#: What a client token may do, least privilege to most.  ``read`` covers the
#: getters, ``write`` adds posting/ledger creation, and ``owner`` is the only
#: scope that may execute raw Numscript (``run_script``), which cannot be
#: validated as postings are.
SCOPE_ORDER = {"read": 0, "write": 1, "owner": 2}

#: The authenticated client's scope for the current request.  Unset means the
#: call did not arrive through the HTTP transport (stdio or an in-process
#: caller) — the operator's own process, the same trust boundary as the CLI.
#: It is NEVER set to a permissive value by default; the bearer middleware
#: sets it from the token registry.
_client_scope: ContextVar[Optional[str]] = ContextVar(
    "formance_mcp_client_scope", default=None
)

_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


def current_client_scope() -> Optional[str]:
    """The scope of the HTTP caller, or None for a local/in-process call."""
    return _client_scope.get()


def _require_scope(required: str) -> None:
    """Refuse a mutating tool when the HTTP client's token is too weak.

    A local caller (stdio, or code importing this module) has no scope and is
    trusted exactly as before; the gate exists for the network transport,
    where a token minted for reporting must not be able to move money.
    """
    scope = _client_scope.get()
    if scope is None:
        return
    if SCOPE_ORDER.get(scope, -1) < SCOPE_ORDER[required]:
        raise FormanceToolError(
            f"this client token has {scope!r} scope; {required!r} is required "
            "for this tool"
        )


#: Minimum scope per tool.  A tool that is absent is readable by any
#: authenticated client.  ``run_script`` is owner-only because raw Numscript
#: has no posting boundary to validate.
TOOL_SCOPES: dict[str, str] = {
    "create_transaction": "write",
    "create_ledger": "write",
    "run_script": "owner",
}

#: A tools/call request is small JSON.  Buffering further than this is refused
#: rather than passed to the transport without an authorization check.
AUTHZ_BODY_MAX = 1024 * 1024


def _tool_scope(name: Any) -> str:
    return TOOL_SCOPES.get(str(name or ""), "read")


def _authorize_payload(payload: Any, scope: str) -> Optional[str]:
    """The first tool this payload names that ``scope`` may not call, or None.

    Works on one JSON-RPC message or a batch.  Only ``tools/call`` is
    inspected: initialize/list/get traffic carries no capability.
    """
    items = payload if isinstance(payload, list) else [payload]
    for item in items:
        if not isinstance(item, dict) or item.get("method") != "tools/call":
            continue
        params = item.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        required = _tool_scope(name)
        if SCOPE_ORDER.get(scope, -1) < SCOPE_ORDER[required]:
            return str(name or "<unnamed>")
    return None


class FormanceToolError(MCPToolError):
    """Structured tool error carrying the upstream Formance status and body.

    Raising this from a tool surfaces as ``isError: true`` on the wire with
    the full message (status + body) in the result content.
    """

    def __init__(
        self, message: str, *, status: Optional[int] = None, body: Any = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def _map_errors(fn: _F) -> _F:
    """Convert FormanceError into a structured FormanceToolError."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except FormanceToolError:
            raise
        except FormanceError as exc:
            raise FormanceToolError(
                str(exc), status=exc.status, body=exc.body
            ) from exc

    return wrapper  # type: ignore[return-value]


_client: Optional[FormanceClient] = None


def get_client() -> FormanceClient:
    """Return the process-wide Formance client, created lazily from env config."""
    global _client
    if _client is None:
        _client = FormanceClient()
    return _client


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validate_amount(amount: Any, where: str) -> None:
    if not isinstance(amount, str):
        raise FormanceToolError(
            f"{where}: amount must be a decimal string matching "
            f"{AMOUNT_PATTERN}; got {type(amount).__name__} — never pass floats"
        )
    if not AMOUNT_RE.fullmatch(amount):
        raise FormanceToolError(
            f"{where}: invalid amount {amount!r}; amounts must be decimal "
            f"strings matching {AMOUNT_PATTERN} (at most 2 decimal places)"
        )


def _validate_postings(postings: Any) -> None:
    if not isinstance(postings, list) or not postings:
        raise FormanceToolError("postings must be a non-empty list of posting objects")
    for index, posting in enumerate(postings):
        where = f"postings[{index}]"
        if not isinstance(posting, dict):
            raise FormanceToolError(
                f"{where}: must be an object with 'source', 'destination', "
                "'amount' and 'asset'"
            )
        for field in ("source", "destination", "asset"):
            if posting.get(field) is None:
                raise FormanceToolError(f"{where}: missing required field {field!r}")
        # H7 — presence is not safety: the client interpolates these values
        # into Numscript, so a bracket, ``@``, quote or newline would let the
        # caller append statements.  Refuse them at the tool boundary too.
        if not is_account_address(posting.get("source")):
            raise FormanceToolError(
                f"{where}.source: invalid account address "
                f"{posting.get('source')!r}; expected {ACCOUNT_ADDRESS_PATTERN}"
            )
        if not is_account_address(posting.get("destination")):
            raise FormanceToolError(
                f"{where}.destination: invalid account address "
                f"{posting.get('destination')!r}; expected {ACCOUNT_ADDRESS_PATTERN}"
            )
        if not is_asset(posting.get("asset")):
            raise FormanceToolError(
                f"{where}.asset: invalid asset {posting.get('asset')!r}; "
                f"expected {ASSET_PATTERN}"
            )
        _validate_amount(posting.get("amount"), f"{where}.amount")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@_map_errors
async def health() -> dict[str, Any]:
    """Check Formance ledger health.

    Fetches Formance ``_info`` and reports service status plus version.
    """
    info = await get_client().info()
    version = info.get("version") if isinstance(info, dict) else None
    return {"status": "ok", "version": version, "info": info}


@_map_errors
async def create_transaction(
    ledger: str,
    postings: list[dict[str, Any]],
    reference: Optional[str] = None,
    timestamp: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
) -> dict[str, Any]:
    """Create and commit a transaction in a ledger.

    ``postings`` is a list of objects, each with ``source``, ``destination``,
    ``amount`` (a DECIMAL STRING like "12.34" — floats are rejected) and
    ``asset``.  Amounts are converted to minor-unit integers exactly and the
    transaction is submitted as Numscript (one ``send`` per posting, every
    source allowed to overdraw).  When ``idempotency_key`` is provided it is
    sent as the ``Idempotency-Key`` header.  Returns ``{"txid": N}`` from the
    real response envelope.

    An HTTP client's token needs ``write`` scope; a ``read`` token is refused.
    """
    _require_scope("write")
    _validate_postings(postings)
    return await get_client().create_transaction(
        ledger,
        postings,
        reference=reference,
        timestamp=timestamp,
        metadata=metadata,
        idempotency_key=idempotency_key,
    )


@_map_errors
async def get_transaction(ledger: str, txid: int | str) -> dict[str, Any]:
    """Fetch a single committed transaction by numeric id."""
    return await get_client().get_transaction(ledger, txid)


@_map_errors
async def list_transactions(
    ledger: str, page_size: int = 100, after: Optional[str] = None
) -> dict[str, Any]:
    """List transactions in a ledger, following cursor pagination to the end.

    Returns ``{"data": [...], "cursor": {"hasMore": false, "next": null}}``
    after exhausting every page; each transaction carries major-unit decimal
    string amounts.  Pass ``after`` to resume from an opaque cursor.
    """
    return await get_client().list_transactions_all(
        ledger, page_size=page_size, after=after
    )


@_map_errors
async def get_balances(
    ledger: str, address: Optional[str] = None
) -> dict[str, Any]:
    """Get account balances for a ledger, optionally filtered by ``address``.

    Returns ``{"data": [{"address": ..., "balances": {asset: major-str}}]}``
    with decimal-string amounts — no lossy merging.
    """
    return await get_client().get_balances(ledger, address=address)


@_map_errors
async def create_ledger(ledger: str) -> dict[str, Any]:
    """Create a Formance v2 ledger (POST /v2/{ledger}).

    Idempotent: 200/201/204 (created) and 400 LEDGER_ALREADY_EXISTS / 409
    (duplicate) all report ``created: true``.  Other 4xx/5xx and connection
    failures surface as structured tool errors.

    An HTTP client's token needs ``write`` scope.
    """
    _require_scope("write")
    created = await get_client().create_ledger(ledger)
    return {"ledger": ledger, "created": created}


@_map_errors
async def list_ledgers() -> dict[str, Any]:
    """List the ledgers known to the Formance instance.

    Reads GET /_info and tolerates GET / with a JSON listing when available.
    Returns ``{"info": ..., "ledgers": [...]}``.
    """
    return await get_client().list_ledgers()


@_map_errors
async def run_script(ledger: str, plain: str) -> dict[str, Any]:
    """Execute Numscript against a ledger: POST /{ledger}/script with body {plain}.

    Returns Formance's script result, or a structured tool error when the
    script fails.

    Raw Numscript bypasses the posting validation ``create_transaction``
    applies (there is no account/asset boundary to check in arbitrary
    script), so this tool is OWNER-ONLY: an HTTP client's token must have
    ``owner`` scope.  The single legacy token is minted as ``write`` and can
    therefore not reach it; a deployment that wants the tool must configure
    an owner token in ``MCP_AUTH_TOKENS``.
    """
    _require_scope("owner")
    return await get_client().run_script(ledger, plain)


# ---------------------------------------------------------------------------
# Server assembly and entrypoint
# ---------------------------------------------------------------------------


def _register_tools(server: MCPServer) -> None:
    server.tool()(health)
    server.tool()(create_transaction)
    server.tool()(get_transaction)
    server.tool()(list_transactions)
    server.tool()(get_balances)
    server.tool()(create_ledger)
    server.tool()(list_ledgers)
    server.tool()(run_script)


def create_server() -> MCPServer:
    """Build a fresh MCPServer with all Formance tools registered."""
    server = MCPServer(
        name="formance-ledger",
        title="Formance Ledger MCP",
        description="MCP server in front of the Formance Ledger HTTP API",
        version=__version__,
    )
    _register_tools(server)
    return server


mcp = create_server()


def get_transport() -> str:
    return os.getenv("MCP_TRANSPORT", "stdio").strip().lower()


# ---------------------------------------------------------------------------
# Inbound authentication for the HTTP transport (M15)
# ---------------------------------------------------------------------------

#: The bearer token a client must present on the streamable-http transport.
#: ``FORMANCE_AUTH_TOKEN`` is deliberately NOT reused: it authenticates this
#: server TO Formance and says nothing about who may call the server.
MCP_AUTH_TOKEN_ENV = "MCP_AUTH_TOKEN"

#: Optional per-client registry: comma-separated ``name:token:scope`` entries
#: (scopes ``read`` / ``write`` / ``owner``).  When set it REPLACES the single
#: legacy token, so one deployment can hand a reporting client a ``read``
#: token while the fixer gets ``write``.  Tokens must not contain ``:``.
MCP_AUTH_TOKENS_ENV = "MCP_AUTH_TOKENS"

#: Hosts that are reachable only from the same machine.  A non-loopback bind
#: exposes the mutation tools (create_transaction/create_ledger/run_script) to
#: every peer that can route to the container, so it requires a token.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def auth_token() -> str:
    """The legacy single bearer token, or ``""`` when unset."""
    return (os.getenv(MCP_AUTH_TOKEN_ENV) or "").strip()


def parse_client_tokens(raw: str) -> dict[str, str]:
    """Parse ``name:token:scope`` entries into ``{token: scope}``.

    A malformed registry is a startup error, not a silently empty one: a typo
    in a scope must not accidentally grant (or quietly remove) access.
    """
    tokens: dict[str, str] = {}
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) != 3:
            raise SystemExit(
                f"{MCP_AUTH_TOKENS_ENV} entry {entry!r} is malformed; expected "
                "name:token:scope"
            )
        name, token, scope = (part.strip() for part in parts)
        scope = scope.lower()
        if not name or not token:
            raise SystemExit(
                f"{MCP_AUTH_TOKENS_ENV} entry {entry!r} needs a name and a token"
            )
        if scope not in SCOPE_ORDER:
            raise SystemExit(
                f"{MCP_AUTH_TOKENS_ENV} entry {entry!r} has unknown scope "
                f"{scope!r}; expected one of {sorted(SCOPE_ORDER)}"
            )
        if token in tokens and tokens[token] != scope:
            raise SystemExit(
                f"{MCP_AUTH_TOKENS_ENV} gives the same token two scopes"
            )
        tokens[token] = scope
    return tokens


def client_tokens() -> dict[str, str]:
    """The accepted ``{token: scope}`` registry for this process.

    ``MCP_AUTH_TOKENS`` wins when present.  Otherwise the single legacy
    ``MCP_AUTH_TOKEN`` is accepted with ``write`` scope — never ``owner``, so
    the one all-powerful token cannot execute raw Numscript.
    """
    raw = (os.getenv(MCP_AUTH_TOKENS_ENV) or "").strip()
    if raw:
        return parse_client_tokens(raw)
    legacy = auth_token()
    return {legacy: "write"} if legacy else {}


def host_is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


def require_auth_for_http(host: str) -> None:
    """Refuse to expose the HTTP transport without authentication.

    The shipped image defaults to ``MCP_HOST=127.0.0.1``.  A deployment that
    overrides the bind to a non-loopback host without a token would publish
    ledger mutation to anyone who can reach the port.  Refusing at startup is
    the fail-closed choice — a deployment that wants the bind must configure
    a token (``MCP_AUTH_TOKENS`` or the legacy ``MCP_AUTH_TOKEN``).
    """
    if client_tokens() or host_is_loopback(host):
        return
    raise SystemExit(
        f"refusing to serve MCP streamable-http on non-loopback host {host!r} "
        f"without authentication: set {MCP_AUTH_TOKENS_ENV} (or "
        f"{MCP_AUTH_TOKEN_ENV}) or bind MCP_HOST=127.0.0.1"
    )


class BearerAuthMiddleware:
    """Minimal ASGI bearer check around the MCP streamable-http app.

    Two layers, because a tool call may run in a task the ASGI request did not
    create (where a contextvar set here would not be visible):

    * the bearer token is matched against the registry and its scope is put in
      a contextvar the tool functions read; and
    * a POST body is inspected before it reaches the transport.  A
      ``tools/call`` naming a tool above the token's scope is refused with 403
      here, so the capability check does not depend on context propagation.

    Only HTTP requests are checked; the lifespan scope passes through so the
    session manager still starts.  Token comparisons are constant-time (every
    candidate is compared, so a token's position is not observable).
    """

    def __init__(
        self,
        app: Any,
        *,
        token: Optional[str] = None,
        tokens: Optional[dict[str, str]] = None,
    ) -> None:
        self.app = app
        if tokens is not None:
            self.tokens = dict(tokens)
        else:
            # Backwards-compatible construction: the one token is ``write``,
            # never ``owner`` (raw Numscript needs an explicit owner token).
            self.tokens = {token: "write"} if token else {}
        self._expected = {
            value: f"Bearer {value}".encode("utf-8") for value in self.tokens
        }

    def _authenticate(self, presented: bytes) -> Optional[str]:
        matched: Optional[str] = None
        for value, expected in self._expected.items():
            if secrets.compare_digest(presented, expected):
                matched = self.tokens[value]
        return matched

    @staticmethod
    async def _read_body(receive: Any) -> Optional[bytes]:
        """Buffer a POST body, or None when the client went away.

        Raises ``ValueError`` when the body exceeds :data:`AUTHZ_BODY_MAX` —
        an oversized body is refused instead of being forwarded unchecked.
        """
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return None
            chunk = message.get("body", b"") or b""
            total += len(chunk)
            if total > AUTHZ_BODY_MAX:
                raise ValueError("request body too large")
            chunks.append(chunk)
            if not message.get("more_body", False):
                return b"".join(chunks)

    @staticmethod
    async def _refuse(send: Any, status: int, message: str) -> None:
        body = json.dumps({"error": message}).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        presented = headers.get(b"authorization", b"")
        matched = self._authenticate(presented)
        if matched is None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b'Bearer realm="formance-mcp"'),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"error":"unauthorized"}',
                }
            )
            return

        # Buffer a POST so a tools/call can be authorised before the transport
        # sees it; GET (the SSE stream) passes straight through.
        if scope.get("method") != "POST":
            reset = _client_scope.set(matched)
            try:
                await self.app(scope, receive, send)
            finally:
                _client_scope.reset(reset)
            return

        try:
            body = await self._read_body(receive)
        except ValueError:
            await self._refuse(send, 413, "request body too large")
            return
        if body is None:
            return
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            # Not JSON we can inspect; the transport will reject it too.
            payload = None
        refused = (
            _authorize_payload(payload, matched) if payload is not None else None
        )
        if refused is not None:
            await self._refuse(
                send,
                403,
                f"this client token has {matched!r} scope; "
                f"tool {refused!r} requires more",
            )
            return

        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {
                    "type": "http.request",
                    "body": body,
                    "more_body": False,
                }
            return await receive()

        reset = _client_scope.set(matched)
        try:
            await self.app(scope, replay, send)
        finally:
            _client_scope.reset(reset)


def build_http_app(host: str) -> Any:
    """The streamable-http Starlette app, wrapped with bearer auth when set.

    ``streamable_http_app`` is the SDK's documented ASGI entry point; ``run``
    is a thin uvicorn wrapper around it, so building the app here lets the
    middleware gate every request without changing any tool.
    """
    app = mcp.streamable_http_app(host=host)
    tokens = client_tokens()
    if tokens:
        app.add_middleware(BearerAuthMiddleware, tokens=tokens)
    return app


def main() -> None:
    transport = get_transport()
    if transport not in SUPPORTED_TRANSPORTS:
        raise SystemExit(
            f"unsupported MCP_TRANSPORT {transport!r}; "
            f"expected 'stdio' or 'streamable-http'"
        )
    if transport == "stdio":
        mcp.run(transport=transport)
        return

    host = os.getenv("MCP_HOST", "127.0.0.1")
    require_auth_for_http(host)
    port = int(os.getenv("MCP_PORT", "8000"))
    # Imported here so the stdio path (and the test collection that only
    # imports this module) does not require uvicorn.
    import uvicorn

    uvicorn.run(build_http_app(host), host=host, port=port)


if __name__ == "__main__":
    main()
