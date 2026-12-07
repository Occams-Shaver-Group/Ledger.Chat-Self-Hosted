"""M20 — the orchestrator caps the upload before it buffers the body.

``await file.read()`` materialised the whole multipart part and only then
compared its length with 10 MB, so an authenticated caller could make the
process hold (and Starlette spool) an arbitrarily large body.  The guards must
run before, and during, the read.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.routes import orchestrator as route


class _FakeUpload:
    """A ``UploadFile``-shaped object that records how much was read."""

    def __init__(self, *, size=None, content_type="application/pdf", chunks=None):
        self.filename = "invoice.pdf"
        self.content_type = content_type
        self.size = size
        self._chunks = list(chunks or [])
        self.reads: list[int] = []

    async def read(self, n: int = -1) -> bytes:
        self.reads.append(n)
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def _request(content_length: str | None = None) -> SimpleNamespace:
    headers = {} if content_length is None else {"content-length": content_length}
    return SimpleNamespace(headers=headers)


async def _call(file: _FakeUpload, request: SimpleNamespace | None = None):
    return await route.document(
        request=request or _request(),
        file=file,
        entity_id=None,
        history=None,
        db=None,  # unreachable on every guard path exercised here
    )


async def test_a_declared_part_size_over_the_cap_is_refused_without_reading() -> None:
    file = _FakeUpload(size=route.MAX_DOCUMENT_BYTES + 1)

    response = await _call(file)

    assert response.status_code == 413
    assert b"document_too_large" in response.body
    assert file.reads == []


async def test_an_oversized_content_length_is_refused_without_reading() -> None:
    file = _FakeUpload(size=None, chunks=[b"x"] * 100)

    response = await _call(
        file, _request(str(route.MAX_DOCUMENT_BYTES + route.MULTIPART_OVERHEAD_BYTES + 1))
    )

    assert response.status_code == 413
    assert file.reads == []


async def test_a_malformed_content_length_does_not_decide_the_request() -> None:
    """A bad header is not evidence about the body; the chunked read decides."""
    file = _FakeUpload(size=None, chunks=[b"x" * 1024])  # would be too small to 413

    response = await _call(file, _request("not-a-number"))

    # It got past the header guard and started the bounded read.
    assert response.status_code != 413 or file.reads
    assert file.reads


async def test_the_chunked_read_stops_at_the_cap() -> None:
    one_mb = b"x" * route.UPLOAD_CHUNK_BYTES
    # Twelve full chunks: the eleventh crosses 10 MB.  The fake still has
    # chunks left, proving the loop stopped rather than draining the body.
    file = _FakeUpload(size=None, chunks=[one_mb] * 12)

    response = await _call(file)

    assert response.status_code == 413
    assert len(file.reads) == 11
    assert all(n == route.UPLOAD_CHUNK_BYTES for n in file.reads)


def test_the_route_never_calls_unbounded_read() -> None:
    source = route.__file__
    text = open(source, encoding="utf-8").read()

    assert "await file.read()" not in text
    assert "await file.read(UPLOAD_CHUNK_BYTES)" in text
