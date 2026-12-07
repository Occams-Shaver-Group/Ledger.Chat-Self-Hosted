"""The streaming body-limit middleware (Kolega M20/M32).

A handler-level size check runs after Starlette's multipart parser has
already spooled the body, so it bounds what is stored, not what is received.
These tests drive the middleware with a fake ASGI ``receive``/``send`` so the
abort is observed at the transport boundary: a declared oversized body must
never reach the app at all, and a chunked one must be cut off at the chunk
that crosses the cap.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.middleware.body_limit import (
    DEFAULT_BODY_LIMITS,
    DOCUMENTS_UPLOAD_PATH,
    MULTIPART_OVERHEAD_BYTES,
    ORCHESTRATOR_DOCUMENT_PATH,
    BodyLimitMiddleware,
)

LIMIT = 1024
CAP = LIMIT + MULTIPART_OVERHEAD_BYTES


def _scope(
    path: str,
    *,
    content_length: int | None = None,
    method: str = "POST",
) -> dict[str, Any]:
    headers = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
    }


class _Transport:
    """A fake ASGI receive/send pair."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = list(messages)
        self.reads = 0
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        self.reads += 1
        if self._messages:
            return self._messages.pop(0)
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int | None:
        for message in self.sent:
            if message["type"] == "http.response.start":
                return message["status"]
        return None

    @property
    def body(self) -> bytes:
        for message in self.sent:
            if message["type"] == "http.response.body":
                return message.get("body", b"")
        return b""


class _BodyReader:
    """A minimal app: read the whole body, then answer 200 with its length.

    ``completed`` is only set once the parser sees the final chunk, so a test
    can distinguish "the app answered" from "the body was never delivered".
    """

    def __init__(self) -> None:
        self.called = False
        self.completed = False
        self.received = 0

    async def __call__(self, scope, receive, send) -> None:
        self.called = True
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            self.received += len(message.get("body", b""))
            if not message.get("more_body"):
                self.completed = True
                break
        await send(
            {"type": "http.response.start", "status": 200, "headers": []}
        )
        await send(
            {"type": "http.response.body", "body": str(self.received).encode()}
        )


# ---------------------------------------------------------------------------
# The path table
# ---------------------------------------------------------------------------


def test_the_upload_routes_carry_the_limits_the_review_named() -> None:
    limits = dict(DEFAULT_BODY_LIMITS)
    assert limits[ORCHESTRATOR_DOCUMENT_PATH] == 10 * 1024 * 1024
    assert limits[DOCUMENTS_UPLOAD_PATH] == 25 * 1024 * 1024


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (ORCHESTRATOR_DOCUMENT_PATH, 10 * 1024 * 1024),
        (ORCHESTRATOR_DOCUMENT_PATH + "/", 10 * 1024 * 1024),
        (DOCUMENTS_UPLOAD_PATH, 25 * 1024 * 1024),
        # Sibling routes are not uploads and keep their own handling.
        ("/api/v1/orchestrator/message", None),
        ("/api/v1/documents/", None),
        ("/api/v1/documents-archive/upload", None),
    ],
)
def test_limit_for_matches_at_a_path_boundary(
    path: str, expected: int | None
) -> None:
    middleware = BodyLimitMiddleware(_BodyReader())

    assert middleware.limit_for(path) == expected


def test_the_longest_prefix_wins() -> None:
    middleware = BodyLimitMiddleware(
        _BodyReader(),
        limits=[("/api/v1/documents", 1), (DOCUMENTS_UPLOAD_PATH, 2)],
    )

    assert middleware.limit_for(DOCUMENTS_UPLOAD_PATH) == 2


# ---------------------------------------------------------------------------
# Content-Length — refuse before the app is called
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_declared_oversized_body_never_reaches_the_app() -> None:
    """The app is not called and receive is not read (Kolega M20/M32)."""
    app = _BodyReader()
    transport = _Transport(
        [{"type": "http.request", "body": b"x" * 10, "more_body": False}]
    )
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(
        _scope("/upload", content_length=CAP + 1),
        transport.receive,
        transport.send,
    )

    assert app.called is False
    assert transport.reads == 0
    assert transport.status == 413
    payload = json.loads(transport.body)
    assert payload["type"] == "request_too_large"
    assert payload["limit_bytes"] == LIMIT


