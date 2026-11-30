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
        cls, db: AsyncSession, invoice_id: uuid.UUID
    ) -> tuple[bytes, EInvoice]:
        invoice = await db.get(Invoice, invoice_id)
        if invoice is None:
            raise InvoiceNotFoundError(str(invoice_id))

        # The CII document first: its refusals (unissued invoice, missing
        # BT-10, invalid content) are the reason a hybrid must not exist.
        document = await EInvoiceService.build(db, invoice_id, profile="facturx")
        cii = EInvoiceService.render(document, "cii")

        source = await cls._source_pdf(db, invoice)
        hybrid = cls._embed(source, cii, document.number, invoice.issue_date)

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
            embedded.checksum = ByteStringObject(hashlib.md5(cii).digest())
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
