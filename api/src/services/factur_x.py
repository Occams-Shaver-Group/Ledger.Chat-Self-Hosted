"""F64-2c — the hybrid Factur-X document.

The invoice PDF, with the CII e-invoice embedded as ``factur-x.xml`` and the
metadata the Factur-X standard requires: the file specification's subtype and
AF relationship, the catalog's ``/AF`` array, and an XMP packet carrying both
the ``fx:`` document facts and the PDF/A-3 identification.

The structure is what this module guarantees. Whether the file *validates* as
PDF/A-3 depends on the source PDF (fonts, ICC output intent) and is F64-2d's
verdict — the XMP identification is a declaration we make, not a proof.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, time, timezone
from io import BytesIO
from typing import Optional
from xml.sax.saxutils import escape

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.document import Document
from src.models.invoice import Invoice
from src.services.e_invoice import EInvoice, EInvoiceService
from src.services.invoice_service import InvoiceNotFoundError, InvoiceService, InvoiceServiceError

EMBEDDED_NAME = "factur-x.xml"
HYBRID_SUFFIX = "-factur-x.pdf"
FX_NAMESPACE = "urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#"


class FacturXService:
    """Build, archive and return the hybrid document for one invoice."""

    @classmethod
    async def build(
        cls,
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        store: bool = True,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[bytes, EInvoice]:
        """Build the hybrid for one invoice inside the caller's book.

        ``entity_id`` is the request's resolved company (Kolega EINV-1):
        another company's invoice answers ``InvoiceNotFoundError`` exactly
        like a missing id, before any document bytes are produced.
        """
        invoice = await db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))
        if entity_id is not None and invoice.entity_id != entity_id:
            raise InvoiceNotFoundError(str(invoice_id))

        # The CII document first: its refusals (unissued invoice, missing
        # BT-10, invalid content) are the reason a hybrid must not exist.
        document = await EInvoiceService.build(
            db, invoice_id, profile="facturx", entity_id=entity_id
        )
        cii = EInvoiceService.render(document, "cii")

        source = await cls._source_pdf(db, invoice)
        hybrid = cls._embed(source, cii, document.number, invoice.issue_date)
        if not store:
            return hybrid, document

        from src.services.document_service import DocumentService

        await DocumentService.store_document(
            db,
            hybrid,
            f"{document.number}{HYBRID_SUFFIX}",
            "application/pdf",
            invoice_id=invoice_id,
        )
        return hybrid, document

    @staticmethod
    async def _source_pdf(db: AsyncSession, invoice: Invoice) -> bytes:
        """The F53 rule, minus our own hybrids.

        An archived sent copy wins; only a draft renders on demand; a sent
        invoice with no archived copy refuses. Rows this service produced are
        skipped so a hybrid can never be embedded into the next one.
        """
        result = await db.execute(
            select(Document)
            .where(
                Document.invoice_id == invoice.id,
                Document.content.isnot(None),
                Document.content_type == "application/pdf",
                Document.filename.notlike(f"%{HYBRID_SUFFIX}"),
            )
            .order_by(Document.created_at)
            .limit(1)
        )
        archived = result.scalar_one_or_none()
        if archived is not None and archived.content:
            return archived.content
        if invoice.status == "draft":
            return await InvoiceService.generate_pdf(db, invoice)
        raise InvoiceServiceError(
            f"invoice {invoice.id} has no archived PDF: it was sent before "
            "the sent copy was kept, so the document that went out cannot be "
            "reproduced. A Factur-X hybrid is never built from a re-render.",
            status_code=409,
            error_type="invoice_pdf_not_archived",
        )

    @classmethod
    def _embed(
        cls,
        source_pdf: bytes,
        cii: bytes,
        number: str,
        issue_date,
    ) -> bytes:
        try:
            from pypdf import PdfReader, PdfWriter
            from pypdf.generic import (
                ArrayObject,
                ByteStringObject,
                DecodedStreamObject,
                NameObject,
                NumberObject,
                TextStringObject,
            )

            reader = PdfReader(BytesIO(source_pdf))
            if reader.is_encrypted:
                raise ValueError("the source PDF is encrypted")
            writer = PdfWriter(clone_from=reader)
        except InvoiceServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - any parse failure is a refusal
            raise InvoiceServiceError(
                f"the source PDF for invoice {number} could not be parsed "
                f"({exc}); a hybrid needs a readable PDF.",
                status_code=422,
                error_type="facturx_source_pdf_invalid",
            ) from exc

        try:
            embedded = writer.add_attachment(EMBEDDED_NAME, cii)
            # pypdf escapes '#' on write, so the PDF-name form is /text#2Fxml.
            embedded.subtype = NameObject("/text/xml")
            embedded.alternative_name = TextStringObject(EMBEDDED_NAME)
            embedded.associated_file_relationship = NameObject("/Alternative")
            embedded.description = TextStringObject("Factur-X invoice")
            embedded.size = NumberObject(len(cii))
            embedded.checksum = ByteStringObject(
                hashlib.md5(cii, usedforsecurity=False).digest()
            )
            embedded.modification_date = datetime.combine(
                issue_date, time.min, tzinfo=timezone.utc
            )

            filespec = embedded.pdf_object.indirect_reference
            existing_af = writer.root_object.get("/AF")
            if hasattr(existing_af, "get_object"):
                existing_af = existing_af.get_object()
            if isinstance(existing_af, ArrayObject):
                existing_af.append(filespec)
                writer.root_object[NameObject("/AF")] = existing_af
            else:
                writer.root_object[NameObject("/AF")] = ArrayObject([filespec])

            metadata = DecodedStreamObject()
            metadata.set_data(cls._xmp(number, issue_date))
            metadata.update(
                {
                    NameObject("/Type"): NameObject("/Metadata"),
                    NameObject("/Subtype"): NameObject("/XML"),
                }
            )
            writer.root_object[NameObject("/Metadata")] = writer._add_object(metadata)
            writer.pdf_header = "%PDF-1.7"

            buffer = BytesIO()
            writer.write(buffer)
            return buffer.getvalue()

        except InvoiceServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - embed failure is a refusal
            raise InvoiceServiceError(
                f"the source PDF for invoice {number} could not be "
                f"embedded ({exc}); the hybrid was not produced.",
                status_code=422,
                error_type="facturx_source_pdf_invalid",
            ) from exc
    @staticmethod
    def _xmp(number: str, issue_date) -> bytes:
        created = datetime.combine(
            issue_date, time.min, tzinfo=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        title = escape(
            "".join(ch for ch in number if ch >= " " and ch != "\x7f")
        )
        packet = f"""<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about="" xmlns:pdfaid="http://www.aiim.org/pdfa/ns/id/">
   <pdfaid:part>3</pdfaid:part>
   <pdfaid:conformance>B</pdfaid:conformance>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:fx="{FX_NAMESPACE}">
   <fx:DocumentType>INVOICE</fx:DocumentType>
   <fx:DocumentFileName>{EMBEDDED_NAME}</fx:DocumentFileName>
   <fx:Version>1.0</fx:Version>
   <fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:pdfaExtension="http://www.aiim.org/pdfa/ns/extension/" xmlns:pdfaSchema="http://www.aiim.org/pdfa/ns/schema#" xmlns:pdfaProperty="http://www.aiim.org/pdfa/ns/property#">
   <pdfaExtension:schemas>
    <rdf:Bag>
     <rdf:li rdf:parseType="Resource">
      <pdfaSchema:schema>Factur-X PDFA Extension Schema</pdfaSchema:schema>
      <pdfaSchema:namespaceURI>urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#</pdfaSchema:namespaceURI>
      <pdfaSchema:prefix>fx</pdfaSchema:prefix>
      <pdfaSchema:property>
       <rdf:Seq>
        <rdf:li rdf:parseType="Resource"><pdfaProperty:name>DocumentFileName</pdfaProperty:name><pdfaProperty:valueType>Text</pdfaProperty:valueType><pdfaProperty:category>external</pdfaProperty:category><pdfaProperty:description>name of the embedded XML invoice file</pdfaProperty:description></rdf:li>
        <rdf:li rdf:parseType="Resource"><pdfaProperty:name>DocumentType</pdfaProperty:name><pdfaProperty:valueType>Text</pdfaProperty:valueType><pdfaProperty:category>external</pdfaProperty:category><pdfaProperty:description>INVOICE</pdfaProperty:description></rdf:li>
        <rdf:li rdf:parseType="Resource"><pdfaProperty:name>Version</pdfaProperty:name><pdfaProperty:valueType>Text</pdfaProperty:valueType><pdfaProperty:category>external</pdfaProperty:category><pdfaProperty:description>Factur-X version</pdfaProperty:description></rdf:li>
        <rdf:li rdf:parseType="Resource"><pdfaProperty:name>ConformanceLevel</pdfaProperty:name><pdfaProperty:valueType>Text</pdfaProperty:valueType><pdfaProperty:category>external</pdfaProperty:category><pdfaProperty:description>conformance level of the embedded XML</pdfaProperty:description></rdf:li>
       </rdf:Seq>
      </pdfaSchema:property>
     </rdf:li>
    </rdf:Bag>
   </pdfaExtension:schemas>
  </rdf:Description>
  <rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:xmp="http://ns.adobe.com/xap/1.0/">
   <dc:title>
    <rdf:Alt>
     <rdf:li xml:lang="x-default">{title}</rdf:li>
    </rdf:Alt>
   </dc:title>
   <xmp:CreateDate>{created}</xmp:CreateDate>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""
        return packet.encode("utf-8")


