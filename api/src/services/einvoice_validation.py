"""F64-2d — official EN 16931 validation with the vendored artefacts.

Two layers, exactly as the standard defines them:

- **XSD** syntax validation (`lxml`), per syntax, over the vendored schemas.
- **Schematron** business rules: the official compiled XSLT, executed with
  SaxonC-HE because it uses XSLT 2.0 functions that libxslt lacks.

The artefacts are pinned by ``SHA256SUMS`` and verified once per process. A
missing artefact is a deploy defect (500) — never a silent pass. A missing
Saxon wheel is reported as ``unavailable``: it is not a pass either, and the
report says so.
"""

from __future__ import annotations

import functools
import hashlib
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from anyio import to_thread
from lxml import etree
from sqlalchemy.ext.asyncio import AsyncSession

ARTEFACTS = Path(__file__).resolve().parent.parent / "einvoice_validation"


def _safe_xml_parser() -> etree.XMLParser:
    """A parser for untrusted documents: no DTD, no entities, no network."""
    return etree.XMLParser(
        resolve_entities=False,
        load_dtd=False,
        no_network=True,
        huge_tree=False,
    )


class UnsafeDocumentError(ValueError):
    """The document declares a DTD or entities; it is refused before Saxon."""


def _hardened_xml_text(payload: bytes) -> str:
    """The document as text for Saxon, parsed and proved free of a DTD.

    The XSD layer already parses untrusted bytes with :func:`_safe_xml_parser`,
    but the Schematron layer used to hand the raw bytes to
    ``processor.parse_xml(xml_text=...)``, i.e. to Saxon's own Xerces parser.
    A DOCTYPE with an internal subset (billion laughs) or an external entity
    (XXE/SSRF, local-file read) would then be processed by a parser this
    module does not control.

    So parse with the hardened parser first, REFUSE any DOCTYPE/entity
    declaration explicitly, and serialise the parsed tree: Saxon only ever
    sees the sanitiser's own output, never the caller's bytes.
    """
    try:
        document = etree.fromstring(payload, parser=_safe_xml_parser())
    except etree.XMLSyntaxError as exc:
        raise UnsafeDocumentError(
            f"the document is not well-formed XML: {exc}"
        ) from exc
    if document.getroottree().docinfo.doctype:
        raise UnsafeDocumentError(
            "an e-invoice never needs a DOCTYPE; the document was refused"
        )
    # With resolve_entities=False a declared entity survives as a reference
    # node; there can be none without a DOCTYPE, but never hand one on.
    if next(document.iter(etree.Entity), None) is not None:
        raise UnsafeDocumentError(
            "an e-invoice never declares XML entities; the document was refused"
        )
    return etree.tostring(
        document, encoding="utf-8", xml_declaration=True
    ).decode("utf-8")


_SCHEMA_FILES = {
    "cii": ARTEFACTS
    / "cii/CII/uncefact/data/standard/CrossIndustryInvoice_100pD16B.xsd",
    "ubl": ARTEFACTS / "ubl/maindoc/UBL-Invoice-2.1.xsd",
}
_XSLT_FILES = {
    "cii": ARTEFACTS / "xslt/EN16931-CII-validation.xslt",
    "ubl": ARTEFACTS / "xslt/EN16931-UBL-validation.xslt",
}
SVRL_NS = {"svrl": "http://purl.oclc.org/dsdl/svrl"}


class ValidationArtefactError(Exception):
    """A vendored artefact is missing or has changed (a deploy defect)."""

    status_code = 500
    code = "validation_artefact_missing"

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


@dataclass
class OfficialValidation:
    status: str  # pass | fail | unverified
    syntax: str
    profile: str
    xsd: dict[str, Any] = field(default_factory=dict)
    schematron: dict[str, Any] = field(default_factory=dict)

    @property
    def valid(self) -> Optional[bool]:
        if self.status == "unverified":
            return None
        return self.status == "pass"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "status": self.status,
            "syntax": self.syntax,
            "profile": self.profile,
            "xsd": self.xsd,
            "schematron": self.schematron,
        }


_lock = threading.Lock()
#: The Saxon processor is not thread-safe, so one transform runs at a time.
#: A caller that cannot get the lock within this window is told the validator
#: is busy instead of queueing a worker thread behind an unbounded transform.
_LOCK_TIMEOUT_SECONDS = 10.0
#: One generated document is far below this; the cap bounds the XML parser
#: and the XSLT transform before either touches a pathological input.
MAX_VALIDATION_BYTES = 10 * 1024 * 1024
_schemas: dict[str, etree.XMLSchema] = {}
_saxon: dict[str, tuple[Any, Any]] = {}
_verified = False


