"""Business logic for Document OCR & Extraction — DocumentService.

In MVP mode, uses template-based extraction (simulated OCR).
Phase 3 will add Tesseract/DocTR + GPT-4o Vision for real extraction.
"""

from __future__ import annotations

import hashlib
import random
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.document import Document
from src.validators.document import (
    ConfirmExtractionRequest,
    DocumentResponse,
    DocumentUploadResponse,
    ExtractionLineItem,
    ExtractionResult,
)

# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class DocumentServiceError(Exception):
    """Base exception for document service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class DocumentNotFoundError(DocumentServiceError):
    """Document not found."""

    def __init__(self, identifier: str) -> None:
        super().__init__(f"Document '{identifier}' not found", status_code=404)


class InvalidDocumentTypeError(DocumentServiceError):
    """Unsupported content type."""

    def __init__(self, content_type: str) -> None:
        super().__init__(
            f"Unsupported content type '{content_type}'. "
            f"Supported types: image/jpeg, image/png, application/pdf",
            status_code=422,
        )


class DocumentContentMismatchError(DocumentServiceError):
    """The bytes do not match the declared content type."""

    def __init__(self, declared: str, detected: Optional[str]) -> None:
        super().__init__(
            f"Declared content type '{declared}' does not match the uploaded "
            f"bytes (detected {detected or 'none'}); refusing to store it",
            status_code=422,
        )


class ExtractionAlreadyConfirmedError(DocumentServiceError):
    """Extraction has already been reviewed."""

    def __init__(self, document_id: str) -> None:
        super().__init__(
            f"Document '{document_id}' has already been reviewed",
            status_code=409,
        )


class DocumentTooLargeError(DocumentServiceError):
    """Uploaded file exceeds the storage limit."""

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(
            f"Document is {size} bytes; the limit is {limit} bytes",
            status_code=413,
        )


class DocumentContentUnavailableError(DocumentServiceError):
    """The stored bytes are gone (uploaded before storage was wired)."""

    def __init__(self, document_id: str) -> None:
        super().__init__(
            f"Document '{document_id}' has no stored content "
            f"(uploaded before storage was enabled); upload it again",
            status_code=410,
        )


async def _require_entity(
    db: AsyncSession, entity_id: Optional[uuid.UUID]
) -> None:
    """Refuse a document scope that names no company (Kolega H8, 404).

    The FK would reject an unknown id as an IntegrityError; naming the
    problem up front is the difference between a clean 404 and a 500.
    """
    if entity_id is None:
        return

    from src.models.entity import Entity

    entity = await db.get(Entity, entity_id)
    if entity is None:
        raise DocumentServiceError(
            f"entity '{entity_id}' not found", status_code=404
        )


def _book_scope(entity_id: Optional[uuid.UUID]) -> Any:
    """The company's OWN book as a SQL predicate (Kolega H8).

    ``None`` is the legacy NULL scope, not "every company".  An unscoped
    read must not fall back to the whole table: a request that resolved no
    company can only see rows that belong to no company, exactly as the
    contact book behaves (issue #6).
    """
    if entity_id is None:
        return Document.entity_id.is_(None)
    return Document.entity_id == entity_id


def _owned_by(document: Document, entity_id: Optional[uuid.UUID]) -> bool:
    """True when the row belongs to the resolved book.

    Checked in Python as well as in SQL: a session double or a driver that
    ignores the predicate must still never hand another book's document back.
    """
    return document.entity_id == entity_id


async def _linked_row(
    db: AsyncSession,
    model: Any,
    link_id: uuid.UUID,
    label: str,
) -> Any:
    """Load the row a document would be attached to.

    ``store_document`` now verifies a supplied link rather than trusting it
    (Kolega H8): a missing row is a 404 like ``link_document``'s, never a
    silently unattached document that still names another book.
    """
    result = await db.execute(select(model).where(model.id == link_id))
    row = result.scalar_one_or_none()
    if row is None:
        raise DocumentServiceError(
            f"{label} '{link_id}' not found", status_code=404
        )
    return row


def _row_entity(row: Any) -> Optional[uuid.UUID]:
    """The company that owns a linked row, or None for a legacy row."""
    raw = getattr(row, "entity_id", None)
    return raw if isinstance(raw, uuid.UUID) else None


def _link_scope_error(
    entity_id: uuid.UUID, label: str, linked_entity: Optional[uuid.UUID]
) -> DocumentServiceError:
    """The 409 ``link_document`` raises, reused by ``store_document``.

    Worded the same way on purpose: one rule, two doors.  A legacy (NULL)
    link is not "the same entity" either — attaching a company's document to
    an unscoped row would still leave the evidence outside its book.
    """
    return DocumentServiceError(
        "document entity_id does not match the "
        f"{label}'s entity ('{entity_id}' != '{linked_entity}')",
        status_code=409,
    )


# ---------------------------------------------------------------------------
# DocumentService
# ---------------------------------------------------------------------------


class DocumentService:
    """Stateless service for document ingestion and simulated OCR extraction."""

    SUPPORTED_TYPES = {
        "image/jpeg",
        "image/png",
        "application/pdf",
        "application/xml",
    }
    MAX_DOCUMENT_BYTES = 25 * 1024 * 1024  # 25 MiB

    @staticmethod
    def _sniff_content_type(content: bytes) -> Optional[str]:
        """Identify the supported type from the bytes, never the declaration."""
        if content.startswith(b"%PDF-"):
            return "application/pdf"
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if content.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        head = content.lstrip(b"\xef\xbb\xbf\x00\t\r\n ")
        if head.startswith(b"<?xml") or head.startswith(b"<"):
            return "application/xml"
        return None

    @classmethod
    def _verify_content(cls, content: bytes, content_type: str) -> None:
        """Refuse bytes whose magic does not match the declared type."""
        detected = cls._sniff_content_type(content)
        if detected != content_type:
            raise DocumentContentMismatchError(content_type, detected)

    # ------------------------------------------------------------------
    # Response mapping
    # ------------------------------------------------------------------

    @staticmethod
    def _document_to_response(document: Document) -> DocumentResponse:
        """Map a Document ORM instance to a response schema.

        Converts extraction_data dict into ExtractionResult if present.
        """
        extraction_result: Optional[ExtractionResult] = None
        if document.extraction_data:
            extraction_result = ExtractionResult(**document.extraction_data)

        return DocumentResponse(
            id=document.id,
            filename=document.filename,
            content_type=document.content_type,
            file_size=document.file_size,
            minio_key=document.minio_key,
            status=document.status,
            extraction_data=extraction_result,
            confidence_score=document.confidence_score,
            created_at=document.created_at,
            updated_at=document.updated_at,
        )

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------

    @staticmethod
    async def upload_document(
        db: AsyncSession,
        file_content: bytes,
        filename: str,
        content_type: str,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> DocumentUploadResponse:
        """Save a document, store its bytes, and trigger extraction.

        The upload is persisted: the bytes go to ``Document.content`` and
        the object key is content-addressed (``documents/<sha256>``), so a
        download returns exactly what was uploaded (Finding 29). Files
        larger than :data:`MAX_DOCUMENT_BYTES` are refused rather than
        truncated.

        ``entity_id`` is the company whose book receives the document
        (Kolega H8).  Without it the row is the legacy/global scope, as
        before; a scoped listing must not be able to read it.
        """
        if content_type not in DocumentService.SUPPORTED_TYPES:
            raise InvalidDocumentTypeError(content_type)
        DocumentService._verify_content(file_content, content_type)

        await _require_entity(db, entity_id)

        file_size = len(file_content)
        if file_size > DocumentService.MAX_DOCUMENT_BYTES:
            raise DocumentTooLargeError(file_size, DocumentService.MAX_DOCUMENT_BYTES)

        digest = hashlib.sha256(file_content).hexdigest()
        minio_key = f"documents/{digest}"

        document = Document(
            entity_id=entity_id,
            filename=filename,
            content_type=content_type,
            file_size=file_size,
            minio_key=minio_key,
            content=file_content,
            content_sha256=digest,
            status="uploaded",
        )
        db.add(document)
        await db.commit()
        await db.refresh(document)

        # Trigger extraction immediately (MVP: synchronous call)
        doc_response = await DocumentService.extract_data(
            db, document.id, entity_id=entity_id
        )

        return DocumentUploadResponse(
            document=doc_response,
            message="Document uploaded and extraction triggered successfully",
        )

    @staticmethod
    async def store_document(
        db: AsyncSession,
        file_content: bytes,
        filename: str,
        content_type: str,
        transaction_id: Optional[uuid.UUID] = None,
        *,
        invoice_id: Optional[uuid.UUID] = None,
        entity_id: Optional[uuid.UUID] = None,
        commit: bool = True,
    ) -> Document:
        """Store an upload content-addressed without running OCR (F47).

        This is the attachment path's entry point: the caller has already
        extracted the text, so only the bytes need keeping. Identical bytes
        are stored once PER COMPANY — the digest is the address, so a second
        upload to the same book reuses the existing row/object instead of
        double-storing the blob (Kolega H8: a company must never be handed
        another company's row just because the bytes match).

        ``transaction_id`` links the row to the draft it justifies when it
        is known; ``invoice_id`` links it to the invoice whose sent copy it
        is (F53). Both are NULL when not known. ``entity_id`` is the owner's
        book; when omitted it is inherited from the linked transaction or
        invoice, and the row stays legacy/NULL when neither names a company.

        A supplied link is VERIFIED, not trusted (Kolega H8): each row is
        loaded and its company compared with the document's book.  A
        mismatch — or a missing row — is refused with the same 404/409
        ``link_document`` answers, so a document can never be stored in one
        company's book while pointing at another company's entry.  When both
        links are supplied they must share one company, because one document
        cannot justify two books.

        ``commit=False`` lets a caller own the transaction (F53's
        ``send_invoice`` commits the reference, the status and the archived
        document together). The row is flushed, so its server-assigned id is
        available before that commit; a failure later rolls it back with the
        rest. Callers that do not pass it keep today's commit-inside
        behaviour.
        """
        if content_type not in DocumentService.SUPPORTED_TYPES:
            raise InvalidDocumentTypeError(content_type)
        DocumentService._verify_content(file_content, content_type)

        linked: list[tuple[str, Optional[uuid.UUID]]] = []
        if transaction_id is not None:
            from src.models.transaction import Transaction

            transaction = await _linked_row(
                db, Transaction, transaction_id, "Transaction"
            )
            linked.append(("transaction", _row_entity(transaction)))
        if invoice_id is not None:
            from src.models.invoice import Invoice

            invoice = await _linked_row(db, Invoice, invoice_id, "Invoice")
            linked.append(("invoice", _row_entity(invoice)))

        if len(linked) == 2 and linked[0][1] != linked[1][1]:
            raise DocumentServiceError(
                "transaction and invoice belong to different companies "
                f"('{linked[0][1]}' != '{linked[1][1]}'); a document cannot "
                "justify both",
                status_code=409,
            )

        if entity_id is None:
            # The link is evidence: the document belongs to the book that
            # owns the row it justifies.  Legacy (NULL) owners keep NULL.
            if linked:
                entity_id = linked[0][1]
        else:
            for label, linked_entity in linked:
                if linked_entity != entity_id:
                    raise _link_scope_error(entity_id, label, linked_entity)
        await _require_entity(db, entity_id)

        file_size = len(file_content)
        if file_size > DocumentService.MAX_DOCUMENT_BYTES:
            raise DocumentTooLargeError(file_size, DocumentService.MAX_DOCUMENT_BYTES)

        digest = hashlib.sha256(file_content).hexdigest()
        stmt = (
            select(Document)
            .where(Document.content_sha256 == digest)
            .where(
                Document.entity_id == entity_id
                if entity_id is not None
                else Document.entity_id.is_(None)
            )
            .limit(1)
        )
        result = await db.execute(stmt)
        document = result.scalar_one_or_none()
        # A session double that ignores the predicate still must not hand
        # another company's row back: the scope is re-checked in Python.
        if document is not None and document.entity_id != entity_id:
            document = None

        if document is None:
            document = Document(
                entity_id=entity_id,
                filename=filename,
                content_type=content_type,
                file_size=file_size,
                minio_key=f"documents/{digest}",
                content=file_content,
                content_sha256=digest,
                status="uploaded",
                transaction_id=transaction_id,
                invoice_id=invoice_id,
            )
            db.add(document)
            if commit:
                await db.commit()
                await db.refresh(document)
            else:
                await db.flush()
        else:
            # The bytes are already stored (content-addressed), so this is the
            # same blob under a second reference. A row is linked ONCE: if it
            # already belongs to a transaction or an invoice, asking for the
            # same bytes must not re-point it, or the second owner would be
            # served the first owner's document (and the first owner would
            # lose it).
            changed = False
            unowned = document.transaction_id is None and document.invoice_id is None
            if unowned and transaction_id is not None:
                document.transaction_id = transaction_id
                changed = True
            if unowned and invoice_id is not None:
                document.invoice_id = invoice_id
                changed = True
            if commit and changed:
                await db.commit()

        return document

    @staticmethod
    async def link_document(
        db: AsyncSession,
        document: Document,
        transaction_id: Optional[uuid.UUID],
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> None:
        """Point an already-stored document at the entry it justifies (F47).

        The link is also an entity assertion (Kolega H8): a document owned by
        one company must never be attached to another company's transaction,
        or its download endpoint would serve the wrong book.  A legacy
        (unscoped) document is claimed by the transaction's company here —
        the link is the evidence that backfills the upload.
        """
        from src.models.transaction import Transaction

        if transaction_id is None:
            # A preview that produced an INVOICE draft has no journal row yet
            # (F57); the document stays unattached, exactly as before, rather
            # than looking up a NULL key.
            await db.commit()
            return

        transaction = await db.get(Transaction, transaction_id)
        if transaction is None:
            raise DocumentServiceError(
                f"Transaction '{transaction_id}' not found", status_code=404
            )

        raw_entity = getattr(transaction, "entity_id", None)
        transaction_entity = raw_entity if isinstance(raw_entity, uuid.UUID) else None

        if entity_id is not None and transaction_entity != entity_id:
            raise DocumentServiceError(
                "document entity_id does not match the transaction's "
                f"entity ('{entity_id}' != '{transaction_entity}')",
                status_code=409,
            )

        if document.entity_id is not None:
            if document.entity_id != transaction_entity:
                raise DocumentServiceError(
                    "document belongs to another company than the "
                    "transaction it would be linked to",
                    status_code=409,
                )
        elif transaction_entity is not None:
            document.entity_id = transaction_entity

        document.transaction_id = transaction_id
        await db.commit()

    # ------------------------------------------------------------------
    # Extraction
    # ------------------------------------------------------------------

    @staticmethod
    async def extract_data(
        db: AsyncSession,
        document_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> DocumentResponse:
        """Run simulated OCR extraction on a document.

        For MVP, uses _simulate_extraction which generates realistic mock
        data based on filename patterns. Updates the document with extracted
        fields and confidence score.

        ``entity_id`` scopes the trigger to one company (Kolega H8): another
        book's id is a 404, never a document — or its extracted data.
        """
        stmt = select(Document).where(
            Document.id == document_id, _book_scope(entity_id)
        )
        result = await db.execute(stmt)
        document = result.scalar_one_or_none()
        if document is None or not _owned_by(document, entity_id):
            raise DocumentNotFoundError(str(document_id))

        # Transition to extracting
        document.status = "extracting"
        await db.commit()
        await db.refresh(document)

        # Run simulated extraction
        extraction = DocumentService._simulate_extraction(document.filename)

        # JSON mode: extraction_data is a JSONB column, and a raw
        # model_dump() carries datetime.date objects the JSON encoder
        # rejects (a live upload 500'd on exactly this).
        document.extraction_data = extraction.model_dump(mode="json")
        document.confidence_score = extraction.confidence_score
        document.status = "extracted"
        await db.commit()
        await db.refresh(document)

        return DocumentService._document_to_response(document)

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    @staticmethod
    async def get_document(
        db: AsyncSession,
        document_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[DocumentResponse]:
        """Return a single document by ID, or None.

        ``entity_id`` scopes the read to one company (Kolega H8): an id
        copied from another book answers 404, never that book's document.
        ``None`` reads the legacy NULL book only — an unscoped caller is
        never shown an entity-stamped row.
        """
        stmt = select(Document).where(
            Document.id == document_id, _book_scope(entity_id)
        )
        result = await db.execute(stmt)
        document = result.scalar_one_or_none()
        if document is not None and not _owned_by(document, entity_id):
            return None
        return (
            DocumentService._document_to_response(document) if document else None
        )

    @staticmethod
    async def list_documents(
        db: AsyncSession,
        status_filter: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[DocumentResponse], int]:
        """List documents with optional status filter.

        ``entity_id`` scopes the listing to one company (Kolega H8); ``None``
        lists the legacy NULL book only, never every company's documents.
        The count is filtered the same way, or pagination would advertise
        rows the caller may not read.
        """
        # Build query
        stmt = select(Document)
        count_stmt = select(func.count(Document.id))

        if status_filter:
            stmt = stmt.where(Document.status == status_filter)
            count_stmt = count_stmt.where(Document.status == status_filter)
        stmt = stmt.where(_book_scope(entity_id))
        count_stmt = count_stmt.where(_book_scope(entity_id))

        # Get total count
        count_result = await db.execute(count_stmt)
        total = count_result.scalar() or 0

        # Get paginated items
        stmt = (
            stmt.order_by(Document.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await db.execute(stmt)
        documents = list(result.scalars().all())

        # A session double (or driver) that ignores the SQL predicate must
        # still never list another book's rows: the scope is re-checked in
        # Python, exactly as get_document does for a single id.
        scoped = [d for d in documents if _owned_by(d, entity_id)]
        if len(scoped) != len(documents):
            # The count ran through the same predicate; when the page was
            # clipped, the advertised total is no longer the caller's book.
            total = min(total, len(scoped))
        documents = scoped

        items = [DocumentService._document_to_response(d) for d in documents]
        return items, total

    @staticmethod
    async def get_document_raw(
        db: AsyncSession,
        document_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[Document]:
        """Return a raw Document ORM instance (used for file download metadata).

        ``entity_id`` scopes the lookup to one company (Kolega H8); a
        cross-book id is indistinguishable from a missing one.  ``None``
        reads the legacy NULL book only.
        """
        stmt = select(Document).where(
            Document.id == document_id, _book_scope(entity_id)
        )
        result = await db.execute(stmt)
        document = result.scalar_one_or_none()
        if document is not None and not _owned_by(document, entity_id):
            return None
        return document

    # ------------------------------------------------------------------
    # Confirm / Review
    # ------------------------------------------------------------------

    @staticmethod
    async def confirm_extraction(
        db: AsyncSession,
        document_id: uuid.UUID,
        corrected_data: Optional[ExtractionResult] = None,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> DocumentResponse:
        """Mark an extraction as reviewed by a human.

        Optionally applies corrected data, which replaces the original
        extraction_data and sets confidence_score to 1.0 (human-verified).

        ``entity_id`` scopes the review to one company (Kolega H8): another
        book's id is a 404 and its document is left untouched.
        """
        stmt = select(Document).where(
            Document.id == document_id, _book_scope(entity_id)
        )
        result = await db.execute(stmt)
        document = result.scalar_one_or_none()
        if document is None or not _owned_by(document, entity_id):
            raise DocumentNotFoundError(str(document_id))

        if document.status == "reviewed":
            raise ExtractionAlreadyConfirmedError(str(document_id))

        if corrected_data:
            document.extraction_data = corrected_data.model_dump(mode="json")
            document.confidence_score = 1.0  # Human-verified

        document.status = "reviewed"
        await db.commit()
        await db.refresh(document)

        return DocumentService._document_to_response(document)

    # ------------------------------------------------------------------
    # Simulated Extraction (MVP)
    # ------------------------------------------------------------------

    @staticmethod
    def _simulate_extraction(filename: str) -> ExtractionResult:
        """Generate realistic mock extraction data based on filename patterns.

        The simulation uses a deterministic seed derived from the filename
        so that repeated calls for the same file produce consistent results.
        Detection logic looks for known supplier keywords and document type
        patterns embedded in the filename.

        Examples:
            "amazon_invoice.pdf" → supplier: Amazon Business, items: Office Supplies
            "tesco_receipt.png" → supplier: Tesco, items: Groceries
            "trainline_receipt.jpg" → supplier: Trainline, items: Travel
        """
        # Use filename hash as seed for reproducibility
        seed = int(hashlib.sha256(filename.encode("utf-8")).hexdigest()[:8], 16)
        rng = random.Random(seed)

        filename_lower = filename.lower()

        # ---- Supplier detection from filename keywords -----------------
        supplier_patterns = {
            "amazon": "Amazon Business",
            "tesco": "Tesco Stores Ltd",
            "sainsbury": "Sainsbury's Supermarkets Ltd",
            "trainline": "Trainline.com Ltd",
            "uber": "Uber BV",
            "deliveroo": "Deliveroo UK Ltd",
            "apple": "Apple Distribution International",
            "google": "Google Ireland Ltd",
            "microsoft": "Microsoft Ireland Operations Ltd",
            "dropbox": "Dropbox International Ltd",
            "slack": "Slack Technologies Ltd",
            "github": "GitHub Inc.",
            "aws": "Amazon Web Services Ltd",
            "office": "Office Supplies Co",
            "stationery": "Stationery World Ltd",
            "travelodge": "Travelodge Hotels Ltd",
            "premier_inn": "Premier Inn Hotels Ltd",
        }

        supplier_name = "Unknown Supplier"
        for keyword, supplier in supplier_patterns.items():
            if keyword in filename_lower:
                supplier_name = supplier
                break

        # ---- Date generation ------------------------------------------
        today = date.today()
        invoice_date = today - timedelta(days=rng.randint(0, 90))
        due_date = invoice_date + timedelta(days=rng.choice([0, 7, 14, 30]))

        invoice_number = f"INV-{invoice_date.strftime('%Y%m%d')}-{rng.randint(1000, 9999)}"

        # ---- Amount generation ----------------------------------------
        # Different suppliers have different typical amounts
        supplier_amount_ranges: dict[str, tuple[int, int]] = {
            "Amazon Business": (5000, 50000),    # £50–£500
            "Tesco Stores Ltd": (2000, 15000),    # £20–£150
            "Sainsbury's Supermarkets Ltd": (2000, 12000),
            "Trainline.com Ltd": (3000, 25000),   # £30–£250
            "Uber BV": (800, 5000),               # £8–£50
            "Deliveroo UK Ltd": (1500, 6000),     # £15–£60
            "Apple Distribution International": (500, 100000),
            "Google Ireland Ltd": (500, 50000),
            "Microsoft Ireland Operations Ltd": (500, 50000),
            "Dropbox International Ltd": (500, 2000),
            "Slack Technologies Ltd": (500, 2000),
            "GitHub Inc.": (500, 2000),
            "Amazon Web Services Ltd": (5000, 100000),
            "Office Supplies Co": (1000, 30000),
            "Stationery World Ltd": (1000, 20000),
            "Travelodge Hotels Ltd": (5000, 20000),
            "Premier Inn Hotels Ltd": (5000, 20000),
        }

        min_amount, max_amount = supplier_amount_ranges.get(
            supplier_name, (1000, 50000)
        )
        total_amount_pence = rng.randint(min_amount, max_amount)

        # ---- VAT calculation ------------------------------------------
        vat_rates = [0, 5, 20]  # exempt, 5%, 20%
        vat_weights = [0.1, 0.05, 0.85]  # Most items are standard-rated
        chosen_vat_rate = rng.choices(vat_rates, weights=vat_weights, k=1)[0]

        if chosen_vat_rate > 0:
            # VAT amount = total * (rate / (100 + rate))
            vat_amount_pence = round(
                total_amount_pence * chosen_vat_rate / (100 + chosen_vat_rate)
            )
        else:
            vat_amount_pence = 0

        # ---- Line items -----------------------------------------------
        # Generate 1-5 line items that sum to total_amount_pence
        supplier_items: dict[str, list[str]] = {
            "Amazon Business": [
                "Office Supplies - A4 Paper (5 reams)",
                "Standing Desk Converter",
                "Ergonomic Mouse",
                "USB-C Hub",
                "Monitor Stand",
            ],
            "Tesco Stores Ltd": [
                "Groceries - Weekly Shop",
                "Fresh Produce",
                "Dairy & Eggs",
                "Bakery Items",
                "Household Supplies",
            ],
            "Sainsbury's Supermarkets Ltd": [
                "Groceries - Weekly Shop",
                "Fresh Fruit & Vegetables",
                "Meat & Poultry",
                "Cleaning Products",
                "Pet Food",
            ],
            "Trainline.com Ltd": [
                "London to Manchester Return",
                "Railcard - Annual",
                "First Class Upgrade",
                "Season Ticket",
            ],
            "Uber BV": [
                "Trip - Home to Office",
                "Trip - Airport Transfer",
                "Trip - Client Meeting",
            ],
            "Deliveroo UK Ltd": [
                "Team Lunch - Pizza",
                "Working Lunch - Sushi",
                "Dinner - Indian Takeaway",
            ],
            "Apple Distribution International": [
                "MacBook Pro 14-inch",
                "iPhone Accessories",
                "AppleCare+ Protection Plan",
                "Magic Keyboard",
            ],
            "Google Ireland Ltd": [
                "Google Workspace Business Plus",
                "Google Cloud Storage",
            ],
            "Microsoft Ireland Operations Ltd": [
                "Microsoft 365 Business Premium",
                "Azure Cloud Services",
            ],
            "Dropbox International Ltd": [
                "Dropbox Business Standard",
            ],
            "Slack Technologies Ltd": [
                "Slack Business+",
            ],
            "GitHub Inc.": [
                "GitHub Team Plan",
            ],
            "Amazon Web Services Ltd": [
                "AWS EC2 t3.medium (720 hours)",
                "AWS S3 Standard Storage (500 GB)",
                "AWS RDS db.t3.micro (720 hours)",
                "AWS Lambda Requests",
            ],
            "Office Supplies Co": [
                "Printer Paper A4 - 10 Reams",
                "Ballpoint Pens - Box of 50",
                "Whiteboard Markers",
                "Filing Cabinet",
            ],
            "Stationery World Ltd": [
                "Envelopes DL - 500 Pack",
                "Notebooks A5 - Pack of 10",
                "Sticky Notes - Assorted",
            ],
            "Travelodge Hotels Ltd": [
                "Single Room - 2 Nights",
                "Breakfast x2",
                "WiFi Premium",
            ],
            "Premier Inn Hotels Ltd": [
                "Double Room - 1 Night",
                "Meal Deal x1",
                "Late Checkout",
            ],
        }

        available_items = supplier_items.get(
            supplier_name,
            [
                "General Supplies",
                "Office Expenses",
                "Miscellaneous Purchase",
            ],
        )

        num_items = rng.randint(1, min(len(available_items), 5))
        selected_items = rng.sample(available_items, num_items)

        # Distribute total across line items using random weights
        weights = [rng.randint(1, 10) for _ in range(num_items)]
        weight_total = sum(weights)
        allocated = 0

        line_items: list[ExtractionLineItem] = []
        for i, item_desc in enumerate(selected_items):
            if i == num_items - 1:
                line_total = total_amount_pence - allocated
            else:
                line_total = round(total_amount_pence * weights[i] / weight_total)
                allocated += line_total

            quantity = rng.randint(1, 10)
            unit_price = round(line_total / quantity)

            line_items.append(
                ExtractionLineItem(
                    description=item_desc,
                    quantity=quantity,
                    unit_price_pence=unit_price,
                    total_price_pence=line_total,
                    vat_rate=f"{chosen_vat_rate}%" if chosen_vat_rate > 0 else "exempt",
                )
            )

        # ---- Confidence score ----------------------------------------
        # Recognised suppliers get higher confidence
        if supplier_name == "Unknown Supplier":
            confidence = round(rng.uniform(0.50, 0.70), 2)
        else:
            confidence = round(rng.uniform(0.85, 0.98), 2)

        return ExtractionResult(
            supplier_name=supplier_name,
            invoice_date=invoice_date,
            due_date=due_date,
            invoice_number=invoice_number,
            total_amount_pence=total_amount_pence,
            vat_amount_pence=vat_amount_pence,
            currency="GBP",
            line_items=line_items,
            confidence_score=confidence,
        )
