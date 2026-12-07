# /Users/johnpellew/agentic-accounting-v3/api/src/services/document_extract.py

"""Contract F38 — document text extraction (PDF / JPG / PNG → plain text).

The uploaded document NEVER goes to the LLM as an image: this module turns
it into text, and the text rides the SAME classify → construct → preview
pipeline as a chat message, so the preview/approve flow is unchanged and
the LLM never does the money math.

Pipeline:

- ``.pdf`` → ``pdftotext -layout <file> -`` via subprocess (the deploy box
  ships ``/usr/bin/pdftotext``; timeout :data:`PDFTOTEXT_TIMEOUT_SECONDS`).
  A blank/short result (typically a scanned PDF) falls back to pypdf:
  extract the embedded images → OCR each with pytesseract → concatenate.
- ``.jpg/.jpeg/.png`` → PIL open → ``pytesseract.image_to_string``.

The optional dependencies (pypdf, pytesseract, PIL) are imported AT CALL
TIME; a missing library raises a structured :class:`DocumentExtractError`
with ``type="ocr_unavailable"`` — never a crash.  Nothing is persisted:
extraction is in-memory / a single tempfile that is always removed.
"""

from __future__ import annotations

import importlib
import io
import logging
import os
import shutil
import subprocess
import tempfile
import time
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "IMAGE_EXTENSIONS",
    "MIN_PDF_TEXT_CHARS",
    "MAX_OCR_PAGES",
    "MAX_OCR_IMAGES",
    "MAX_OCR_IMAGE_PIXELS",
    "MAX_EXTRACT_BYTES",
    "OCR_TIMEOUT_SECONDS",
    "OCR_TOTAL_TIMEOUT_SECONDS",
    "PDFTOTEXT_TIMEOUT_SECONDS",
    "DocumentExtractError",
    "extract_document_text",
]

#: pdftotext subprocess timeout (seconds) — the route's request budget is
#: larger, so a hung binary fails structured instead of hanging the proxy.
PDFTOTEXT_TIMEOUT_SECONDS = 20

#: Below this many non-whitespace characters a PDF is treated as
#: scanned/blank and the embedded-image OCR pass runs.
MIN_PDF_TEXT_CHARS = 40
MAX_OCR_PAGES = 20  # verifier fix-list: bounded OCR budget

#: The extraction seam has its own input cap.  Callers do cap uploads (the
#: route at 10 MiB, DocumentService at 25 MiB), but extraction is a public
#: function and must not depend on every future caller remembering to.
MAX_EXTRACT_BYTES = 25 * 1024 * 1024

#: OCR work is bounded in every dimension an attacker controls: the number of
#: embedded images (a page may carry hundreds), the decoded pixel count of
#: each (Pillow only warns below ~89M pixels and only raises above ~178M),
#: and the wall-clock spent inside Tesseract.  ``MAX_OCR_PAGES`` alone bounds
#: none of those.
MAX_OCR_IMAGES = 40
MAX_OCR_IMAGE_PIXELS = 40_000_000  # > A4 at 600dpi, far below a bomb
OCR_TIMEOUT_SECONDS = 20
#: Two minutes is above a 20-page scan at a normal OCR pace but still bounds
#: what one request can occupy a worker for.
OCR_TOTAL_TIMEOUT_SECONDS = 120

#: OCR'd image formats (extension → PIL/pytesseract path).
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png")


class DocumentExtractError(Exception):
    """Structured extraction failure — the route maps it to 422.

    ``type`` is ``document_unreadable`` (no text / corrupt file / tool
    failed) or ``ocr_unavailable`` (an extraction dependency is missing on
    this deployment).
    """

    def __init__(self, message: str, type: str = "document_unreadable") -> None:
        super().__init__(message)
        self.message = message
        self.type = type