@pytest.mark.asyncio
async def test_a_malformed_content_length_falls_back_to_counting() -> None:
    """A lying/garbled header must not disable the byte counter."""
    app = _BodyReader()
    scope = _scope("/upload")
    scope["headers"] = [(b"content-length", b"not-a-number")]
    transport = _Transport(
        [
            {
                "type": "http.request",
                "body": b"a" * (CAP + 1),
                "more_body": False,
            }
        ]
    )
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(scope, transport.receive, transport.send)

    assert transport.status == 413
    assert app.completed is False


# ---------------------------------------------------------------------------
# Chunked bodies — abort at the chunk that crosses the cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_chunked_body_is_aborted_at_the_first_oversized_chunk() -> None:
    """No Content-Length: the wrapper counts and cuts the stream off."""
    app = _BodyReader()
    chunk = b"a" * 4096
    transport = _Transport(
        [
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": True},
        ]
    )
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(_scope("/upload"), transport.receive, transport.send)

    assert transport.status == 413
    # The parser never saw the final chunk: the request was cut off.
    assert app.completed is False
    assert app.received <= CAP
    # Exactly one response: our 413.  The app's own error answer is swallowed.
    starts = [m for m in transport.sent if m["type"] == "http.response.start"]
    assert len(starts) == 1
    assert starts[0]["status"] == 413


@pytest.mark.asyncio
async def test_a_chunked_body_under_the_cap_passes_through() -> None:
    app = _BodyReader()
    payload = b"small body"
    transport = _Transport(
        [{"type": "http.request", "body": payload, "more_body": False}]
    )
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(_scope("/upload"), transport.receive, transport.send)

    assert app.completed is True
    assert app.received == len(payload)
    assert transport.status == 200
    assert transport.body == str(len(payload)).encode()


@pytest.mark.asyncio
async def test_a_body_of_exactly_the_file_cap_plus_framing_is_allowed() -> None:
    app = _BodyReader()
    transport = _Transport(
        [
            {
                "type": "http.request",
                "body": b"a" * CAP,
                "more_body": False,
            }
        ]
    )
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(_scope("/upload"), transport.receive, transport.send)

    assert transport.status == 200
    assert app.completed is True


# ---------------------------------------------------------------------------
# Unlisted paths are untouched
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unlisted_path_is_not_counted_or_refused() -> None:
    app = _BodyReader()
    transport = _Transport(
        [
            {
                "type": "http.request",
                "body": b"a" * (CAP + 1),
                "more_body": False,
            }
        ]
    )
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(_scope("/api/v1/chat/message"), transport.receive, transport.send)

    assert app.completed is True
    assert transport.status == 200


@pytest.mark.asyncio
async def test_a_websocket_scope_is_left_to_its_app() -> None:
    app = _BodyReader()
    transport = _Transport([])
    middleware = BodyLimitMiddleware(app, limits=[("/upload", LIMIT)])

    await middleware(
        {"type": "websocket", "path": "/api/v1/ws/chat/x"},
        transport.receive,
        transport.send,
    )

    assert app.called is True


# ---------------------------------------------------------------------------
# The real application carries the middleware
# ---------------------------------------------------------------------------


def test_the_real_app_refuses_an_oversized_chat_upload() -> None:
    """10MB is enforced at the transport, before the route or its auth."""
    from src.index import app

    body = b"x" * (10 * 1024 * 1024 + MULTIPART_OVERHEAD_BYTES + 1)

    response = TestClient(app).post(
        ORCHESTRATOR_DOCUMENT_PATH,
        files={"file": ("bill.pdf", body, "application/pdf")},
    )

    assert response.status_code == 413
    assert response.json()["type"] == "request_too_large"
