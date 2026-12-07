"""EN 16931 e-invoices — one semantic document, two syntaxes (Contract F64-2a).

An approved invoice becomes an EU e-invoice: a document a public buyer must
accept under Directive 2014/55/EU, and the legal artefact a French or German
counterparty expects. The builder maps the stored rows to the EN 16931 business
terms once; the two serialisers read only that frozen document, so UBL and CII
cannot drift from each other or from the validated figures.

What this module does NOT claim: it is not a Peppol BIS document (participant
endpoint identifiers belong to an access point), not a hybrid Factur-X PDF/A-3,
and not XSD/Schematron-validated. The business rules it enforces are listed in
the contract and each violation names its rule and business term.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional
from xml.etree import ElementTree as ET

from defusedxml import minidom as safe_minidom
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.entity import Entity
from src.models.invoice import Invoice, InvoiceLine

# EN 16931 syntax identifiers.
EN16931_UBL = "urn:cen.eu:en16931:2017"
#: A plain CII document is still EN 16931; Factur-X is the French profile.
EN16931_CII = "urn:cen.eu:en16931:2017"
FACTURX_CII = "urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:en16931"

INVOICE_TYPE_CODE = "380"
UNIT_CODE = "C62"  # "one" — the only unit this ledger models

UBL_NS = "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
CAC_NS = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
CBC_NS = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"

CII_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
CII_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
CII_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"

#: The UNTIDD 4461 payment means codes this ledger will emit. A code outside
#: the list is refused rather than passed through as an unvalidated string.
PAYMENT_MEANS_CODES = {
    "1", "2", "10", "20", "30", "31", "42", "48", "49", "57", "58", "59", "97",
}


# ISO 3166-1 alpha-2, as published (249 codes). Kept in code, not read from
# the validation artefacts: e-invoice generation must not depend on them.
ISO_3166_ALPHA2 = frozenset(
    f"""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE
BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD
CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM
DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR GA GB GD GE GF
GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU
ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN
KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME
MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA
NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM
PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI
SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK
TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI
VN VU WF WS YE YT ZA ZM ZW
""".split()
)

# Common names a self-hosted book stores in ``country``. Normalisation is at
# generation; the stored presentation value is never rewritten.
COUNTRY_NAMES = {
    "united kingdom": "GB",
    "great britain": "GB",
    "uk": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "ireland": "IE",
    "republic of ireland": "IE",
    "germany": "DE",
    "deutschland": "DE",
    "france": "FR",
    "spain": "ES",
    "italy": "IT",
    "netherlands": "NL",
    "holland": "NL",
    "belgium": "BE",
    "luxembourg": "LU",
    "austria": "AT",
    "poland": "PL",
    "portugal": "PT",
    "sweden": "SE",
    "denmark": "DK",
    "finland": "FI",
    "greece": "GR",
    "czech republic": "CZ",
    "czechia": "CZ",
    "slovakia": "SK",
    "slovenia": "SI",
    "croatia": "HR",
    "romania": "RO",
    "bulgaria": "BG",
    "hungary": "HU",
    "estonia": "EE",
    "latvia": "LV",
    "lithuania": "LT",
    "malta": "MT",
    "cyprus": "CY",
    "norway": "NO",
    "switzerland": "CH",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "canada": "CA",
    "australia": "AU",
    "new zealand": "NZ",
    "japan": "JP",
    "china": "CN",
    "india": "IN",
}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class EInvoiceError(Exception):
    """The invoice cannot become an e-invoice as it stands."""

    status_code = 422
    code = "e_invoice_error"

    def __init__(self, message: str, violations: Optional[list[dict]] = None) -> None:
        self.message = message
        self.violations = violations or []
        super().__init__(message)


class EInvoiceNotFoundError(EInvoiceError):
    status_code = 404
    code = "e_invoice_not_found"

    def __init__(self, invoice_id: uuid.UUID) -> None:
        super().__init__(f"Invoice {invoice_id} not found")


class EInvoiceNotIssuedError(EInvoiceError):
    status_code = 409
    code = "e_invoice_not_issued"

    def __init__(self, status: str, has_reference: bool) -> None:
        super().__init__(
            "An e-invoice needs an issued invoice: this one is "
            f"'{status}' with "
            + ("a reference" if has_reference else "no invoice number yet")
            + ". Approve and number it first."
        )


class EInvoiceInvalidError(EInvoiceError):
    status_code = 422
    code = "e_invoice_invalid"

    def __init__(self, violations: list[dict]) -> None:
        super().__init__(
            "The invoice is not a valid EN 16931 document: "
            + "; ".join(v["message"] for v in violations),
            violations=violations,
        )


class EInvoiceCountryError(EInvoiceError):
    """A party's country is not an ISO 3166-1 alpha-2 code (BR-CL-14)."""

    status_code = 422
    code = "country_not_iso"

    def __init__(self, party: str, value: str) -> None:
        super().__init__(
            f"the {party} country {value!r} is not an ISO 3166-1 two-letter "
            "code; store the code (for example 'GB') or a recognised country "
            "name on the record."
        )


