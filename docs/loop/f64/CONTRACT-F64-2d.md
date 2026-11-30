# CONTRACT F64-2d — official EN 16931 and PDF/A validation

Source: `docs/loop/f64/PLAN.md` (F64-2d: "turns 'we implement EN 16931
rules' into 'the artefact validates'") and `CONTRACT-F64-2c.md` §D (PDF/A-3
conformance is this iteration's verdict). Until now the e-invoice gate is a
Python re-implementation of the business rules (F64-2a); nothing has ever run
the **official** artefacts against the output. This iteration vendors them,
runs them, and fixes what they find.

The probe already found a real defect: both syntaxes pass the official XSDs,
but the official Schematron rejects every invoice from the live book with
**BR-CL-14** (country codes must be ISO 3166-1) because entities store
`United Kingdom`, not `GB` — plus two syntax-specific warnings (CII
`ram:CalculatedAmount`, UBL line-level `cac:TaxTotal`). So this is not a
read-only validator: the generator changes too.

| Iteration | Scope |
|---|---|
| **F64-2d (this contract)** | Official XSD + Schematron validation for CII and UBL, the generator corrections it forces, a structural PDF/A-3 audit, and a named status when an artefact cannot be run |
| Later | veraPDF-grade PDF/A validation as a deploy option; CIUS/Peppol rule sets |

## A. The artefacts (vendored, pinned, attributed)

Under `api/src/einvoice_validation/`:

| Path | What | Source | Licence |
|---|---|---|---|
| `cii/` | UN/CEFACT D16B SCRDM subset XSD tree (uncoupled code lists, ~1.1 MB) | `ConnectingEurope/eInvoicing-EN16931` `cii/schema` | EUPL 1.2 |
| `ubl/` | the OASIS UBL 2.1 XSD set the invoice imports (`maindoc/UBL-Invoice-2.1.xsd` + `common/`, ~1 MB) | OASIS UBL 2.1 OS package | OASIS |
| `xslt/EN16931-CII-validation.xslt` | the official compiled Schematron (716 KB) | `ConnectingEurope/eInvoicing-EN16931` `cii/xslt` | EUPL 1.2 |
| `xslt/EN16931-UBL-validation.xslt` | the official compiled Schematron (880 KB) | same, `ubl/xslt` | EUPL 1.2 |
| `PROVENANCE.md` | URL, version/commit, SHA-256, licence per file | — | — |

A test asserts every vendored file's SHA-256 against `SHA256SUMS`, and the
runtime check rejects an **unlisted** file as well as a modified one. The
artefacts are code, not configuration: a self-hosted install validates
offline, with no network call at request time.

**Engine.** XSD and the XSLT run through `lxml` (already installed via
`ofxparse`; declared explicitly). The official compiled Schematron uses
XSLT 2.0 functions despite its `version="1.0"` declaration, so `lxml`'s
libxslt cannot run it: `saxonche` (SaxonC-HE, ~105 MB installed) is added to
`pyproject.toml` as a **required** dependency, and is **import-guarded** —
when the wheel is unavailable the report says `schematron: unavailable`,
never a pass. `PROVENANCE.md` records the SaxonC version used for the proof.

## B. The service — `EInvoiceValidationService.validate`

New module `src/services/einvoice_validation.py`.

`validate(db, invoice_id, *, syntax, profile) -> OfficialValidation`

1. Assemble the document through `EInvoiceService.assemble` — **not**
   `build` — and render the requested syntax. `build` runs the Python rule
   gate, which would turn the validation report into a 422 on exactly the
   invoices a dry run exists to diagnose; the Python violations are already
   answered by `validate_only`.
2. **XSD**: `lxml.etree.XMLSchema` over the vendored schema (compiled once
   per process, cached); errors become `{source:"xsd", message, line, column}`.
3. **Schematron**: SaxonC compiles the vendored XSLT once per process; the
   SVRL `failed-assert` elements become
   `{source:"schematron", rule:<id>, flag:<fatal|warning>, message, location}`.
4. `valid` is true only when XSD and Schematron both pass (a missing engine is
   `unavailable`, which is not a pass and sets `valid: null` with
   `status: "unverified"`).
5. Response: `{status: "pass"|"fail"|"unverified", syntax, profile, xsd:{status,
   errors[]}, schematron:{status, violations[]}}`.

Routes (additive, no existing behaviour changes):

- `GET /api/v1/invoices/{id}/e-invoice?dry_run=true` gains `official` beside
  the existing Python-rule report; `?syntax=cii|ubl` selects the artefact set.
- `GET /api/v1/invoices/{id}/factur-x?dry_run=true` answers JSON: the CII
  official validation **and** the PDF/A structural audit of the hybrid.

## C. Generator corrections (what the artefacts found)

1. **ISO country codes (BR-CL-14, fatal).** `EInvoiceService.assemble`
   normalises each party's country: a 2-letter code is uppercased and must be
   in ISO 3166-1; a known name is mapped (`United Kingdom → GB`, the EU/EEA
   and common trading partners); anything else refuses
   `country_not_iso` naming the party and the value. No silent drop and no
   guessed code. Entity and contact data are untouched — normalisation is at
   generation, because the stored value is a presentation fact.
2. **CII `ram:CalculatedAmount` removed from the LINE's
   `ram:ApplicableTradeTax` only** (CII-SR-182, warning). The header-level
   element stays — BT-117 requires it — and it is emitted first in the
   TradeTax sequence because the schema orders it there.
3. **UBL line-level `cac:TaxTotal` removed** (UBL-CR-561, warning). The
   document-level tax totals carry BT-117; the line's category and rate
   (BT-151/152) carry the rest. **Zero-rated lines now emit their rate**
   (`Percent`/`RateApplicablePercent`, BT-152 = 0) in both syntaxes — the
   official BR-Z-05 requires it. The importer derives a missing line VAT by
   **flooring** (`net × bp // 10000`, matching `tax_rate_service.tax_from_net`),
   so a generated document re-imports to the same totals.
4. After these, a representative invoice from both syntaxes has **zero**
   failed assertions from the official artefacts. Any later failure is a
   regression the gate reports.

## D. PDF/A-3 — a structural audit, honestly labelled

`FacturXService.audit(payload) -> PdfAudit` checks what can be checked
offline and reports each fact:

| Check | Meaning |
|---|---|
| `xmp_present`, `pdfaid_3b`, `fx_fields` | the packet exists, declares PDF/A-3 B and the Factur-X facts |
| `af_entry`, `uf_entry`, `subtype_xml`, `embedded_file` | the attachment linkage |
| `output_intent` | an ICC output intent exists (PDF/A requires one; WeasyPrint emits none today) |
| `fonts_embedded` | every font is embedded |
| `header_1_7` | the PDF version |

`status` is `"structure-pass"` when every structural check passes and
`"structure-fail"` with the failing checks otherwise; **`conformance` is
`"unverified"` unless `VERAPDF_BIN` names a veraPDF CLI**, in which case the
audit runs it (subprocess, bounded timeout) and records its verdict and
report path. The contract never calls a structure-only result "PDF/A-3
conformant": the response and the docs say `conformance: unverified`, and
`output_intent: false` on a WeasyPrint source is the expected finding until
the renderer or a post-processor supplies one.

## E. Refusals

| Code | When |
|---|---|
| `country_not_iso` | a party's country is neither a 2-letter ISO 3166-1 code nor a known name (422, names the party and the value) |
| `validation_artefact_missing` | a vendored schema/XSLT is absent, modified, or unlisted (500 on the first validation, a deploy defect — never a silent pass) |
| `validation_engine_unavailable` | `saxonche` cannot be imported: reported as `unavailable` in the body, never raised; `valid` is `null` |

## F. Tests

Baseline: api **2749 passed / 51 skipped**, chat-ui **156**.

1. `api/tests/unit/test_einvoice_validation.py` — artefact digests; CII and
   UBL XSD pass on a representative document; a mutated document fails with
   the expected XSD error; the official Schematron reports **zero**
   failed-asserts for the representative document; a mutated country fails
   BR-CL-14; the `unavailable` path is exercised by making the Saxon import
   fail (never a pass).
2. `api/tests/unit/test_einvoice_country_codes.py` — the map (United Kingdom
   → GB, a sample of EU names), two-letter pass-through, unknown refuses
   `country_not_iso` naming party and value; both syntaxes carry the code.
3. `api/tests/unit/test_facturx_audit.py` — the structural audit on a real
   hybrid (structure-**fail** on a WeasyPrint-shaped source because it has no
   output intent; a synthetic source with one passes; `output_intent` is
   recorded honestly) and on a PDF with the XMP stripped (structure-fail
   names the check).
4. `api/tests/unit/test_einvoice_validation_routes.py` — the `dry_run`
   additions on both routes, including `unverified` propagation.
5. Existing e-invoice tests updated only where the two removed elements were
   asserted; `chat-ui` untouched.

## G. Definition of done (loop discipline)

1. Contract committed first; one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 156.
3. **Independent verifier**, every finding fixed or answered.
4. **Real Postgres**: the validation route runs against a PG-seeded invoice
   (no migration; schema is unchanged at 046), then the scratch DB is dropped.
5. **The live book**: generate and validate one live invoice from a data
   clone at head — the BR-CL-14 failure is gone after the normalisation.
6. The GBP book's reports are byte-identical (no ledger change); the
   e-invoice output changes only in the ways §C states, pinned by tests.
7. Diff: `docs/loop/f64/CONTRACT-F64-2d.md`,
   `api/src/einvoice_validation/**` (vendored),
   `api/src/services/{e_invoice,einvoice_validation,factur_x}.py`,
   `api/src/routes/invoices.py`, `api/pyproject.toml`, `api/tests/**`.
   **No deploy.**

## H. Out of scope

- **veraPDF as a bundled dependency**: the audit is structure-only unless a
  `VERAPDF_BIN` is provided. PDF/A-3 non-conformance of a WeasyPrint source
  (no output intent) is documented, not fixed here.
- **Peppol BIS / national CIUS rule sets**: EN 16931 core only.
- **Bank account identifiers (BT-84/BT-91).** An invoice that carries a
  credit-transfer payment means code but no account identifier fails
  CII-SR-470 / UBL BR-61. The validator reports it; the ledger has no field
  to supply one, so adding bank details to the invoice/e-invoice flow is a
  later iteration. Invoices without a means code — the live book's shape —
  validate cleanly.
- **Signing, archiving (PDF/A-3 long-term) and XAdES**: later.
- Any change to FX, settlements, revaluation, cash basis, bills, or the
  invoice PDF template.
