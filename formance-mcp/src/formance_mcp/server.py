"""MCP server exposing the Formance Ledger HTTP API as tools.

Built on the official ``mcp`` SDK (``MCPServer``, the v2 successor of
FastMCP).  Self-contained: only this package's own ``client.py`` talks to
Formance.
"""

from __future__ import annotations

import functools
import os
import re
import secrets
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
    "auth_token",
    "build_http_app",
    "create_server",
    "get_client",
    "get_transport",
    "host_is_loopback",
    "main",
    "mcp",
    "require_auth_for_http",
]

AMOUNT_PATTERN = r"^\d+(\.\d{1,2})?$"
AMOUNT_RE = re.compile(AMOUNT_PATTERN)

SUPPORTED_TRANSPORTS = ("stdio", "streamable-http")

_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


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
    """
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
    """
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
    """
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

#: Hosts that are reachable only from the same machine.  A non-loopback bind
#: exposes the mutation tools (create_transaction/create_ledger/run_script) to
#: every peer that can route to the container, so it requires a token.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def auth_token() -> str:
    """The configured inbound bearer token, or ``""`` when unset."""
    return (os.getenv(MCP_AUTH_TOKEN_ENV) or "").strip()


def host_is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


def require_auth_for_http(host: str) -> None:
    """Refuse to expose the HTTP transport without authentication.

    The shipped image defaults to ``MCP_HOST=127.0.0.1``.  A deployment that
    overrides the bind to a non-loopback host without a token would publish
    ledger mutation to anyone who can reach the port.  Refusing at startup is
    the fail-closed choice — a deployment that wants the bind must configure a
    token.
    """
    if auth_token() or host_is_loopback(host):
        return
    raise SystemExit(
        f"refusing to serve MCP streamable-http on non-loopback host {host!r} "
        f"without {MCP_AUTH_TOKEN_ENV}: set {MCP_AUTH_TOKEN_ENV} or bind "
        "MCP_HOST=127.0.0.1"
    )


class BearerAuthMiddleware:
    """Minimal ASGI bearer check around the MCP streamable-http app.

    Only HTTP requests are checked; the lifespan scope passes through so the
    session manager still starts.  The comparison is constant-time.
    """

    def __init__(self, app: Any, *, token: str) -> None:
        self.app = app
        self.token = token
        self._expected = f"Bearer {token}".encode("utf-8")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        presented = headers.get(b"authorization", b"")
        if not secrets.compare_digest(presented, self._expected):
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
        await self.app(scope, receive, send)


def build_http_app(host: str) -> Any:
    """The streamable-http Starlette app, wrapped with bearer auth when set.

    ``streamable_http_app`` is the SDK's documented ASGI entry point; ``run``
    is a thin uvicorn wrapper around it, so building the app here lets the
    middleware gate every request without changing any tool.
    """
    app = mcp.streamable_http_app(host=host)
    token = auth_token()
    if token:
        app.add_middleware(BearerAuthMiddleware, token=token)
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