def iso_country(value: Optional[str], party: str) -> Optional[str]:
    """Normalise a party's country, or refuse it by name.

    BR-CL-14 is fatal in the official Schematron: a full country name makes
    the document invalid. A two-letter code is uppercased and checked
    against the published list; a known name is mapped; anything else is a
    named 422 — never a silently dropped field.
    """
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    upper = text.upper()
    if len(upper) == 2 and upper in ISO_3166_ALPHA2:
        return upper
    mapped = COUNTRY_NAMES.get(text.lower())
    if mapped is not None:
        return mapped
    raise EInvoiceCountryError(party, text)


# ---------------------------------------------------------------------------
# The semantic document
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Party:
    name: str
    street: Optional[str]
    city: Optional[str]
    postcode: Optional[str]
    country: Optional[str]
    legal_id: Optional[str]
    vat_id: Optional[str]


@dataclass(frozen=True)
class TaxSubtotal:
    category: str
    rate_bp: int
    taxable: int
    tax: int


@dataclass(frozen=True)
class Line:
    number: int
    description: str
    quantity: int
    unit_price: int
    net: int
    category: str
    rate_bp: int
    vat: int
    sales_tax: bool = False


@dataclass(frozen=True)
class EInvoice:
    profile: str
    number: str
    issue_date: date
    due_date: date
    currency: str
    buyer_reference: Optional[str]
    payment_means_code: Optional[str]
    payment_terms: Optional[str]
    note: Optional[str]
    exemption_reason: Optional[str]
    seller: Party
    buyer: Party
    lines: tuple[Line, ...]
    tax_subtotals: tuple[TaxSubtotal, ...]
    seller_vat_registered: bool
    line_total: int
    tax_total: int
    grand_total: int
    due: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def amount(pence: int) -> str:
    """A pence integer as the 2-decimal string EN 16931 requires."""
    sign = "-" if pence < 0 else ""
    pence = abs(pence)
    return f"{sign}{pence // 100}.{pence % 100:02d}"


def rate(bp: int) -> str:
    """Basis points as a decimal percentage (2000 → '20', 825 → '8.25')."""
    return f"{Decimal(bp) / 100:.2f}".rstrip("0").rstrip(".") or "0"


