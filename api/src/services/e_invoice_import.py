"""Supplier e-invoice import — a supplier's UBL/CII becomes a DRAFT bill.

Contract F64-2b. The document is parsed, its arithmetic is recomputed, and only
then is a draft transaction created: nothing is posted, so the existing approval
gate still decides what reaches the books.

Refusals are named, and the document's own figures are never "corrected". The
expense account is the caller's, because a line description cannot tell us which
account it belongs to. Reverse charge, credit notes and foreign currency are
refused rather than half-implemented.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException, DTDForbidden
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.services.e_invoice import amount as format_amount
from src.services.e_invoice import rate as format_rate
from src.validators.transaction import MAX_POSTINGS_PER_TRANSACTION

UBL_NS = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
CAC_NS = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
CBC_NS = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"

CII_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
CII_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
CII_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"

MAX_BYTES = 5 * 1024 * 1024
SUPPORTED_CATEGORIES = {"S", "Z", "E"}

#: The draft this importer builds has one posting per line plus at most a VAT
#: leg and a creditor leg, and TransactionCreate bounds the whole list.  A
#: longer document can never become a single draft, so it is refused by name
#: here instead of failing later inside the journal validator.
MAX_IMPORT_LINES = MAX_POSTINGS_PER_TRANSACTION - 2

#: A real figure from a supplier document never needs more than this many
#: characters.  Refusing longer text before ``Decimal()`` keeps the parser
#: from spending unbounded time on a multi-megabyte numeral.
MAX_NUMBER_TEXT_CHARS = 64

#: ``Decimal.adjusted()`` is the exponent of the most significant digit, and
#: reading it is O(1).  These bounds are checked BEFORE any ``int()`` or
#: arithmetic: ``Decimal("1E+1000000000")`` is finite and integral, so the
#: old "is it integral?" test passed it and ``int()`` then tried to
#: materialise a billion-digit integer.  1E12 major units (a trillion) is
#: already far beyond any supplier invoice.
MAX_AMOUNT_ADJUSTED = 12
#: Quantities above a billion units are not a bill line.
MAX_QUANTITY_ADJUSTED = 9
#: 100.00 has ``adjusted() == 2``; anything larger cannot be <= 100%.
MAX_RATE_ADJUSTED = 2


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class EInvoiceImportError(Exception):
    status_code = 422
    code = "e_invoice_import_error"

    def __init__(self, message: str, violations: Optional[list[dict]] = None) -> None:
        self.message = message
        self.violations = violations or []
        super().__init__(message)


class ImportUnsupportedError(EInvoiceImportError):
    code = "e_invoice_import_unsupported"


class ImportNotAnInvoiceError(EInvoiceImportError):
    code = "e_invoice_import_not_an_invoice"


class ImportReverseChargeError(EInvoiceImportError):
    code = "e_invoice_import_reverse_charge_unsupported"


class ImportFxRateRequiredError(EInvoiceImportError):
    """F64-3: a foreign supplier document needs the caller's rate."""

    code = "fx_rate_required"


class ImportFxRateInvalidError(EInvoiceImportError):
    """F64-3: a supplied rate is zero, negative, junk or too fine."""

    code = "fx_rate_invalid"


class ImportUnsafeError(EInvoiceImportError):
    code = "e_invoice_import_unsafe"


class ImportArithmeticError(EInvoiceImportError):
    code = "e_invoice_import_arithmetic"


class ImportDuplicateError(EInvoiceImportError):
    status_code = 409
    code = "e_invoice_import_duplicate"


class ImportSupplierUnknownError(EInvoiceImportError):
    code = "e_invoice_import_supplier_unknown"

    def __init__(self, name: str, candidates: list[str]) -> None:
        self.candidates = candidates
        message = (
            f"No supplier matches {name!r} exactly. "
            + (
                "Candidates: " + ", ".join(candidates) + ". "
                if candidates
                else ""
            )
            + "Choose one, or pass create_supplier=true to add it from the document."
        )
        super().__init__(message)


class ImportAccountError(EInvoiceImportError):
    code = "e_invoice_import_account_invalid"


class ImportNoEntityError(EInvoiceImportError):
    code = "e_invoice_import_no_entity"


class ImportAllowancesError(EInvoiceImportError):
    code = "e_invoice_import_allowances_unsupported"


class ImportWrongBuyerError(EInvoiceImportError):
    code = "e_invoice_import_wrong_buyer"


# ---------------------------------------------------------------------------
# The parsed document
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SupplierLine:
    description: str
    quantity: Decimal
    unit_price: int
    net: int
    category: str
    rate_bp: int
    tax: int


