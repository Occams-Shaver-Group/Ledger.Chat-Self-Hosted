# CONTRACT F64-2 — EU e-invoicing: EN 16931 output (UBL and Factur-X/CII)

Source: `docs/loop/f64/PLAN.md` (F64-2), the owner decision "**self-hosted scope
is generation/export and import, not a Peppol access point**", and the mandate
map in `docs/reviews/market-gap-2026-11-29.md`.

This iteration delivers the **document**, not the transmission: an approved
invoice becomes a standards-conformant EN 16931 e-invoice in either syntax the
EU recognises — UBL 2.1 (the syntax Peppol and most public portals read) and CII
(the syntax Factur-X/ZUGFeRD use). Routing it (Peppol SMP/AS4, a French PDP, a
German portal) is a hosted service and stays out.

The plan's F64-2 named generation **and** supplier import. They are split into
two atomic changes: **F64-2a (this contract) = generation**, **F64-2b = supplier
import** (parse a supplier's UBL into a draft bill). F64-3 (FX) keeps its number.

## The standards this implements

| Standard | What it gives us |
|---|---|
| **EN 16931-1:2017+A1:2019** | The semantic model: business terms (BT-), groups (BG-), and the business rules (BR-) that make an invoice intelligible across the EU |
| **UBL 2.1** (OASIS) | Syntax 1 — `Invoice` with `cac`/`cbc`. `CustomizationID = urn:cen.eu:en16931:2017` |
| **CII** (UN/CEFACT D16B) | Syntax 2 — `CrossIndustryInvoice`, used by **Factur-X 1.0.07** / ZUGFeRD 2.3 |
| **Directive 2014/55/EU** | Why EN 16931 exists: public buyers must accept it |
| **Factur-X 1.0.07** | The French profile of CII. Guideline ID `urn:cen.eu:en16931:2017#compliant#urn:factur-x.eu:1p0:en16931` |

**What this iteration does not claim.** The output is an EN 16931 document. It is
not a **Peppol BIS** document: Peppol adds participant endpoint identifiers
(BT-34/BT-49) and routing rules that belong to the access point, and this
ledger holds no endpoint registry. It is not a **hybrid Factur-X PDF** (the
XML must be embedded in a PDF/A-3, which is F64-2c). It is not validated against
the official XSD/Schematron artefacts (F64-2d); the business rules in §B are
implemented and tested directly.

## A. The semantic document — `api/src/services/e_invoice.py` (new)

One builder, one validator, two serialisers. The builder maps the stored rows to
a frozen dataclass (`EInvoice`); the serialisers never read the ORM, so the two
syntaxes cannot drift from each other or from the validated figures.

`EInvoiceService.build(db, invoice_id) -> EInvoice` refuses, by name, what it
cannot map honestly (all errors are 422 with `code` + `violations[]`):

| Code | When |
|---|---|
| `e_invoice_not_issued` | the invoice is a draft/cancelled or has no reference — a legal invoice needs a number |
| `e_invoice_seller_incomplete` | seller name/address (line 1, city, postcode, country) missing, or a VAT-registered seller has no VAT number |
| `e_invoice_buyer_incomplete` | buyer name/address (line 1, city, postcode, country) missing |
| `e_invoice_currency_unsupported` | currency is not a 3-letter ISO code |
| `e_invoice_line_invalid` | a line has quantity ≤ 0, a non-positive unit price, or a rate the VAT category cannot carry |
| `e_invoice_vat_inconsistent` | the stored VAT totals do not equal the sum of the line VAT amounts (a row edited outside the service) |

Mapping (BT → source). Anything absent is stated as absent, never invented:

| BT | Meaning | Source |
|---|---|---|
| BT-1 | invoice number | `invoices.reference` |
| BT-2 | issue date | `invoices.issue_date` |
| BT-3 | type code | `380` (invoice). Credit notes are refused: `credit_notes` has no lines, so a conformant 381 cannot be built (F64-2b) |
| BT-5 | currency | `invoices.currency` |
| BT-9 | due date | `invoices.due_date` |
| BT-10 | buyer reference | `invoices.buyer_reference` (new, §E) — **required for `facturx`**, optional for `en16931` |
| BT-20 | payment terms | `contacts.payment_terms` (text), optional |
| BT-22 | note | `invoices.notes`, optional |
| BT-24 | specification identifier | `urn:cen.eu:en16931:2017` (UBL) / the Factur-X ID above (CII) |
| BG-4 | seller | `entities`: name, address_line1/2, city, postcode, country; BT-30 = `company_number`, BT-31 = `vat_number` |
| BG-7 | buyer | `contacts`: name, address_line1/2, city, postcode, country; BT-48 = `vat_number` |
| BT-81 | payment means code | `invoices.payment_means_code` (new), optional; emitted when present |
| BG-22 | totals | `subtotal` (BT-106), `vat_total` (BT-110), `total` (BT-112) |
| BG-25 | lines | description (BT-153), `quantity` (BT-129), unit `C62` (BT-130, the only unit this ledger models — disclosed), `unit_price` (BT-146), net `quantity × unit_price` (BT-131), VAT category (BT-151) + rate (BT-152) + line VAT (BT-117) |
| BT-120 | exemption reason | `invoices.vat_exemption_reason` (new), required for category E |

**VAT category** per line (`BR-CL-17` codes):

| Stored rate / flag | Category | Rate emitted |
|---|---|---|
| `reverse_charge = true` | `AE` (reverse charge) | 0 |
| `vat_rate_bp > 0` | `S` (standard) | `bp / 100` |
| `0%` | `Z` (zero rated) | 0 |
| `exempt` | `E` (exempt) | 0, and BT-120 must be present |

A reverse-charge invoice requires **both** the seller's and the buyer's VAT
identifier (`BR-AE-02/03`) — absent either, refuse. The tax engine's existing
`reverse_charge` flag is read; no tax behaviour changes.

## B. The rules the validator enforces

Every violation is `{"rule": "BR-CO-10", "bt": "BT-106", "message": …}` and the
caller gets **all of them at once**, not the first.

- **Presence** — BR-1..BR-16 for the BTs this ledger holds; a missing mandatory
  BT is a violation, not a silent empty element.
- **Arithmetic** — BR-CO-10 (Σ line net = BT-106), BR-CO-13 (tax exclusive =
  lines − allowances + charges; no allowances/charges are emitted, so it is the
  line sum), BR-CO-15 (BT-112 = BT-109 + BT-110), BR-CO-16 (BT-115 = BT-112 −
  BT-113 + BT-114, with prepaid and rounding 0), BR-CO-17 (per VAT category, the
  tax amount equals the taxable base × rate, exact in pence because the ledger
  is integer).
- **Category rules** — BR-S-08/09, BR-Z-08, BR-E-08, BR-AE-08: one tax
  breakdown per (category, rate) and its amount equals the sum of that
  category's line VAT.
- **Decimals** — BR-DEC-01..: every monetary amount must be an exact 2-decimal
  value; integer pence guarantee it, and the serialiser divides by 100 exactly.
- **Codes** — BR-CL-*: currency ISO-4217, VAT category from the table above,
  type code 380, unit code C62.

## C. The two serialisers

`to_ubl(doc) -> bytes` — UBL 2.1, namespaces
`urn:oasis:names:specification:ubl:schema:xsd:Invoice-2` and
`…:CommonAggregateComponents-2` / `…:CommonBasicComponents-2`;
`cbc:CustomizationID` = `urn:cen.eu:en16931:2017`; `cbc:ProfileID` is **not**
emitted (that is a Peppol field); parties, lines, `cac:TaxTotal`/`cac:TaxSubtotal`
per category, `cac:LegalMonetaryTotal`.

`to_cii(doc) -> bytes` — `rsm:CrossIndustryInvoice` with
`rsm:ExchangedDocumentContext` (Guideline ID = the Factur-X one),
`rsm:ExchangedDocument`, `rsm:SupplyChainTradeTransaction` (lines, trade
agreement, delivery, settlement, payment terms).

Both are **deterministic**: fixed element order, no generation timestamp, no
random ids. The same invoice produces the same bytes — which is what makes
content-addressed archiving meaningful and the tests exact. UTF-8, no BOM, no
pretty-print in production (a stable single line); a `?pretty=true` variant is
for humans and is not archived.

## D. API and archive

1. `GET /api/v1/invoices/{id}/e-invoice?format=ubl|cii&pretty=false`
   → `200 application/xml`, `Content-Disposition: attachment;
   filename="INV-2026-0001.xml"`, `X-EInvoice-Profile: en16931`.
2. `GET …&dry_run=true` → `200` JSON validation report (`{profile, syntax,
   valid, violations[], totals}`), never XML — so a UI can show what is wrong
   before anything is generated.
3. On a successful non-dry-run generation of an **issued** invoice, the bytes are
   archived once with `DocumentService.store_document(..., content_type=
   "application/xml", invoice_id=invoice.id)`; content-addressed, so a second
   download does not duplicate the blob. `DocumentService.SUPPORTED_TYPES` gains
   `application/xml`.
4. No new chat/MCP tool in this iteration (the API is the surface); the tool
   registry's `invoice.*` set is unchanged.

## E. Migration 039 — the fields the standard needs

`039_einvoice_fields.py` (down_revision `038`), three nullable columns on
`invoices`:

| Column | Type | Why |
|---|---|---|
| `buyer_reference` | `VARCHAR(100) NULL` | BT-10; required for a Factur-X document (the French mandate expects one), optional for core EN 16931 |
| `payment_means_code` | `VARCHAR(3) NULL` | BT-81 (UNTIDD 4461), e.g. `30` credit transfer, `58` SEPA credit transfer |
| `vat_exemption_reason` | `VARCHAR(500) NULL` | BT-120, required when a line is `E` |

Accepted on invoice create/update (drafts only, like every other field), emitted
in the invoice response. The screenshot-level rule of F63 still holds: a draft
is editable, an issued invoice is not.

## F. Tests

Baseline: api **2514 passed / 20 skipped**, chat-ui **145**.

1. `api/tests/unit/test_e_invoice.py` — the mapping and the rules on hand-built
   rows:
   - a two-line invoice (20% and 0%) produces category `S` at 20 and `Z` at 0,
     line VAT summing to the invoice's VAT, and BR-CO-10/15/17 pass;
   - an exempt line without a reason is refused (`e_invoice_vat_inconsistent`
     or the BT-120 violation — one code, asserted);
   - reverse charge without the buyer's VAT id is refused (BR-AE-02/03);
   - a total edited to disagree with the lines is refused by BR-CO-10/15;
   - a draft (no reference) is refused (`e_invoice_not_issued`);
   - determinism: two builds of the same invoice are byte-identical;
   - **cross-syntax equality**: every BT in the UBL document is present with the
     same value in the CII document (a table-driven comparison of the parsed
     trees), so the two serialisers cannot drift.
2. `api/tests/unit/test_e_invoice_routes.py` — the two endpoints, the 422 body
   shape (`code` + `violations[]`), the `Content-Disposition`, `dry_run` JSON,
   and that a valid document archives exactly once (two downloads → one
   `Document` row, same `content_sha256`).
3. `api/tests/integration/test_e_invoice_pg.py` — **real Postgres**, the deployed
   schema (schema-only clone, same fixture pattern as F64-1), through HTTP:
   entity + COA + contact + approved invoice → `GET …/e-invoice?format=ubl`
   parses, totals match the invoice, `format=cii` parses with the Factur-X
   guideline id, and the archive row exists. Skipped unless
   `CASH_BASIS_TEST_DATABASE_URL` is set (same variable, same scratch rule).
4. `api/tests/unit/test_invoice_validators.py` (or the existing invoice tests) —
   the three new fields round-trip through create/update and appear in the
   response; a non-draft cannot change them.

## G. Definition of done (loop discipline)

1. Contract committed first (this file), then one atomic implementation commit.
2. `pytest api` green with the baseline plus the new tests; `pytest chat-ui` 145.
3. **Independent verifier** reads the diff against this contract; every finding
   fixed or answered in a `Verification rounds` section.
4. **Real Postgres scratch database** (schema-only clone, created and dropped,
   confirmed gone): the integration file passes, including the HTTP probe.
5. `alembic upgrade head` on the scratch clone applies 039 cleanly and
   `downgrade` removes it (both directions exercised).
6. Diff touches only: `docs/loop/f64/CONTRACT-F64-2.md`,
   `api/alembic/versions/039_einvoice_fields.py`,
   `api/src/models/invoice.py`, `api/src/validators/invoice.py`,
   `api/src/services/e_invoice.py`, `api/src/services/document_service.py`,
   `api/src/services/invoice_service.py`, `api/src/routes/invoices.py`,
   `api/tests/**`. **No deploy.**

## H. Out of scope

- **Transmission**: Peppol SMP/AS4, French PDP, KSeF, FatturaPA, Veri\*factu,
  Turkish e-Fatura. Those are access-point products (hosted).
- **Peppol BIS conformance**: endpoint identifiers (BT-34/BT-49) need a
  participant registry this ledger does not hold.
- **Hybrid Factur-X**: embedding the CII XML in a PDF/A-3 (F64-2c).
- **Supplier import** (F64-2b): parsing a supplier's UBL into a draft bill.
- **Credit notes as 381**: `credit_notes` stores a total and a reason but no
  lines, so a conformant document cannot be built (F64-2b adds lines).
- **Official XSD/Schematron validation** (F64-2d).
- Any change to the tax engine, the chart of accounts, or the FX model.
