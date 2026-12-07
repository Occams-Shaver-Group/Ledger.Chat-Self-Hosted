"""Streaming request-body limit for upload routes (Kolega M20/M32).

The upload handlers already know how big a document may be, but by the time
the handler runs Starlette's multipart parser has consumed the whole body:
a caller can make the process spool an arbitrarily large upload before the
413 is ever considered.  A handler-level check is a response, not a bound.

This is a pure ASGI middleware because a ``BaseHTTPMiddleware`` cannot wrap
``receive``.  It sits before routing and:

* checks ``Content-Length`` first — when the declared size is already over
  the cap, the application is never called and the body is never read;
* wraps ``receive`` so a chunked or lied-about body is counted as it
  arrives; the first chunk that crosses the cap aborts the request with a
  413, and the application's later sends are swallowed so the refusal is
  the only response;
* leaves requests for unlisted paths completely untouched.

Only the upload/JSON routes the review named are listed: the chat's document
preview accepts 10MB, the Documents panel accepts 25MB, a bank statement
imports at 10MB and a bug report (bounded screenshot + context) at 6MB.  The
multipart framing around a file is allowed for on top of the file cap,
matching the handlers' own ``Content-Length`` guard, so a legal file of
exactly the cap is not refused for its boundary.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Sequence

#: Multipart boundaries and part headers add a few hundred bytes around the
#: file; both the declared guard and the counted guard allow for them.
MULTIPART_OVERHEAD_BYTES = 8 * 1024

#: The chat's document preview (Contract F38) — 10MB of file.
ORCHESTRATOR_DOCUMENT_PATH = "/api/v1/orchestrator/document"

#: The Documents panel's upload route — 25MB of file.
DOCUMENTS_UPLOAD_PATH = "/api/v1/documents/upload"

#: Bank statements are capped at 10 MiB by the import handlers; the cap is
#: applied here too, before Starlette's multipart parser can spool the body.
BANK_STATEMENT_MAX_BYTES = 10 * 1024 * 1024
BANK_IMPORT_PATHS: tuple[str, ...] = (
    "/api/v1/bank/import/csv",
    "/api/v1/bank/import/ofx",
)

#: The bug-report form: a bounded base64 screenshot (4.1MB of characters),
#: a 64KB context object and 8KB of notes.  6 MiB covers all three with
#: JSON framing; the Pydantic field caps stay as the second line.
BUG_REPORT_PATH = "/api/v1/bug-reports"
BUG_REPORT_BODY_MAX_BYTES = 6 * 1024 * 1024

DEFAULT_BODY_LIMITS: tuple[tuple[str, int], ...] = (
    (ORCHESTRATOR_DOCUMENT_PATH, 10 * 1024 * 1024),
    (DOCUMENTS_UPLOAD_PATH, 25 * 1024 * 1024),
    (BANK_IMPORT_PATHS[0], BANK_STATEMENT_MAX_BYTES),
    (BANK_IMPORT_PATHS[1], BANK_STATEMENT_MAX_BYTES),
    (BUG_REPORT_PATH, BUG_REPORT_BODY_MAX_BYTES),
)

ASGIReceive = Callable[[], Awaitable[dict[str, Any]]]
ASGISend = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[dict[str, Any], ASGIReceive, ASGISend], Awaitable[None]]


def _content_length(scope: dict[str, Any]) -> int | None:
    """The declared body length, or None when absent/malformed.

    A malformed ``Content-Length`` is the server stack's problem, not a
    reason to refuse a body the byte counter may still find legal.
    """
    for name, value in scope.get("headers", ()):
        if name.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _send_too_large(
    send: ASGISend, *, size: int, limit: int
) -> None:
    """Emit the one 413 response for this request."""
    body = json.dumps(
        {
            "type": "request_too_large",
            "detail": (
                f"request body is {size} bytes; the limit is {limit} bytes"
            ),
            "limit_bytes": limit,
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BodyLimitMiddleware:
    """Refuse an oversized request body before the app can buffer it.

    ``limits`` is an ordered sequence of ``(path_prefix, max_bytes)``.  A
    prefix matches at a path boundary (``/a/b`` matches ``/a/b/c`` but not
    ``/a/bc``); the longest matching prefix wins when several overlap.
    """

    def __init__(
        self,
        app: ASGIApp,
        limits: Sequence[tuple[str, int]] | None = None,
    ) -> None:
        self.app = app
        self.limits: tuple[tuple[str, int], ...] = (
            tuple(limits) if limits is not None else DEFAULT_BODY_LIMITS
        )

    def limit_for(self, path: str) -> int | None:
        """Return the byte cap for a path, or None when it is unlisted."""
        normalized = path.rstrip("/") or "/"
        best_prefix = -1
        best_limit: int | None = None
        for prefix, limit in self.limits:
            anchored = prefix.rstrip("/") or "/"
            if normalized == anchored or normalized.startswith(anchored + "/"):
                if len(anchored) > best_prefix:
                    best_prefix = len(anchored)
                    best_limit = limit
        return best_limit

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        limit = self.limit_for(scope.get("path", ""))
        if limit is None:
            await self.app(scope, receive, send)
            return

        # The file cap plus framing; the handlers' own guards use the same
        # allowance so a legal file of exactly the cap survives.
        cap = limit + MULTIPART_OVERHEAD_BYTES

        declared = _content_length(scope)
        if declared is not None and declared > cap:
            # Never call the app: nothing is buffered, nothing to spool.
            await _send_too_large(send, size=declared, limit=limit)
            return

        received = 0
        rejected = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal received, rejected
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    # Refuse at the first chunk past the cap.  The send is
                    # direct so the 413 is the first response the client
                    # sees; the disconnect stops the multipart parser from
                    # spooling the rest.
                    rejected = True
                    await _send_too_large(send, size=received, limit=limit)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            # Once the 413 is out, the app's own error response (Starlette
            # turns the disconnect into a 400) must not follow it.
            if rejected:
                return
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:  # noqa: BLE001 — the refusal already stands
            if not rejected:
                raise