@dataclass(frozen=True)
class SupplierDocument:
    syntax: str
    number: str
    issue_date: date
    due_date: Optional[date]
    currency: str
    supplier_name: str
    supplier_vat: Optional[str]
    supplier_street: Optional[str]
    supplier_city: Optional[str]
    supplier_postcode: Optional[str]
    supplier_country: Optional[str]
    buyer_name: str
    buyer_vat: Optional[str]
    lines: tuple[SupplierLine, ...]
    line_total: int
    tax_exclusive: int
    tax_total: int
    grand_total: int


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _shown(text: str, limit: int = 48) -> str:
    """A bounded rendering of attacker-supplied text for an error message."""
    return repr(text if len(text) <= limit else text[:limit] + "…")


def _bounded_decimal(
    text: Optional[str], field: str, *, max_adjusted: int
) -> Decimal:
    """A finite Decimal whose magnitude is bounded before it is used.

    The bound is applied to ``Decimal.adjusted()``, not to the digits, so a
    short exponent form such as ``1E+1000000000`` is refused in O(1) instead
    of being expanded by ``int()``/arithmetic into a huge integer.
    """
    if text is None or not text.strip():
        raise ImportArithmeticError(f"{field} is missing")
    raw = text.strip()
    if len(raw) > MAX_NUMBER_TEXT_CHARS:
        raise ImportArithmeticError(
            f"{field} {_shown(raw)} is longer than "
            f"{MAX_NUMBER_TEXT_CHARS} characters"
        )
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise ImportArithmeticError(f"{field} {_shown(raw)} is not a decimal") from exc
    if not value.is_finite():
        raise ImportArithmeticError(f"{field} {_shown(raw)} is not a finite amount")
    if abs(value.adjusted()) > max_adjusted:
        raise ImportArithmeticError(
            f"{field} {_shown(raw)} is outside the supported magnitude"
        )
    return value


def _pence(text: Optional[str], field: str) -> int:
    """A document amount as integer pence; more than 2 decimals is refused."""
    raw = text.strip() if text else ""
    value = _bounded_decimal(raw, field, max_adjusted=MAX_AMOUNT_ADJUSTED)
    scaled = value * 100
    if scaled != scaled.to_integral_value():
        raise ImportArithmeticError(f"{field} {_shown(raw)} has more than 2 decimals")
    return int(scaled)


def _decimal(text: Optional[str], field: str) -> Decimal:
    return _bounded_decimal(text, field, max_adjusted=MAX_QUANTITY_ADJUSTED)


def _date(text: Optional[str], field: str, *, fmt: str = "%Y-%m-%d") -> date:
    if text is None or not text.strip():
        raise ImportArithmeticError(f"{field} is missing")
    try:
        return datetime.strptime(text.strip(), fmt).date()
    except ValueError as exc:
        raise ImportArithmeticError(
            f"{field} {text!r} is not a {fmt} date"
        ) from exc





MAX_RATE_BP = 10_000  # 100.00% — a VAT rate above 100% is not a real rate


def _rate_bp(text: Optional[str], field: str = "line VAT rate") -> int:
    """Parse a VAT rate percentage into basis points, or refuse by name.

    The magnitude is checked BEFORE ``int()``: the range cap alone used to
    run after the conversion, so ``1E+1000000000`` was expanded into a huge
    integer before it could be rejected.
    """
    if not text:
        return 0
    raw = text.strip()
    if len(raw) > MAX_NUMBER_TEXT_CHARS:
        raise ImportArithmeticError(
            f"{field} {_shown(raw)} is not a usable percentage"
        )
    try:
        value = Decimal(raw)
        if not value.is_finite():
            raise InvalidOperation
        # Rates below 0.01% are meaningless but harmless (the int conversion
        # is tiny); only an oversized exponent can expand before int().
        if value.adjusted() > MAX_RATE_ADJUSTED:
            raise ImportArithmeticError(
                f"{field} {_shown(raw)} is outside 0-100%"
            )
        rate_bp = int((value * 100).to_integral_value())
    except (InvalidOperation, ValueError) as exc:
        raise ImportArithmeticError(
            f"{field} {_shown(raw)} is not a usable percentage"
        ) from exc
    if rate_bp < 0 or rate_bp > MAX_RATE_BP:
        raise ImportArithmeticError(
            f"{field} {_shown(raw)} is outside 0-100%"
        )
    return rate_bp