def _inherited_resources(page):
    """The page's resources, walking /Parent for the inherited value."""
    node = page
    depth = 0
    while node is not None and depth < 32:
        resources = node.get("/Resources")
        if resources is not None:
            return resources.get_object()
        node = node.get("/Parent")
        node = node.get_object() if node is not None else None
        depth += 1
    return None


def _font_is_embedded(font) -> bool | None:
    descriptor = font.get("/FontDescriptor")
    if descriptor is None and font.get("/Subtype") == "/Type0":
        descendants = font.get("/DescendantFonts")
        if descendants is not None and len(descendants):
            descriptor = descendants[0].get_object().get("/FontDescriptor")
    if descriptor is None:
        return False
    descriptor = descriptor.get_object()
    return any(
        key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")
    )


def _resources_fonts_embedded(resources, seen: set, depth: int = 0) -> bool:
    if resources is None or depth > 8:
        return True
    fonts = resources.get("/Font")
    if fonts is not None:
        for reference in fonts.get_object().values():
            font = reference.get_object()
            key = getattr(font, "indirect_reference", id(font))
            if key in seen:
                continue
            seen.add(key)
            if not _font_is_embedded(font):
                return False
    xobjects = resources.get("/XObject")
    if xobjects is not None:
        for reference in xobjects.get_object().values():
            xobject = reference.get_object()
            if xobject.get("/Subtype") == "/Form":
                if not _resources_fonts_embedded(
                    xobject.get("/Resources"), seen, depth + 1
                ):
                    return False
    return True