def _category(line: InvoiceLine) -> tuple[str, int]:
    """(EN 16931 category code, rate in basis points) for one line."""
    if bool(line.reverse_charge):
        return "AE", 0
    label = (line.vat_rate or "").strip().lower()
    bp = line.vat_rate_bp
    if bp is None:
        # A pre-038 row: parse the label rather than guess zero (F63-4's rule).
        try:
            bp = int((Decimal(label.rstrip("%")) * 100).to_integral_value())
        except (ArithmeticError, ValueError):
            bp = None
    if label == "exempt":
        return "E", 0
    if bp and bp > 0:
        return "S", bp
    if label in {"0%", "0"}:
        return "Z", 0
    return "S", 0  # unparseable: BR-S-05 refuses it by name


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class EInvoiceService:
    """Build, validate and serialise an EN 16931 e-invoice."""

    @staticmethod
    async def load(
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Invoice:
        """The ORM row with its lines and customer — the fields the mapping needs.

        ``entity_id`` is the caller's resolved company: the SELECT carries the
        ownership predicate, and the loaded row is compared again, so another
        company's invoice answers :class:`EInvoiceNotFoundError` exactly like
        a missing id (Kolega R4 — the builder used to derive the seller from
        whatever invoice the UUID named). ``None`` keeps the historic unscoped
        read for the legacy/single-company caller.
        """
        stmt = (
            select(Invoice)
            .options(
                selectinload(Invoice.lines),
                selectinload(Invoice.contact),
            )
            .where(Invoice.id == invoice_id)
        )
        if entity_id is not None:
            stmt = stmt.where(Invoice.entity_id == entity_id)
        invoice = (await db.execute(stmt)).scalars().first()
        if invoice is None or (
            entity_id is not None
            and getattr(invoice, "entity_id", None) != entity_id
        ):
            raise EInvoiceNotFoundError(invoice_id)
        return invoice

    @classmethod
    async def build(
        cls,
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        profile: str = "en16931",
        entity_id: Optional[uuid.UUID] = None,
    ) -> EInvoice:
        document = await cls.assemble(
            db, invoice_id, profile=profile, entity_id=entity_id
        )
        violations = cls.validate(document)
        if violations:
            raise EInvoiceInvalidError(violations)
        return document

    @classmethod
    async def validate_only(
        cls,
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        profile: str = "en16931",
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[EInvoice, list[dict]]:
        """Build and validate WITHOUT refusing — the dry-run answer."""
        document = await cls.assemble(
            db, invoice_id, profile=profile, entity_id=entity_id
        )
        return document, cls.validate(document)

    @classmethod
    async def assemble(
        cls,
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        profile: str = "en16931",
        entity_id: Optional[uuid.UUID] = None,
    ) -> EInvoice:
        """The mapping alone; ``build`` adds the rule gate.

        ``entity_id`` scopes the invoice read (see :meth:`load`). The seller
        block is still resolved from the invoice's own stored scope, which
        the read has already proved equals the caller's company.
        """
        if profile not in {"en16931", "facturx"}:
            raise EInvoiceError(
                f"Unknown e-invoice profile {profile!r}; valid: en16931, facturx"
            )
        from src.services.invoice_service import InvoiceService

        invoice = await cls.load(db, invoice_id, entity_id=entity_id)
        if invoice.status in {"draft", "cancelled"} or not invoice.reference:
            raise EInvoiceNotIssuedError(invoice.status, bool(invoice.reference))

        seller_entity_id = await InvoiceService._invoice_entity_scope(
            db, invoice
        )
        entity = (
            await db.get(Entity, seller_entity_id)
            if seller_entity_id
            else None
        )
        contact = invoice.contact

        seller = Party(
            name=(entity.name if entity else "") or "",
            street=(entity.address_line1 if entity else None),
            city=(entity.city if entity else None),
            postcode=(entity.postcode if entity else None),
            country=iso_country(entity.country, "seller") if entity else None,
            legal_id=(entity.company_number if entity else None),
            vat_id=(entity.vat_number if entity else None),
        )
        buyer = Party(
            name=(contact.name if contact else "") or "",
            street=(contact.address_line1 if contact else None),
            city=(contact.city if contact else None),
            postcode=(contact.postcode if contact else None),
            country=iso_country(contact.country, "buyer") if contact else None,
            # BG-7 carries no legal identifier in this contract: a contact's
            # ``company`` is a trading name, not an id. Never invent one.
            legal_id=None,
            vat_id=(contact.vat_number if contact else None),
        )

        lines: list[Line] = []
        subtotals: dict[tuple[str, int], TaxSubtotal] = {}
        for index, row in enumerate(invoice.lines, start=1):
            category, bp = _category(row)
            net = row.unit_price * row.quantity
            line = Line(
                number=index,
                description=row.description,
                quantity=row.quantity,
                unit_price=row.unit_price,
                net=net,
                category=category,
                rate_bp=bp,
                vat=row.vat_amount,
                sales_tax=bool(getattr(row, "tax_jurisdiction_id", None)),
            )
            lines.append(line)
            key = (category, bp)
            existing = subtotals.get(key)
            if existing is None:
                subtotals[key] = TaxSubtotal(category, bp, net, row.vat_amount)
            else:
                subtotals[key] = TaxSubtotal(
                    category, bp, existing.taxable + net, existing.tax + row.vat_amount
                )

        document = EInvoice(
            profile=profile,
            number=invoice.reference or "",
            issue_date=invoice.issue_date,
            due_date=invoice.due_date,
            currency=invoice.currency,
            buyer_reference=invoice.buyer_reference,
            payment_means_code=invoice.payment_means_code,
            payment_terms=(
                getattr(contact, "payment_terms", None) if contact else None
            ),
            note=invoice.notes,
            exemption_reason=invoice.vat_exemption_reason,
            seller=seller,
            buyer=buyer,
            lines=tuple(lines),
            tax_subtotals=tuple(
                sorted(subtotals.values(), key=lambda s: (s.category, s.rate_bp))
            ),
            seller_vat_registered=bool(
                getattr(entity, "vat_registered", False)
            ),
            line_total=invoice.subtotal,
            tax_total=invoice.vat_total,
            grand_total=invoice.total,
            due=invoice.total,
        )
        return document

    # -- validation -----------------------------------------------------

    @classmethod
    def validate(cls, doc: EInvoice) -> list[dict]:
        """Every EN 16931 rule this ledger can check, all violations at once."""
        out: list[dict] = []

        def bad(rule: str, bt: str, message: str) -> None:
            out.append({"rule": rule, "bt": bt, "message": message})

        # Header — BR-01..BR-04.
        if not doc.number:
            bad("BR-01", "BT-1", "the invoice has no number")
        if not doc.issue_date:
            bad("BR-02", "BT-2", "the invoice has no issue date")
        if not (doc.currency.isalpha() and len(doc.currency) == 3):
            bad("BR-04", "BT-5", f"currency {doc.currency!r} is not ISO 4217")

        # Seller — BR-05..BR-10.
        if not doc.seller.name.strip():
            bad("BR-05", "BT-27", "the seller has no name")
        if not doc.seller.street:
            bad("BR-07", "BT-35", "the seller has no address line")
        if not doc.seller.city:
            bad("BR-08", "BT-37", "the seller has no city")
        if not doc.seller.postcode:
            bad("BR-09", "BT-38", "the seller has no postcode")
        if not doc.seller.country:
            bad("BR-10", "BT-40", "the seller has no country code")

        # Buyer — BR-12..BR-16.
        if not doc.buyer.name.strip():
            bad("BR-12", "BT-44", "the buyer has no name")
        if not doc.buyer.street:
            bad("BR-13", "BT-50", "the buyer has no address line")
        if not doc.buyer.city:
            bad("BR-14", "BT-52", "the buyer has no city")
        if not doc.buyer.postcode:
            bad("BR-15", "BT-53", "the buyer has no postcode")
        if not doc.buyer.country:
            bad("BR-16", "BT-55", "the buyer has no country code")

        # A VAT-registered seller must identify itself, whatever the rates on
        # this invoice (an exempt or zero-rated sale still names the VAT id).
        if doc.seller_vat_registered and not doc.seller.vat_id:
            bad("BR-06", "BT-31", "a VAT-registered seller has no VAT identifier")

        # Lines — BR-21..BR-25 and the category rules.
        if not doc.lines:
            bad("BR-21", "BG-25", "an invoice needs at least one line")
        for line in doc.lines:
            if line.sales_tax:
                bad(
                    "EINV-TAX-SYSTEM", "BT-151",
                    f"line {line.number} is taxed under a sales-tax jurisdiction; "
                    "an EN 16931 document expresses VAT categories, not US sales tax",
                )
            if line.quantity <= 0:
                bad(
                    "BR-22", "BT-129",
                    f"line {line.number} has quantity {line.quantity}",
                )
            if line.unit_price <= 0:
                bad(
                    "BR-23", "BT-146",
                    f"line {line.number} has a non-positive unit price",
                )
            if line.category == "AE":
                if line.vat != 0:
                    bad(
                        "BR-AE-08", "BT-117",
                        f"line {line.number} is reverse charge but carries "
                        f"{amount(line.vat)} of VAT",
                    )
                if not doc.seller.vat_id:
                    bad("BR-AE-02", "BT-31", "reverse charge needs the seller's VAT identifier")
                if not doc.buyer.vat_id:
                    bad("BR-AE-03", "BT-48", "reverse charge needs the buyer's VAT identifier")
            elif line.category == "E":
                if line.vat != 0:
                    bad(
                        "BR-E-08", "BT-117",
                        f"line {line.number} is exempt but carries VAT",
                    )
                if not doc.exemption_reason:
                    bad(
                        "BR-E-10", "BT-120",
                        "an exempt line needs an exemption reason on the invoice",
                    )
            elif line.category == "Z":
                if line.vat != 0:
                    bad(
                        "BR-Z-08", "BT-117",
                        f"line {line.number} is zero rated but carries VAT",
                    )
            else:  # S
                if line.rate_bp <= 0:
                    bad(
                        "BR-S-05", "BT-152",
                        f"line {line.number} is standard rated without a rate",
                    )
                expected = (line.net * line.rate_bp) // 10_000
                # BR-S-08/09: the line VAT is the taxable amount × rate, to the
                # penny (the ledger floors, so one penny of slack is allowed).
                if line.vat not in (expected, expected + 1):
                    bad(
                        "BR-S-09", "BT-117",
                        f"line {line.number} VAT {amount(line.vat)} does not "
                        f"match its base at {rate(line.rate_bp)}%",
                    )

        # Payment means — BR-49/BR-50 family (at most one, from a known list).
        if (
            doc.payment_means_code
            and doc.payment_means_code not in PAYMENT_MEANS_CODES
        ):
            bad(
                "BR-49", "BT-81",
                f"payment means {doc.payment_means_code!r} is not a UNTIDD 4461 "
                "code this system emits",
            )

        # Totals — BR-CO-10, -13, -15, -16, -17.
        line_sum = sum(line.net for line in doc.lines)
        if line_sum != doc.line_total:
            bad(
                "BR-CO-10", "BT-106",
                f"the line sum {amount(line_sum)} is not the invoice total "
                f"{amount(doc.line_total)}",
            )
        if doc.line_total != line_sum:
            bad(
                "BR-CO-13", "BT-109",
                "the tax-exclusive total is not the line sum (no allowances or "
                "charges are modelled, so they must be equal)",
            )
        tax_sum = sum(s.tax for s in doc.tax_subtotals)
        if tax_sum != doc.tax_total:
            bad(
                "BR-CO-15", "BT-110",
                f"the tax subtotals sum to {amount(tax_sum)}, the invoice says "
                f"{amount(doc.tax_total)}",
            )
        if doc.grand_total != doc.line_total + doc.tax_total:
            bad(
                "BR-CO-15", "BT-112",
                f"{amount(doc.grand_total)} is not {amount(doc.line_total)} + "
                f"{amount(doc.tax_total)}",
            )
        if doc.due != doc.grand_total:
            bad(
                "BR-CO-16", "BT-115",
                f"the amount due {amount(doc.due)} is not the grand total",
            )
        for subtotal in doc.tax_subtotals:
            expected = (subtotal.taxable * subtotal.rate_bp) // 10_000
            if subtotal.tax not in (expected, expected + 1):
                bad(
                    "BR-CO-17", "BT-117",
                    f"the {subtotal.category} tax at {rate(subtotal.rate_bp)}% "
                    f"is {amount(subtotal.tax)} on {amount(subtotal.taxable)}, "
                    f"which the rate does not support",
                )

        # Factur-X requires a buyer reference (the French mandate expects one).
        if doc.profile == "facturx" and not (doc.buyer_reference or "").strip():
            bad(
                "BR-FR-BUYER-REF", "BT-10",
                "a Factur-X document needs a buyer reference on the invoice",
            )

        return out

    # -- serialisers ----------------------------------------------------

    @staticmethod
    def _ubl_tag(parent: ET.Element, ns: str, name: str, text: Any = None, **attrs: str) -> ET.Element:
        element = ET.SubElement(parent, f"{{{ns}}}{name}", attrs)
        if text is not None:
            element.text = str(text)
        return element

    @classmethod
    def to_ubl(cls, doc: EInvoice) -> bytes:
        ET.register_namespace("", UBL_NS)
        ET.register_namespace("cac", CAC_NS)
        ET.register_namespace("cbc", CBC_NS)

        root = ET.Element(f"{{{UBL_NS}}}Invoice")
        cb = lambda parent, name, text=None, **a: cls._ubl_tag(parent, CBC_NS, name, text, **a)
        ca = lambda parent, name: cls._ubl_tag(parent, CAC_NS, name)

        cb(root, "CustomizationID", EN16931_UBL)
        cb(root, "ID", doc.number)
        cb(root, "IssueDate", doc.issue_date.isoformat())
        cb(root, "DueDate", doc.due_date.isoformat())
        cb(root, "InvoiceTypeCode", INVOICE_TYPE_CODE)
        if doc.note:
            cb(root, "Note", doc.note)
        cb(root, "DocumentCurrencyCode", doc.currency)
        if doc.buyer_reference:
            cb(root, "BuyerReference", doc.buyer_reference)

        def party(container: ET.Element, name: str, party: Party, *, is_seller: bool) -> None:
            wrapper = ca(container, name)
            p = ca(wrapper, "Party")
            if party.name:
                name_el = ca(p, "PartyName")
                cb(name_el, "Name", party.name)
            address = ca(p, "PostalAddress")
            if party.street:
                cb(address, "StreetName", party.street)
            if party.city:
                cb(address, "CityName", party.city)
            if party.postcode:
                cb(address, "PostalZone", party.postcode)
            if party.country:
                country = ca(address, "Country")
                cb(country, "IdentificationCode", party.country)
            if party.vat_id:
                scheme = ca(p, "PartyTaxScheme")
                cb(scheme, "CompanyID", party.vat_id)
                tax = ca(scheme, "TaxScheme")
                cb(tax, "ID", "VAT")
            legal = ca(p, "PartyLegalEntity")
            cb(legal, "RegistrationName", party.name)
            if party.legal_id:
                cb(legal, "CompanyID", party.legal_id)

        party(root, "AccountingSupplierParty", doc.seller, is_seller=True)
        party(root, "AccountingCustomerParty", doc.buyer, is_seller=False)

        if doc.payment_means_code:
            means = ca(root, "PaymentMeans")
            cb(means, "PaymentMeansCode", doc.payment_means_code)
        if doc.payment_terms:
            terms = ca(root, "PaymentTerms")
            cb(terms, "Note", doc.payment_terms)

        tax_total = ca(root, "TaxTotal")
        cb(tax_total, "TaxAmount", amount(doc.tax_total), currencyID=doc.currency)
        for subtotal in doc.tax_subtotals:
            st = ca(tax_total, "TaxSubtotal")
            cb(st, "TaxableAmount", amount(subtotal.taxable), currencyID=doc.currency)
            cb(st, "TaxAmount", amount(subtotal.tax), currencyID=doc.currency)
            category = ca(st, "TaxCategory")
            cb(category, "ID", subtotal.category)
            if subtotal.category in {"S", "Z"}:
                cb(category, "Percent", rate(subtotal.rate_bp))
            elif subtotal.category == "E" and doc.exemption_reason:
                cb(category, "TaxExemptionReason", doc.exemption_reason)
            scheme = ca(category, "TaxScheme")
            cb(scheme, "ID", "VAT")

        totals = ca(root, "LegalMonetaryTotal")
        cb(totals, "LineExtensionAmount", amount(doc.line_total), currencyID=doc.currency)
        cb(totals, "TaxExclusiveAmount", amount(doc.line_total), currencyID=doc.currency)
        cb(totals, "TaxInclusiveAmount", amount(doc.grand_total), currencyID=doc.currency)
        cb(totals, "PayableAmount", amount(doc.due), currencyID=doc.currency)

        for line in doc.lines:
            element = ca(root, "InvoiceLine")
            cb(element, "ID", str(line.number))
            cb(element, "InvoicedQuantity", line.quantity, unitCode=UNIT_CODE)
            cb(element, "LineExtensionAmount", amount(line.net), currencyID=doc.currency)
            item = ca(element, "Item")
            cb(item, "Name", line.description)
            classified = ca(item, "ClassifiedTaxCategory")
            cb(classified, "ID", line.category)
            if line.category in {"S", "Z"}:
                cb(classified, "Percent", rate(line.rate_bp))
            if line.category == "E" and doc.exemption_reason:
                cb(classified, "TaxExemptionReason", doc.exemption_reason)
            tax_scheme = ca(classified, "TaxScheme")
            cb(tax_scheme, "ID", "VAT")
            price = ca(element, "Price")
            cb(price, "PriceAmount", amount(line.unit_price), currencyID=doc.currency)

        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    @classmethod
    def to_cii(cls, doc: EInvoice) -> bytes:
        ET.register_namespace("rsm", CII_RSM)
        ET.register_namespace("ram", CII_RAM)
        ET.register_namespace("udt", CII_UDT)

        root = ET.Element(f"{{{CII_RSM}}}CrossIndustryInvoice")
        rsm = lambda parent, name, text=None, **a: cls._ubl_tag(
            parent, CII_RSM, name, text, **a
        )
        ram = lambda parent, name, text=None, **a: cls._ubl_tag(
            parent, CII_RAM, name, text, **a
        )
        udt = lambda parent, name, text=None, **a: cls._ubl_tag(parent, CII_UDT, name, text, **a)

        context = rsm(root, "ExchangedDocumentContext")
        guideline = ram(context, "GuidelineSpecifiedDocumentContextParameter")
        ram(
            guideline,
            "ID",
            FACTURX_CII if doc.profile == "facturx" else EN16931_CII,
        )

        header = rsm(root, "ExchangedDocument")
        ram(header, "ID", doc.number)
        ram(header, "TypeCode", INVOICE_TYPE_CODE)
        issued = ram(header, "IssueDateTime")
        udt(issued, "DateTimeString", doc.issue_date.strftime("%Y%m%d"), format="102")
        if doc.note:
            note = ram(header, "IncludedNote")
            ram(note, "Content", doc.note)

        transaction = rsm(root, "SupplyChainTradeTransaction")

        for line in doc.lines:
            item = ram(transaction, "IncludedSupplyChainTradeLineItem")
            line_doc = ram(item, "AssociatedDocumentLineDocument")
            ram(line_doc, "LineID", str(line.number))
            product = ram(item, "SpecifiedTradeProduct")
            ram(product, "Name", line.description)
            agreement = ram(item, "SpecifiedLineTradeAgreement")
            price = ram(agreement, "NetPriceProductTradePrice")
            ram(price, "ChargeAmount", amount(line.unit_price))
            delivery = ram(item, "SpecifiedLineTradeDelivery")
            # BilledQuantity is a ram element of type udt:QuantityType —
            # only DateTimeString lives in the udt namespace (the round-trip
            # import test is what caught this).
            ram(delivery, "BilledQuantity", line.quantity, unitCode=UNIT_CODE)
            settlement = ram(item, "SpecifiedLineTradeSettlement")
            tax = ram(settlement, "ApplicableTradeTax")
            # BT-117 (line VAT amount) comes first in the CII TradeTax
            # sequence; the EN 16931 CII binding maps it here.
            ram(tax, "TypeCode", "VAT")
            ram(tax, "CategoryCode", line.category)
            if line.category in {"S", "Z"}:
                ram(tax, "RateApplicablePercent", rate(line.rate_bp))
            summation = ram(settlement, "SpecifiedTradeSettlementLineMonetarySummation")
            ram(summation, "LineTotalAmount", amount(line.net))

        agreement = ram(transaction, "ApplicableHeaderTradeAgreement")
        if doc.buyer_reference:
            ram(agreement, "BuyerReference", doc.buyer_reference)

        def party(container: ET.Element, name: str, party: Party) -> None:
            # CII TradeParty sequence: Name, SpecifiedLegalOrganization,
            # PostalTradeAddress, SpecifiedTaxRegistration.
            element = ram(container, name)
            ram(element, "Name", party.name)
            if party.legal_id:
                legal = ram(element, "SpecifiedLegalOrganization")
                ram(legal, "ID", party.legal_id)
                ram(legal, "TradingBusinessName", party.name)
            address = ram(element, "PostalTradeAddress")
            if party.postcode:
                ram(address, "PostcodeCode", party.postcode)
            if party.street:
                ram(address, "LineOne", party.street)
            if party.city:
                ram(address, "CityName", party.city)
            if party.country:
                ram(address, "CountryID", party.country)
            if party.vat_id:
                registration = ram(element, "SpecifiedTaxRegistration")
                ram(registration, "ID", party.vat_id).set("schemeID", "VA")

        party(agreement, "SellerTradeParty", doc.seller)
        party(agreement, "BuyerTradeParty", doc.buyer)
        ram(transaction, "ApplicableHeaderTradeDelivery")

        settlement = ram(transaction, "ApplicableHeaderTradeSettlement")
        ram(settlement, "InvoiceCurrencyCode", doc.currency)
        if doc.payment_means_code:
            means = ram(settlement, "SpecifiedTradeSettlementPaymentMeans")
            ram(means, "TypeCode", doc.payment_means_code)
        for subtotal in doc.tax_subtotals:
            tax = ram(settlement, "ApplicableTradeTax")
            # BT-117: the CEN binding requires the header-level tax amount, and
            # CalculatedAmount is FIRST in the CII TradeTax sequence. CII-SR-182
            # forbids it only on the line's ApplicableTradeTax.
            ram(tax, "CalculatedAmount", amount(subtotal.tax))
            ram(tax, "TypeCode", "VAT")
            if subtotal.category == "E" and doc.exemption_reason:
                ram(tax, "ExemptionReason", doc.exemption_reason)
            ram(tax, "BasisAmount", amount(subtotal.taxable))
            ram(tax, "CategoryCode", subtotal.category)
            if subtotal.category in {"S", "Z"}:
                ram(tax, "RateApplicablePercent", rate(subtotal.rate_bp))
        if doc.payment_terms or doc.due_date:
            terms = ram(settlement, "SpecifiedTradePaymentTerms")
            if doc.payment_terms:
                ram(terms, "Description", doc.payment_terms)
            due = ram(terms, "DueDateDateTime")
            udt(due, "DateTimeString", doc.due_date.strftime("%Y%m%d"), format="102")

        summation = ram(settlement, "SpecifiedTradeSettlementHeaderMonetarySummation")
        ram(summation, "LineTotalAmount", amount(doc.line_total))
        ram(summation, "TaxBasisTotalAmount", amount(doc.line_total))
        ram(summation, "TaxTotalAmount", amount(doc.tax_total), currencyID=doc.currency)
        ram(summation, "GrandTotalAmount", amount(doc.grand_total))
        ram(summation, "DuePayableAmount", amount(doc.due))

        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    # -- generation -----------------------------------------------------

    @classmethod
    def render(cls, doc: EInvoice, syntax: str, *, pretty: bool = False) -> bytes:
        if syntax == "ubl":
            payload = cls.to_ubl(doc)
        elif syntax == "cii":
            payload = cls.to_cii(doc)
        else:
            raise EInvoiceError(
                f"Unknown e-invoice syntax {syntax!r}; valid: ubl, cii"
            )
        if pretty:
            payload = cls._pretty(payload)
        return payload

    @staticmethod
    def _pretty(payload: bytes) -> bytes:
        dom = safe_minidom.parseString(payload)
        return dom.toprettyxml(indent="  ", encoding="utf-8")

    @classmethod
    async def generate(
        cls,
        db: AsyncSession,
        invoice_id: uuid.UUID,
        *,
        syntax: str = "ubl",
        profile: str = "en16931",
        pretty: bool = False,
        archive: bool = True,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[bytes, EInvoice]:
        """Build, validate, render — and keep the document that was produced.

        Archiving is content-addressed (F47/F53's rule): a second download of
        the same bytes reuses the stored document instead of duplicating it.
        ``entity_id`` scopes the build (and the archived row's book) to the
        caller's resolved company; another company's invoice is a 404.
        """
        document = await cls.build(
            db, invoice_id, profile=profile, entity_id=entity_id
        )
        payload = cls.render(document, syntax, pretty=pretty)
        if archive and not pretty:
            # A human-readable copy is never the document of record.
            from src.services.document_service import DocumentService

            await DocumentService.store_document(
                db,
                payload,
                f"{document.number}-{syntax}.xml",
                "application/xml",
                invoice_id=invoice_id,
                entity_id=entity_id,
            )
        return payload, document