def _verify_artefacts() -> None:
    """Hash every vendored file once per process."""
    global _verified
    if _verified:
        return
    sums = ARTEFACTS / "SHA256SUMS"
    if not sums.exists():
        raise ValidationArtefactError(
            "the validation artefacts have no SHA256SUMS manifest"
        )
    listed: set[Path] = set()
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, path = line.split(None, 1)
        relative = path.strip()
        if relative.startswith("./"):
            relative = relative[2:]
        if relative.startswith("/") or ".." in Path(relative).parts:
            raise ValidationArtefactError(
                f"validation artefact path {path.strip()!r} escapes the tree"
            )
        target = ARTEFACTS / relative
        listed.add(target.resolve())
        if not target.exists():
            raise ValidationArtefactError(
                f"validation artefact {path.strip()} is missing"
            )
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != digest:
            raise ValidationArtefactError(
                f"validation artefact {path.strip()} does not match its "
                "pinned SHA-256"
            )
    present = {
        path.resolve()
        for path in ARTEFACTS.rglob("*")
        if path.is_file() and path.name not in {"SHA256SUMS", "PROVENANCE.md"}
    }
    if present != listed:
        extra = sorted(str(p) for p in present - listed)
        raise ValidationArtefactError(
            "validation artefact tree holds unlisted files: "
            + ", ".join(extra[:5])
        )
    _verified = True


def _schema(syntax: str) -> etree.XMLSchema:
    path = _SCHEMA_FILES.get(syntax)
    if path is None or not path.exists():
        raise ValidationArtefactError(
            f"no vendored XSD for syntax {syntax!r}"
        )
    with _lock:
        schema = _schemas.get(syntax)
        if schema is None:
            try:
                schema = etree.XMLSchema(etree.parse(str(path)))
            except etree.XMLSchemaParseError as exc:
                raise ValidationArtefactError(
                    f"the vendored XSD for {syntax} does not compile: {exc}"
                ) from exc
            _schemas[syntax] = schema
    return schema


def _saxon_executable(syntax: str) -> tuple[Any, Any]:
    path = _XSLT_FILES.get(syntax)
    if path is None or not path.exists():
        raise ValidationArtefactError(
            f"no vendored Schematron for syntax {syntax!r}"
        )
    with _lock:
        cached = _saxon.get(syntax)
        if cached is not None:
            return cached
        from saxonche import PySaxonProcessor

        processor = PySaxonProcessor(license=False)
        xslt = processor.new_xslt30_processor()
        executable = xslt.compile_stylesheet(stylesheet_file=str(path))
        if executable is None:
            raise ValidationArtefactError(
                f"the vendored Schematron for {syntax} does not compile"
            )
        _saxon[syntax] = (processor, executable)
        return processor, executable