def _fonts_embedded(reader) -> bool:
    """Every font a page uses is embedded (a PDF/A requirement)."""
    seen: set = set()
    for page in reader.pages:
        if not _resources_fonts_embedded(_inherited_resources(page), seen):
            return False
    return True


def _audit(payload: bytes) -> dict:
    """The offline PDF/A-3 structural audit (F64-2d).

    This reports facts, not a conformance verdict: ``conformance`` stays
    ``unverified`` unless a veraPDF CLI is configured, because a WeasyPrint
    source carries no ICC output intent and structure checks alone cannot
    prove PDF/A-3.
    """
    import os
    import subprocess
    import tempfile

    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(payload))
    except Exception as exc:  # noqa: BLE001 - the audit reports, never raises
        return {
            "status": "structure-fail",
            "checks": {"readable": False},
            "conformance": "unverified",
            "reason": f"the PDF could not be read: {exc}",
        }

    root = reader.root_object
    metadata = root.get("/Metadata")
    xmp = ""
    if metadata is not None:
        try:
            xmp = metadata.get_object().get_data().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            xmp = ""

    filespec = None
    af = root.get("/AF")
    if af is not None:
        af = af.get_object()
        for entry in af:
            candidate = entry.get_object()
            if candidate.get("/F") == EMBEDDED_NAME:
                filespec = candidate
                break
    stream = None
    if filespec is not None:
        ef = filespec.get("/EF")
        if ef is not None:
            stream = ef.get_object().get("/F")
            stream = stream.get_object() if stream is not None else None

    checks = {
        "readable": True,
        "header_1_7": reader.pdf_header == "%PDF-1.7",
        "xmp_present": bool(xmp),
        "pdfaid_3b": "<pdfaid:part>3</pdfaid:part>" in xmp
        and "<pdfaid:conformance>B</pdfaid:conformance>" in xmp,
        "fx_fields": all(
            needle in xmp
            for needle in (
                "<fx:DocumentType>INVOICE</fx:DocumentType>",
                "<fx:DocumentFileName>factur-x.xml</fx:DocumentFileName>",
                "<fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>",
            )
        ),
        "af_entry": filespec is not None,
        "uf_entry": filespec is not None
        and filespec.get("/UF") == EMBEDDED_NAME,
        "subtype_xml": stream is not None
        and stream.get("/Subtype") == "/text/xml",
        "embedded_file": EMBEDDED_NAME in reader.attachments,
        "output_intent": bool(root.get("/OutputIntents")),
        "fonts_embedded": _fonts_embedded(reader),
    }
    status = "structure-pass" if all(checks.values()) else "structure-fail"

    conformance: dict = {"conformance": "unverified", "engine": None}
    verapdf = os.environ.get("VERAPDF_BIN")
    if verapdf:
        path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as fh:
                fh.write(payload)
                path = fh.name
            completed = subprocess.run(  # noqa: S603 - operator-configured bin
                [verapdf, "--format", "json", path],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            import json

            compliant = None
            try:
                report = json.loads(completed.stdout or "")
                jobs = report.get("report", {}).get("jobs", [])
                if jobs:
                    compliant = bool(jobs[0]["validationResult"]["compliant"])
            except (ValueError, KeyError, IndexError, TypeError):
                compliant = None
            conformance = {
                "conformance": (
                    "pass" if compliant else "fail"
                ) if compliant is not None else (
                    "pass" if completed.returncode == 0 else "fail"
                ),
                "engine": "verapdf",
                "output": (completed.stdout or "")[:4000],
            }
        except Exception as exc:  # noqa: BLE001
            conformance = {
                "conformance": "unverified",
                "engine": "verapdf",
                "reason": f"the configured validator could not run: {exc}",
            }
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    return {"status": status, "checks": checks, **conformance}


def audit(payload: bytes) -> dict:
    """The audit contract: it reports, it never raises.

    A structurally broken PDF (an undefined indirect resource, a malformed
    page tree) is a finding, not a 500 on the dry-run route.
    """
    try:
        return _audit(payload)
    except Exception as exc:  # noqa: BLE001 - the audit reports
        return {
            "status": "structure-fail",
            "checks": {},
            "conformance": "unverified",
            "reason": f"the PDF audit failed: {exc}",
        }