def _extension(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def _pdftotext_binary() -> str | None:
    """The pdftotext binary: /usr/bin first (the deploy box), then PATH."""
    return shutil.which("pdftotext", path="/usr/bin") or shutil.which("pdftotext")


def _require(module_name: str) -> Any:
    """Import an optional dependency at call time.

    Missing library → structured ``ocr_unavailable`` (never an ImportError
    escaping into the route).
    """
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise DocumentExtractError(
            f"{module_name} is not installed — document OCR is unavailable "
            "on this deployment",
            "ocr_unavailable",
        ) from exc


def _pdftotext(data: bytes) -> str:
    """Run ``pdftotext -layout <tmpfile> -`` and return its stdout text."""
    binary = _pdftotext_binary()
    if binary is None:
        raise DocumentExtractError(
            "pdftotext binary not found — PDF text extraction is unavailable "
            "on this deployment",
            "ocr_unavailable",
        )

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
        try:
            completed = subprocess.run(
                [binary, "-layout", tmp_path, "-"],
                capture_output=True,
                timeout=PDFTOTEXT_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise DocumentExtractError(
                f"pdftotext timed out after {PDFTOTEXT_TIMEOUT_SECONDS}s",
                "document_unreadable",
            ) from exc
        except OSError as exc:
            raise DocumentExtractError(
                f"pdftotext could not run: {exc.__class__.__name__}: {exc}",
                "document_unreadable",
            ) from exc

        if completed.returncode != 0:
            stderr = (completed.stderr or b"").decode(
                "utf-8", errors="replace"
            ).strip()
            raise DocumentExtractError(
                f"pdftotext failed (exit {completed.returncode}): "
                f"{stderr or 'no stderr'}",
                "document_unreadable",
            )
        return (completed.stdout or b"").decode("utf-8", errors="replace")
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:  # best-effort cleanup only
                logger.warning("could not remove extraction tempfile %s", tmp_path)


def _check_image_size(image: Any, label: str) -> None:
    """Refuse an image whose decoded dimensions exceed the OCR budget.

    ``Image.open`` reads only the header, so ``image.size`` is available
    without decoding pixels.  The explicit check is what turns Pillow's
    warning-only band (``DecompressionBombWarning``) into a refusal the
    caller can report; Pillow's own hard error only starts at roughly twice
    the default ``MAX_IMAGE_PIXELS``.
    """
    try:
        width, height = image.size
    except Exception as exc:  # noqa: BLE001 — a header we cannot read is unreadable
        raise DocumentExtractError(
            f"{label} has no readable dimensions: {exc.__class__.__name__}",
            "document_unreadable",
        ) from exc
    pixels = int(width) * int(height)
    if int(width) <= 0 or int(height) <= 0:
        raise DocumentExtractError(
            f"{label} has empty dimensions {width}x{height}",
            "document_unreadable",
        )
    if pixels > MAX_OCR_IMAGE_PIXELS:
        raise DocumentExtractError(
            f"{label} is {width}x{height} pixels ({pixels}); OCR refuses more "
            f"than {MAX_OCR_IMAGE_PIXELS} pixels per image",
            "document_unreadable",
        )


def _ocr_pil_image(pytesseract: Any, image: Any, *, timeout: float) -> str:
    """OCR one PIL image; a missing tesseract binary is ``ocr_unavailable``.

    ``timeout`` is passed through to pytesseract, which kills the Tesseract
    subprocess when it overruns.  Without it a crafted image can occupy the
    worker thread indefinitely.
    """
    try:
        return str(pytesseract.image_to_string(image, timeout=timeout) or "")
    except Exception as exc:  # never leak a raw OCR crash
        error_type = (
            "ocr_unavailable"
            if "tesseractnotfound" in exc.__class__.__name__.lower()
            else "document_unreadable"
        )
        raise DocumentExtractError(
            f"OCR failed: {exc.__class__.__name__}: {exc}", error_type
        ) from exc


def _ocr_image(data: bytes) -> str:
    """jpg/jpeg/png → PIL open → pytesseract.image_to_string."""
    Image = _require("PIL.Image")
    pytesseract = _require("pytesseract")
    try:
        image = Image.open(io.BytesIO(data))
    except DocumentExtractError:
        raise
    except Exception as exc:  # corrupt image, not a crash
        raise DocumentExtractError(
            f"image could not be read: {exc.__class__.__name__}: {exc}",
            "document_unreadable",
        ) from exc
    try:
        _check_image_size(image, "image")
        return _ocr_pil_image(
            pytesseract, image, timeout=float(OCR_TIMEOUT_SECONDS)
        )
    finally:
        close = getattr(image, "close", None)
        if callable(close):
            close()


def _ocr_pdf_images(data: bytes) -> str:
    """Scanned-PDF fallback: pypdf embedded images → pytesseract each.

    Bounded on four axes: pages (:data:`MAX_OCR_PAGES`), total images
    (:data:`MAX_OCR_IMAGES`), decoded pixels per image
    (:data:`MAX_OCR_IMAGE_PIXELS`) and wall-clock
    (:data:`OCR_TOTAL_TIMEOUT_SECONDS`, with
    :data:`OCR_TIMEOUT_SECONDS` per Tesseract call).
    """
    pypdf = _require("pypdf")
    pytesseract = _require("pytesseract")
    Image = _require("PIL.Image")

    chunks: list[str] = []
    deadline = time.monotonic() + OCR_TOTAL_TIMEOUT_SECONDS
    processed = 0
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        for page in reader.pages[:MAX_OCR_PAGES]:
            for image_file in getattr(page, "images", []) or []:
                if processed >= MAX_OCR_IMAGES:
                    raise DocumentExtractError(
                        f"the PDF carries more than {MAX_OCR_IMAGES} embedded "
                        "images; OCR is refused rather than run unbounded",
                        "document_unreadable",
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise DocumentExtractError(
                        f"OCR did not finish within "
                        f"{OCR_TOTAL_TIMEOUT_SECONDS}s",
                        "document_unreadable",
                    )
                image = Image.open(io.BytesIO(image_file.data))
                try:
                    _check_image_size(image, f"embedded image {processed + 1}")
                    chunks.append(
                        _ocr_pil_image(
                            pytesseract,
                            image,
                            timeout=min(
                                float(OCR_TIMEOUT_SECONDS), remaining
                            ),
                        )
                    )
                finally:
                    close = getattr(image, "close", None)
                    if callable(close):
                        close()
                processed += 1
    except DocumentExtractError:
        raise
    except Exception as exc:  # corrupt PDF, not a crash
        raise DocumentExtractError(
            f"embedded-image extraction failed: {exc.__class__.__name__}: {exc}",
            "document_unreadable",
        ) from exc
    return "\n".join(chunks)


def extract_document_text(filename: str, data: bytes) -> str:
    """Extract the plain text of an uploaded document (Contract F38).

    ``.pdf`` → pdftotext; blank/short output → pypdf images + OCR.
    ``.jpg/.jpeg/.png`` → PIL + pytesseract.  Raises
    :class:`DocumentExtractError` (``document_unreadable`` /
    ``ocr_unavailable``) — never a raw exception.  Nothing is persisted.
    """
    extension = _extension(filename)

    # The module's own bound, so no caller can hand the parsers a document
    # larger than the extraction budget (the 10/25 MiB route caps are the
    # caller's control, not this function's).
    if len(data) > MAX_EXTRACT_BYTES:
        raise DocumentExtractError(
            f"the document is {len(data)} bytes; extraction refuses more "
            f"than {MAX_EXTRACT_BYTES} bytes",
            "document_unreadable",
        )

    if extension == ".pdf":
        text = _pdftotext(data)
        if len(text.strip()) >= MIN_PDF_TEXT_CHARS:
            return text
        logger.info(
            "pdftotext returned %d chars for %r — trying embedded-image OCR",
            len(text.strip()),
            filename,
        )
        ocr_text = _ocr_pdf_images(data)
        if not ocr_text.strip():
            if text.strip():
                # Verifier fix-list: a short-but-valid PDF (e.g. a sparse
                # one-page note) keeps its real text when OCR finds nothing.
                return text
            raise DocumentExtractError(
                "no readable text found in the PDF (it may be blank or the "
                "scan unreadable)",
                "document_unreadable",
            )
        return ocr_text

    if extension in IMAGE_EXTENSIONS:
        text = _ocr_image(data)
        if not text.strip():
            raise DocumentExtractError(
                "OCR found no readable text in the image",
                "document_unreadable",
            )
        return text

    raise DocumentExtractError(
        f"unsupported document type {extension or filename!r} — expected "
        "pdf, jpg, jpeg or png",
        "document_unreadable",
    )