class EInvoiceValidationService:
    """Run the official XSD and Schematron over a generated document."""

    @classmethod
    async def validate(
        cls,
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        syntax: str = "cii",
        profile: str = "en16931",
        entity_id: Optional[uuid.UUID] = None,
    ) -> OfficialValidation:
        from src.services.e_invoice import EInvoiceService

        # ``assemble``, not ``build``: the official layers report on the
        # document as generated, and the Python-rule gate is what the
        # dry-run already answers. Calling build here made dry_run a 422 on
        # exactly the invoices it exists to diagnose.
        #
        # ``entity_id`` is the caller's resolved book scope and is handed to
        # the invoice read: a foreign invoice raises ``EInvoiceNotFoundError``
        # exactly like a missing one, so the XSD/Schematron report never
        # echoes another company's parties and totals. ``None`` keeps the
        # historic unscoped read for the legacy single-company/direct caller;
        # an HTTP route always passes its scope. The keyword is omitted (not
        # passed as None) when unscoped, so that legacy call keeps exactly the
        # shape it always had.
        assemble_kwargs: dict[str, Any] = {"profile": profile}
        if entity_id is not None:
            assemble_kwargs["entity_id"] = entity_id
        document = await EInvoiceService.assemble(
            db, invoice_id, **assemble_kwargs
        )
        payload = EInvoiceService.render(document, syntax)

        # XSD compilation/validation and the Saxon Schematron transform are
        # CPU-bound and run for seconds on a real invoice.  Executed inline
        # they blocked the event loop for every other request in the process;
        # ``validate_payload`` is synchronous and thread-safe (its locks guard
        # the shared schema/processor), so it runs in a worker thread while the
        # loop keeps serving.  The route still awaits one coroutine and its
        # answer is unchanged.
        return await to_thread.run_sync(
            functools.partial(
                cls.validate_payload, payload, syntax=syntax, profile=profile
            )
        )

    @classmethod
    def validate_payload(
        cls, payload: bytes, *, syntax: str, profile: str = "en16931"
    ) -> OfficialValidation:
        if len(payload) > MAX_VALIDATION_BYTES:
            return OfficialValidation(
                status="fail",
                syntax=syntax,
                profile=profile,
                xsd={
                    "status": "fail",
                    "errors": [
                        {
                            "source": "xsd",
                            "message": (
                                "document exceeds the validation size limit "
                                f"({MAX_VALIDATION_BYTES} bytes)"
                            ),
                        }
                    ],
                },
                schematron={"status": "unavailable", "reason": "not run"},
            )
        _verify_artefacts()
        xsd = cls._xsd(payload, syntax)
        schematron = cls._schematron(payload, syntax)

        if schematron["status"] == "unavailable":
            status = "unverified" if xsd["status"] == "pass" else "fail"
        elif xsd["status"] == "pass" and schematron["status"] == "pass":
            status = "pass"
        else:
            status = "fail"
        return OfficialValidation(
            status=status,
            syntax=syntax,
            profile=profile,
            xsd=xsd,
            schematron=schematron,
        )

    @staticmethod
    def _xsd(payload: bytes, syntax: str) -> dict[str, Any]:
        schema = _schema(syntax)
        try:
            document = etree.fromstring(payload, parser=_safe_xml_parser())
        except etree.XMLSyntaxError as exc:
            return {
                "status": "fail",
                "errors": [{"source": "xsd", "message": str(exc)}],
            }
        if not _lock.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
            return {
                "status": "unavailable",
                "reason": "another document is being validated; retry shortly",
            }
        try:
            ok = schema.validate(document)
            log = list(schema.error_log)
        finally:
            _lock.release()
        errors = [
            {
                "source": "xsd",
                "message": entry.message,
                "line": entry.line,
                "column": entry.column,
            }
            for entry in log[:100]
        ]
        return {"status": "pass" if ok else "fail", "errors": errors}

    @classmethod
    def _schematron(cls, payload: bytes, syntax: str) -> dict[str, Any]:
        try:
            processor, executable = _saxon_executable(syntax)
        except ImportError:
            return {
                "status": "unavailable",
                "violations": [],
                "reason": "saxonche is not installed",
            }
        # Harden the bytes BEFORE Saxon: parse with the same no-DTD/no-entity
        # parser the XSD layer uses and refuse any DOCTYPE/entity outright.
        # The engine then receives the sanitiser's own serialisation, so the
        # Xerces parser inside Saxon never owns an untrusted DTD.
        try:
            xml_text = _hardened_xml_text(payload)
        except UnsafeDocumentError as exc:
            return {
                "status": "fail",
                "violations": [
                    {
                        "source": "schematron",
                        "rule": None,
                        "flag": "fatal",
                        "message": str(exc),
                        "location": None,
                    }
                ],
            }
        if not _lock.acquire(timeout=_LOCK_TIMEOUT_SECONDS):
            return {
                "status": "unavailable",
                "reason": "another document is being validated; retry shortly",
            }
        try:
            try:
                node = processor.parse_xml(xml_text=xml_text)
                svrl = executable.transform_to_string(xdm_node=node)
            except Exception as exc:  # noqa: BLE001 - Saxon refusal
                return {
                    "status": "fail",
                    "violations": [
                        {
                            "source": "schematron",
                            "rule": None,
                            "flag": "fatal",
                            "message": f"the document could not be evaluated: {exc}",
                            "location": None,
                        }
                    ],
                }
        finally:
            _lock.release()
        if not svrl:
            return {
                "status": "fail",
                "violations": [
                    {
                        "source": "schematron",
                        "rule": None,
                        "flag": "fatal",
                        "message": "the Schematron produced no report",
                        "location": None,
                    }
                ],
            }
        root = etree.fromstring(svrl.encode("utf-8"), parser=_safe_xml_parser())
        violations = []
        for failed in root.findall(".//svrl:failed-assert", SVRL_NS):
            text = failed.findtext("svrl:text", namespaces=SVRL_NS) or ""
            violations.append(
                {
                    "source": "schematron",
                    "rule": failed.get("id"),
                    "flag": failed.get("flag"),
                    "message": " ".join(text.split()),
                    "location": failed.get("location"),
                }
            )
        return {
            "status": "fail" if violations else "pass",
            "violations": violations,
        }