def _derived_line_tax(net: int, category: str, rate_bp: int) -> int:
    """BT-152 derived from the line's category and rate.

    UBL-CR-561 and CII-SR-182 forbid the per-line syntax elements this
    importer used to require, so a document generated by this ledger carries
    the line VAT only implicitly. Explicit values still win when present.
    """
    if category in {"Z", "E", "O", "AE", "K", "G"} or rate_bp == 0:
        return 0
    # Floored, matching tax_rate_service.tax_from_net: the ledger stores the
    # floored tax, so a half-up derivation would disagree with the document's
    # own totals on a fraction-of-a-penny line.
    return net * rate_bp // 10000


def _text(root: ET.Element, path: str, ns: dict) -> Optional[str]:
    element = root.find(path, ns)
    return None if element is None else element.text


# ---------------------------------------------------------------------------
# UBL
# ---------------------------------------------------------------------------


def _parse_ubl(root: ET.Element) -> SupplierDocument:
    ns = {"": UBL_NS, "cac": CAC_NS, "cbc": CBC_NS}
    type_code = (_text(root, "cbc:InvoiceTypeCode", ns) or "").strip()
    if type_code != "380":
        raise ImportNotAnInvoiceError(
            f"invoice type code {type_code} is not a commercial invoice (380); "
            "a credit note is not a bill"
        )

    number = (_text(root, "cbc:ID", ns) or "").strip()
    if not number:
        raise ImportArithmeticError("the invoice number (BT-1) is missing")
    issue = _date(_text(root, "cbc:IssueDate", ns), "issue date")
    due_text = _text(root, "cbc:DueDate", ns)
    due = _date(due_text, "due date") if due_text else None
    currency = (_text(root, "cbc:DocumentCurrencyCode", ns) or "").strip().upper()

    supplier = root.find("cac:AccountingSupplierParty/cac:Party", ns)
    buyer = root.find("cac:AccountingCustomerParty/cac:Party", ns)
    if supplier is None:
        raise ImportArithmeticError("the supplier party is missing")

    def party_name(party: Optional[ET.Element]) -> str:
        if party is None:
            return ""
        name = _text(party, "cac:PartyName/cbc:Name", ns)
        if not name:
            name = _text(party, "cac:PartyLegalEntity/cbc:RegistrationName", ns)
        return (name or "").strip()

    def party_vat(party: Optional[ET.Element]) -> Optional[str]:
        if party is None:
            return None
        vat = _text(party, "cac:PartyTaxScheme/cbc:CompanyID", ns)
        return vat.strip() if vat and vat.strip() else None

    def party_address(party: Optional[ET.Element]) -> tuple:
        if party is None:
            return (None, None, None, None)
        addr = party.find("cac:PostalAddress", ns)
        if addr is None:
            return (None, None, None, None)
        return (
            _text(addr, "cbc:StreetName", ns),
            _text(addr, "cbc:CityName", ns),
            _text(addr, "cbc:PostalZone", ns),
            _text(addr, "cac:Country/cbc:IdentificationCode", ns),
        )

    lines: list[SupplierLine] = []
    for element in root.findall("cac:InvoiceLine", ns):
        category = (_text(element, "cac:Item/cac:ClassifiedTaxCategory/cbc:ID", ns) or "").strip()
        rate_text = _text(element, "cac:Item/cac:ClassifiedTaxCategory/cbc:Percent", ns)
        rate_bp = _rate_bp(rate_text)
        net = _pence(_text(element, "cbc:LineExtensionAmount", ns), "line net")
        tax_text = _text(element, "cac:TaxTotal/cbc:TaxAmount", ns)
        tax = (
            _pence(tax_text, "line VAT")
            if tax_text
            else _derived_line_tax(net, category, rate_bp)
        )
        lines.append(
            SupplierLine(
                description=(_text(element, "cac:Item/cbc:Name", ns) or "").strip(),
                quantity=_decimal(
                    _text(element, "cbc:InvoicedQuantity", ns), "line quantity"
                ),
                unit_price=_pence(
                    _text(element, "cac:Price/cbc:PriceAmount", ns), "unit price"
                ),
                net=net,
                category=category,
                rate_bp=rate_bp,
                tax=tax,
            )
        )

    if root.find("cac:AllowanceCharge", ns) is not None or any(
        line.find("cac:AllowanceCharge", ns) is not None
        for line in root.findall("cac:InvoiceLine", ns)
    ):
        raise ImportAllowancesError(
            "the document carries allowances or charges; this importer does not "
            "allocate them, and importing without them would misstate the bill"
        )

    totals = root.find("cac:LegalMonetaryTotal", ns)
    if totals is None:
        raise ImportArithmeticError("the monetary total is missing")
    line_total = _pence(
        _text(totals, "cbc:LineExtensionAmount", ns), "line extension total"
    )
    tax_exclusive = _pence(
        _text(totals, "cbc:TaxExclusiveAmount", ns), "tax exclusive total"
    )
    grand_total = _pence(_text(totals, "cbc:TaxInclusiveAmount", ns), "tax inclusive total")
    tax_total = _pence(_text(root, "cac:TaxTotal/cbc:TaxAmount", ns), "tax total")

    street, city, postcode, country = party_address(supplier)
    return SupplierDocument(
        syntax="ubl",
        number=number,
        issue_date=issue,
        due_date=due,
        currency=currency,
        supplier_name=party_name(supplier),
        supplier_vat=party_vat(supplier),
        supplier_street=street,
        supplier_city=city,
        supplier_postcode=postcode,
        supplier_country=country,
        buyer_name=party_name(buyer),
        buyer_vat=party_vat(buyer),
        lines=tuple(lines),
        line_total=line_total,
        tax_exclusive=tax_exclusive,
        tax_total=tax_total,
        grand_total=grand_total,
    )


# ---------------------------------------------------------------------------
# CII
# ---------------------------------------------------------------------------


def _parse_cii(root: ET.Element) -> SupplierDocument:
    ns = {"rsm": CII_RSM, "ram": CII_RAM, "udt": CII_UDT}
    type_code = (_text(root, "rsm:ExchangedDocument/ram:TypeCode", ns) or "").strip()
    if type_code != "380":
        raise ImportNotAnInvoiceError(
            f"document type code {type_code} is not a commercial invoice (380)"
        )
    number = (_text(root, "rsm:ExchangedDocument/ram:ID", ns) or "").strip()
    if not number:
        raise ImportArithmeticError("the invoice number (BT-1) is missing")
    issue = _date(
        _text(
            root,
            "rsm:ExchangedDocument/ram:IssueDateTime/udt:DateTimeString",
            ns,
        ),
        "issue date",
        fmt="%Y%m%d",
    )
    due_text = _text(
        root,
        "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement/"
        "ram:SpecifiedTradePaymentTerms/ram:DueDateDateTime/udt:DateTimeString",
        ns,
    )
    due = _date(due_text, "due date", fmt="%Y%m%d") if due_text else None

    transaction = root.find("rsm:SupplyChainTradeTransaction", ns)
    if transaction is None:
        raise ImportArithmeticError("the trade transaction is missing")
    agreement = transaction.find("ram:ApplicableHeaderTradeAgreement", ns)
    settlement = transaction.find("ram:ApplicableHeaderTradeSettlement", ns)
    if agreement is None or settlement is None:
        raise ImportArithmeticError("the trade agreement or settlement is missing")
    currency = (_text(settlement, "ram:InvoiceCurrencyCode", ns) or "").strip().upper()

    def party(element: Optional[ET.Element]) -> tuple[str, Optional[str], tuple]:
        if element is None:
            return ("", None, (None, None, None, None))
        name = (_text(element, "ram:Name", ns) or "").strip()
        vat = _text(element, "ram:SpecifiedTaxRegistration/ram:ID", ns)
        address = element.find("ram:PostalTradeAddress", ns)
        details = (None, None, None, None)
        if address is not None:
            details = (
                _text(address, "ram:LineOne", ns),
                _text(address, "ram:CityName", ns),
                _text(address, "ram:PostcodeCode", ns),
                _text(address, "ram:CountryID", ns),
            )
        return (name, vat.strip() if vat and vat.strip() else None, details)

    supplier_name, supplier_vat, supplier_address = party(
        agreement.find("ram:SellerTradeParty", ns)
    )
    buyer_name, buyer_vat, _ = party(agreement.find("ram:BuyerTradeParty", ns))

    if settlement.find("ram:SpecifiedTradeAllowanceCharge", ns) is not None or any(
        item.find(
            "ram:SpecifiedLineTradeSettlement/ram:SpecifiedTradeAllowanceCharge", ns
        )
        is not None
        for item in transaction.findall("ram:IncludedSupplyChainTradeLineItem", ns)
    ):
        raise ImportAllowancesError(
            "the document carries allowances or charges; this importer does not "
            "allocate them, and importing without them would misstate the bill"
        )

    lines: list[SupplierLine] = []
    for element in transaction.findall("ram:IncludedSupplyChainTradeLineItem", ns):
        net = _pence(
            _text(
                element,
                "ram:SpecifiedLineTradeSettlement/"
                "ram:SpecifiedTradeSettlementLineMonetarySummation/"
                "ram:LineTotalAmount",
                ns,
            ),
            "line net",
        )
        tax_element = element.find(
            "ram:SpecifiedLineTradeSettlement/ram:ApplicableTradeTax", ns
        )
        category = ""
        rate_bp = 0
        tax = 0
        if tax_element is not None:
            category = (_text(tax_element, "ram:CategoryCode", ns) or "").strip()
            rate_text = _text(tax_element, "ram:RateApplicablePercent", ns)
            if rate_text:
                rate_bp = _rate_bp(rate_text)
            tax_amount = _text(tax_element, "ram:CalculatedAmount", ns)
            tax = (
                _pence(tax_amount, "line VAT")
                if tax_amount
                else _derived_line_tax(net, category, rate_bp)
            )
        lines.append(
            SupplierLine(
                description=(
                    _text(element, "ram:SpecifiedTradeProduct/ram:Name", ns) or ""
                ).strip(),
                quantity=_decimal(
                    _text(
                        element,
                        "ram:SpecifiedLineTradeDelivery/ram:BilledQuantity",
                        ns,
                    ),
                    "line quantity",
                ),
                unit_price=_pence(
                    _text(
                        element,
                        "ram:SpecifiedLineTradeAgreement/"
                        "ram:NetPriceProductTradePrice/ram:ChargeAmount",
                        ns,
                    ),
                    "unit price",
                ),
                net=net,
                category=category,
                rate_bp=rate_bp,
                tax=tax,
            )
        )

    summation = settlement.find(
        "ram:SpecifiedTradeSettlementHeaderMonetarySummation", ns
    )
    if summation is None:
        raise ImportArithmeticError("the monetary summation is missing")
    line_total = _pence(_text(summation, "ram:LineTotalAmount", ns), "line total")
    tax_exclusive = _pence(
        _text(summation, "ram:TaxBasisTotalAmount", ns), "tax basis"
    )
    grand_total = _pence(_text(summation, "ram:GrandTotalAmount", ns), "grand total")
    tax_total = _pence(_text(summation, "ram:TaxTotalAmount", ns), "tax total")

    street, city, postcode, country = supplier_address
    return SupplierDocument(
        syntax="cii",
        number=number,
        issue_date=issue,
        due_date=due,
        currency=currency,
        supplier_name=supplier_name,
        supplier_vat=supplier_vat,
        supplier_street=street,
        supplier_city=city,
        supplier_postcode=postcode,
        supplier_country=country,
        buyer_name=buyer_name,
        buyer_vat=buyer_vat,
        lines=tuple(lines),
        line_total=line_total,
        tax_exclusive=tax_exclusive,
        tax_total=tax_total,
        grand_total=grand_total,
    )


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class EInvoiceImportService:
    """Parse, verify, and turn a supplier's e-invoice into a draft bill."""

    # -- parsing --------------------------------------------------------

    @classmethod
    def parse(cls, payload: bytes) -> SupplierDocument:
        if len(payload) > MAX_BYTES:
            raise ImportUnsafeError(
                f"the document is {len(payload)} bytes; the limit is {MAX_BYTES}"
            )
        # M1 — the old guard was a byte substring test, which a UTF-16 document
        # (or any encoding the byte scan cannot see) walked straight past.
        # Forbid the DTD in the PARSER: it decodes the document first, so the
        # policy applies to every encoding defusedxml accepts.
        try:
            root = SafeET.fromstring(payload, forbid_dtd=True)
        except DTDForbidden as exc:
            raise ImportUnsafeError(
                "an e-invoice never needs a DOCTYPE; the document was refused"
            ) from exc
        except (ET.ParseError, DefusedXmlException) as exc:
            raise ImportUnsupportedError(f"the XML does not parse: {exc}") from exc

        tag = root.tag
        if tag == f"{{{UBL_NS}}}Invoice":
            document = _parse_ubl(root)
        elif tag == f"{{{CII_RSM}}}CrossIndustryInvoice":
            document = _parse_cii(root)
        else:
            raise ImportUnsupportedError(
                f"root element {tag!r} is not a UBL Invoice or a CII "
                "CrossIndustryInvoice"
            )

        cls._verify(document)
        return document

    @classmethod
    def _verify(cls, document: SupplierDocument) -> None:
        if len(document.lines) > MAX_IMPORT_LINES:
            raise ImportUnsupportedError(
                f"the document has {len(document.lines)} lines; one imported "
                f"bill is limited to {MAX_IMPORT_LINES} (the journal-entry "
                "posting cap, including the VAT and creditor legs)"
            )

        violations: list[dict] = []

        def bad(rule: str, bt: str, message: str) -> None:
            violations.append({"rule": rule, "bt": bt, "message": message})

        if not document.lines:
            bad("BG-25", "BG-25", "the invoice has no lines")
        if not document.supplier_name:
            bad("BR-06", "BT-27", "the supplier has no name")
        if not document.currency:
            bad("BR-04", "BT-5", "the document has no currency")

        line_sum = 0
        tax_sum = 0
        for index, line in enumerate(document.lines, start=1):
            if line.quantity <= 0:
                bad(
                    "BR-22", "BT-129",
                    f"line {index} has quantity {line.quantity}",
                )
            if line.unit_price < 0:
                bad(
                    "BR-23", "BT-146",
                    f"line {index} has a negative unit price",
                )
            if line.category not in SUPPORTED_CATEGORIES:
                if line.category == "AE":
                    raise ImportReverseChargeError(
                        "the document carries a reverse-charge line (AE); "
                        "purchase-side reverse charge is not modelled yet"
                    )
                raise ImportUnsupportedError(
                    f"line {index} carries VAT category {line.category!r}; this "
                    "system reads S, Z and E"
                )
            expected_net = line.quantity * line.unit_price
            if abs(expected_net - line.net) > 1:
                bad(
                    "BR-22", "BT-131",
                    f"line {index} net {format_amount(line.net)} is not "
                    f"{line.quantity} × {format_amount(line.unit_price)}",
                )
            if line.net <= 0:
                bad(
                    "BR-22", "BT-131",
                    f"line {index} has no value ({format_amount(line.net)})",
                )
            if line.category == "S" and line.rate_bp <= 0:
                bad(
                    "BR-S-05", "BT-152",
                    f"line {index} is standard rated but names no VAT rate",
                )
            if line.category == "S" and line.rate_bp > 0:
                expected_tax = int((line.net * line.rate_bp) // 10_000)
                if line.tax not in (expected_tax, expected_tax + 1):
                    bad(
                        "BR-CO-17", "BT-117",
                        f"line {index} VAT {format_amount(line.tax)} does not "
                        f"match {format_amount(line.net)} at "
                        f"{format_rate(line.rate_bp)}%",
                    )
            elif line.category in {"Z", "E"} and line.tax != 0:
                bad(
                    "BR-Z-08", "BT-117",
                    f"line {index} is {line.category} but carries VAT",
                )
            line_sum += line.net
            tax_sum += line.tax

        if line_sum != document.line_total:
            bad(
                "BR-CO-10", "BT-106",
                f"the line sum {format_amount(line_sum)} is not the document's "
                f"{format_amount(document.line_total)}",
            )
        if tax_sum != document.tax_total:
            bad(
                "BR-CO-15", "BT-110",
                f"the line VAT sums to {format_amount(tax_sum)}, the document "
                f"says {format_amount(document.tax_total)}",
            )
        if document.tax_exclusive != document.line_total:
            bad(
                "BR-CO-13", "BT-109",
                f"the tax-exclusive total {format_amount(document.tax_exclusive)} "
                f"is not the line total {format_amount(document.line_total)}: the "
                "document carries an allowance or charge this importer cannot "
                "allocate",
            )
        if document.grand_total != document.tax_exclusive + document.tax_total:
            bad(
                "BR-CO-15", "BT-112",
                f"the grand total {format_amount(document.grand_total)} is not "
                f"{format_amount(document.tax_exclusive)} + "
                f"{format_amount(document.tax_total)}",
            )
        if violations:
            raise ImportArithmeticError(
                "the supplier's document does not add up: "
                + "; ".join(v["message"] for v in violations),
                violations=violations,
            )

    # -- importing ------------------------------------------------------

    @classmethod
    async def import_document(
        cls,
        db: AsyncSession,
        payload: bytes,
        *,
        expense_account_code: str,
        create_supplier: bool = False,
        exchange_rate: str | None = None,
    ):
        from src.services import fx
        from src.services.document_service import DocumentService
        from src.services.entity_service import get_active_entity
        from src.services.orchestrator import _find_duplicate_document
        from src.services.transaction_service import TransactionService
        from src.validators.transaction import PostingCreate, TransactionCreate

        document = cls.parse(payload)
        try:
            entity = await get_active_entity(db)
        except Exception as exc:  # noqa: BLE001 — AmbiguousEntityError et al.
            raise ImportNoEntityError(
                "the books cannot be resolved to one entity: " + str(exc)
            ) from exc
        if entity is None:
            raise ImportNoEntityError(
                "no active entity: an imported bill must book to one company"
            )

        # The document must be addressed to THIS company: a supplier who sends
        # another group company's invoice must not land in this ledger.
        entity_vat = cls._normalise_vat(getattr(entity, "vat_number", None))
        document_vat = cls._normalise_vat(document.buyer_vat)
        if entity_vat and document_vat and entity_vat != document_vat:
            raise ImportWrongBuyerError(
                f"the invoice is addressed to VAT {document.buyer_vat}, but this "
                f"entity is {getattr(entity, 'vat_number', None)}; refusing to "
                "book someone else's invoice"
            )

        entity_currency = (entity.currency or "GBP").upper()
        # F64-3: the supplier's document carries amounts, not a rate. A
        # foreign bill therefore imports only with the caller's rate; the
        # journal it drafts posts in the entity's base currency.
        try:
            rate_e8 = fx.parse_rate_e8(exchange_rate)
        except fx.FxRateError as exc:
            raise ImportFxRateInvalidError(
                f"exchange rate {exchange_rate!r} is not usable: {exc.message}"
            ) from None
        if document.currency != entity_currency:
            if rate_e8 is None:
                raise ImportFxRateRequiredError(
                    f"the invoice is in {document.currency or 'no currency'} "
                    f"and this entity keeps its books in {entity_currency}: "
                    "supply exchange_rate (base minor units per document "
                    "minor, e.g. 0.85 for £0.85/€) — a foreign bill is never "
                    "translated at a guessed rate."
                )
        elif rate_e8 is not None and rate_e8 != fx.RATE_SCALE:
            raise ImportFxRateInvalidError(
                f"the invoice is already in {entity_currency}, so its rate "
                f"is 1; the supplied rate {exchange_rate!r} would restate a "
                "same-currency bill."
            )

        contact, created = await cls._resolve_supplier(
            db, entity, document, create_supplier=create_supplier
        )

        existing = await _find_duplicate_document(db, contact.id, document.number)
        if existing is not None:
            raise ImportDuplicateError(
                f"Invoice {document.number} for this supplier is already "
                f"recorded as transaction {existing.id} ({existing.status}); "
                "no new draft was created."
            )

        expense = await cls._expense_account(db, entity, expense_account_code)
        vat_account = await cls._vat_account(db, entity, document.tax_total)

        lines = list(document.lines)
        postings: list[PostingCreate] = [
            PostingCreate(
                account_id=expense.id,
                debit_amount=line.net,
                description=line.description or document.number,
            )
            for line in lines
        ]
        if document.tax_total > 0:
            postings.append(
                PostingCreate(
                    account_id=vat_account.id,
                    debit_amount=document.tax_total,
                    description=f"Input VAT — {document.number}",
                )
            )
        creditor = await cls._creditor_account(db, entity)
        postings.append(
            PostingCreate(
                account_id=creditor.id,
                credit_amount=document.grand_total,
                description=f"Bill {document.number} from {contact.name}",
            )
        )

        description = f"Bill {document.number} from {contact.name}"
        if document.due_date is not None:
            description += f" — due {document.due_date.isoformat()}"
        transaction = await TransactionService.create_transaction(
            db,
            TransactionCreate(
                description=description,
                contact_id=contact.id,
                currency=document.currency,
                effective_date=document.issue_date,
                document_reference=document.number,
                counterparty_required=True,
                postings=postings,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=entity.id,
            rate_e8=rate_e8 if document.currency != entity_currency else None,
            document_total=document.grand_total,
        )

        stored = await DocumentService.store_document(
            db,
            payload,
            f"{document.number}.xml",
            "application/xml",
            transaction_id=transaction.id,
        )

        groups: dict[tuple[int, str], dict] = {}
        for line in lines:
            key = (line.rate_bp, line.category)
            group = groups.setdefault(
                key,
                {
                    "rate_bp": line.rate_bp,
                    "rate": "exempt" if line.category == "E" else format_rate(line.rate_bp),
                    "category": line.category,
                    "base": 0,
                    "tax": 0,
                },
            )
            group["base"] += line.net
            group["tax"] += line.tax

        return {
            "status": "draft",
            "transaction_id": str(transaction.id),
            "document_id": str(stored.id),
            "supplier": {
                "id": str(contact.id),
                "name": contact.name,
                "created": created,
            },
            "reference": document.number,
            "issue_date": document.issue_date.isoformat(),
            "currency": document.currency,
            "totals": {
                "line_total": document.line_total,
                "tax_total": document.tax_total,
                "grand_total": document.grand_total,
            },
            "line_count": len(lines),
            "vat_groups": [
                {
                    "rate_bp": g["rate_bp"],
                    "rate": g["rate"],
                    "category": g["category"],
                    "base": g["base"],
                    "tax": g["tax"],
                }
                for g in sorted(
                    groups.values(), key=lambda g: (g["rate_bp"], g["category"])
                )
            ],
        }

    # -- lookups --------------------------------------------------------

    @staticmethod
    def _normalise_vat(value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        cleaned = re.sub(r"[^A-Za-z0-9]", "", value).upper()
        return cleaned or None

    @classmethod
    async def _resolve_supplier(
        cls,
        db: AsyncSession,
        entity: Entity,
        document: SupplierDocument,
        *,
        create_supplier: bool,
    ) -> tuple[Contact, bool]:
        import difflib

        from src.services.contact_service import _book_scope

        # Issue #6: a contact card belongs to ONE company's book.  The supplier
        # is matched inside this entity's book only — the importer must never
        # attach a bill to another company's card.
        contacts = list(
            (
                await db.execute(select(Contact).where(_book_scope(entity.id)))
            ).scalars().all()
        )
        # A VAT identifier is a legal identity: it matches any card (a "both"
        # contact is a supplier too). A NAME only matches supplier cards — a
        # customer with the same name is a different relationship.
        suppliers = [
            c for c in contacts if (c.type or "") in {"supplier", "both"}
        ]

        wanted_vat = cls._normalise_vat(document.supplier_vat)
        if wanted_vat:
            matches = [
                c
                for c in contacts
                if cls._normalise_vat(c.vat_number) == wanted_vat
            ]
            if len(matches) == 1:
                return matches[0], False

        wanted_name = document.supplier_name.strip().lower()
        matches = [c for c in suppliers if (c.name or "").strip().lower() == wanted_name]
        if len(matches) == 1:
            return matches[0], False

        close = difflib.get_close_matches(
            document.supplier_name.strip(),
            [c.name for c in suppliers if c.name],
            n=5,
            cutoff=0.75,
        )
        if close:
            raise ImportSupplierUnknownError(document.supplier_name, close)

        if not create_supplier:
            raise ImportSupplierUnknownError(document.supplier_name, [])

        if document.supplier_vat and len(document.supplier_vat) > 20:
            raise ImportUnsupportedError(
                "the supplier VAT identifier is longer than the 20 characters "
                "this ledger stores"
            )
        country = (document.supplier_country or "GB").strip().upper()[:2] or "GB"
        contact = Contact(
            id=uuid.uuid4(),
            entity_id=entity.id,
            type="supplier",
            name=document.supplier_name.strip(),
            vat_number=document.supplier_vat,
            address_line1=document.supplier_street,
            city=document.supplier_city,
            postcode=document.supplier_postcode,
            country=country,
            currency=document.currency,
        )
        db.add(contact)
        try:
            await db.flush()
        except Exception as exc:  # noqa: BLE001 — a unique VAT clash, say
            await db.rollback()
            raise ImportSupplierUnknownError(document.supplier_name, []) from exc
        return contact, True

    @staticmethod
    async def _expense_account(
        db: AsyncSession, entity: Entity, code: str
    ) -> Account:
        account = (
            await db.execute(
                select(Account).where(
                    Account.entity_id == entity.id, Account.code == code
                )
            )
        ).scalars().first()
        if account is None or not getattr(account, "is_active", True):
            raise ImportAccountError(
                f"account {code} is not an active account in this entity's chart"
            )
        if account.category != "Expense":
            raise ImportAccountError(
                f"account {code} is not an expense account in this entity's chart"
            )
        if account.type not in {"Expense", "DirectCost"}:
            raise ImportAccountError(
                f"account {code} is {account.category} ({account.type}); a bill "
                "line posts to an Expense or DirectCost account"
            )
        return account

    @staticmethod
    async def _vat_account(
        db: AsyncSession, entity: Entity, tax_total: int
    ) -> Optional[Account]:
        if tax_total <= 0:
            return None
        account = (
            await db.execute(
                select(Account).where(
                    Account.entity_id == entity.id, Account.code == "2220"
                )
            )
        ).scalars().first()
        if account is None or account.type != "CurrentLiability":
            raise ImportAccountError(
                "this document carries VAT but the chart has no 2220 Input VAT "
                "account to post it to"
            )
        return account

    @staticmethod
    async def _creditor_account(db: AsyncSession, entity: Entity) -> Account:
        account = (
            await db.execute(
                select(Account).where(
                    Account.entity_id == entity.id, Account.code == "2000"
                )
            )
        ).scalars().first()
        if account is None or account.type != "CurrentLiability":
            raise ImportAccountError(
                "the chart has no 2000 Trade Creditors account for the bill"
            )
        return account
