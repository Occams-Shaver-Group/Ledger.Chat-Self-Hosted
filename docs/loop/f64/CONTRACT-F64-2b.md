# CONTRACT F64-2b — supplier e-invoice import (a supplier's UBL/CII → a draft bill)

Source: `docs/loop/f64/PLAN.md` (F64-2b), the owner decision that self-hosted
scope includes **import**, and `CONTRACT-F64-2.md` (F64-2a), whose semantic
model this reuses in the other direction.

EU suppliers increasingly send an e-invoice instead of a PDF. This iteration
turns one into a **draft bill** in the ledger — never a posted one: the existing
approval gate still decides what reaches the books. It refuses, by name, any
document whose arithmetic or tax mapping it cannot reproduce exactly.

## A. What is accepted, and what is refused

| Input | Result |
|---|---|
| UBL 2.1 `Invoice` (root `{urn:oasis:…:Invoice-2}Invoice`) | parsed |
| CII `CrossIndustryInvoice` (root `{urn:un:unece:…:CrossIndustryInvoice:100}`) | parsed |
| anything else | `e_invoice_import_unsupported` (422) |
| invoice type code **381** (credit note) or any code other than 380 | `e_invoice_import_not_an_invoice` (422) — a credit note is not a bill, and reversing one is a different flow |
| a line with VAT category **AE** (reverse charge) | `e_invoice_import_reverse_charge_unsupported` (422) — the purchase-side reverse-charge posting is a tax-engine change, explicitly out of scope |
| currency ≠ the entity's currency | `e_invoice_import_currency_unsupported` (422) — FX is F64-3; never convert |
| an XML with a DOCTYPE, or larger than 5 MB | `e_invoice_import_unsafe` (422) — an e-invoice never needs a DTD, and refusing one closes entity-expansion attacks |
| totals that do not add up | `e_invoice_import_arithmetic` (422) with the offending figures |
| a document-level or line-level allowance/charge (BG-20/BG-21) | `e_invoice_import_allowances_unsupported` (422) — this importer does not allocate them, and dropping them would misstate the bill |
| an invoice addressed to another company (buyer VAT ≠ the entity's) | `e_invoice_import_wrong_buyer` (422) |
| no single active entity to book to | `e_invoice_import_no_entity` (422) |
| the same supplier + the same invoice number already in draft/posted | `e_invoice_import_duplicate` (409) naming the existing transaction — **the F48 rule itself**, not a second implementation |
| a supplier card that is neither matched nor explicitly allowed to be created | `e_invoice_import_supplier_unknown` (422) with up to five candidates |
| the account the caller named is not an expense account in this entity's COA | `e_invoice_import_account_invalid` (422) |

Every 422 carries `violations[]` in the F64-2a shape
(`{rule, bt, message}`), so a client can show all the problems at once.

## B. The arithmetic gate (never import a document that disagrees with itself)

Recomputed from the lines, and compared with the document's own totals:

- BT-106 (line extension total) = Σ line net;
- BT-110 (tax total) = Σ line tax, and each category's tax = base × rate
  (exact in pence, one penny of rounding slack as in F64-2a);
- BT-112 (grand total) = BT-106 + BT-110;
- a line's own `LineExtensionAmount` = quantity × unit price (one penny slack
  for suppliers that round).

A mismatch is refused, not "corrected": the supplier's document and our reading
of it must agree before anything is written.

## C. The mapping back to this ledger

| Document | Ledger |
|---|---|
| BT-1 number | `transactions.document_reference` (the F48 key, so the duplicate rule applies) |
| BT-2 issue date | `effective_date` |
| BT-9 due date | appended to the draft's description (`Bill SUP-… from … — due 2026-03-31`); the ledger has no bill-due column, and the AP aging derives dates from the entry |
| BT-5 currency | `currency` (must equal the entity's) |
| BT-48 buyer VAT | compared with the entity's VAT number: a document addressed to another company is refused |
| BG-4 seller | the supplier contact: `name`, address, `vat_number` = BT-31 |
| BG-25 line net | one DR posting per line on the caller's account |
| BT-151/152/117 | VAT group: category `S` → `vat_rate` label from the rate (`20%`, `8.25%`), input VAT to 2220; `Z` → `0%`, no VAT leg; `E` → `exempt`, no VAT leg |
| BG-22 grand total | CR 2000 trade creditors, the gross |
| BT-106 vs BT-109 | BT-106 (line extension total) is the sum of the lines; BT-109 must equal it — a difference is an unallocated allowance/charge and is refused |

The draft is created with `counterparty_required = True`, `status = draft`, and
the **source XML archived** (`application/xml`, linked by `transaction_id`) —
the document the bill was read from is kept exactly as received, and the
content-addressed store makes a second import of the same file cheap and
idempotent at the blob level.

**The expense account is the caller's, never inferred.** A line's description
("Consulting, March") cannot tell us whether it is 5000 Office Costs or 6100
Travel, and the capture flow's own rule is to ask rather than guess. The request
therefore requires `expense_account_code`; every line posts there.

## D. Supplier resolution (ask, don't answer)

In order:

1. **VAT identifier** — normalised (strip spaces/dots, upper-case) against
   `contacts.vat_number` on **any** card (a VAT id is a legal identity; a
   `both` contact is a supplier too); a single match wins.
2. **Exact name** — case-insensitive, trimmed, against `supplier`/`both`
   cards only (a customer with the same name is a different relationship); a
   single match wins.
3. **Similar name but no exact match** — refuse with
   `e_invoice_import_supplier_unknown` and up to five candidates. This is F50's
   rule: a near-duplicate is a question for the human, not a licence to create a
   second "Ryman".
4. **Nothing close and `create_supplier=true`** — create a supplier contact from
   the document (name, address, VAT id). Without the flag: refuse.

## E. API

`POST /api/v1/invoices/import-e-invoice` — multipart form:

| Field | Required | Meaning |
|---|---|---|
| `file` | yes | the XML (`application/xml`/`text/xml`/octet-stream) |
| `expense_account_code` | yes | the entity COA code every line posts to |
| `create_supplier` | no (false) | allow creating the supplier from the document |

Response `201`:
`{status: "draft", transaction_id, document_id, supplier: {id, name, created},
reference, issue_date, currency, totals: {line_total, tax_total, grand_total},
line_count, vat_groups: [{rate_bp, rate, category, base, tax}]}`.

The draft is then approved through the existing
`POST /api/v1/transactions/{id}/approve` path — no new posting route.

## F. Tests

Baseline: api **2549 passed / 26 skipped**, chat-ui **145**.

1. `api/tests/unit/test_e_invoice_import.py` — the parser on generated
   documents: build an EN 16931 invoice with `EInvoiceService` (F64-2a), import
   it, and assert every field round-trips (a **round-trip** test — the strongest
   proof the two directions agree). Then each refusal: 381, AE, USD, DOCTYPE,
   bad arithmetic, unknown supplier, missing/incorrect account.
2. `api/tests/unit/test_e_invoice_import_routes.py` — the endpoint: 201 shape,
   409 duplicate, 422 with `violations[]`, the file content type, and that no
   transaction exists after a refusal.
3. `api/tests/integration/test_e_invoice_import_pg.py` — **real Postgres**
   (schema-only clone, same fixture pattern): POST a generated UBL, assert a
   draft transaction with balanced postings (DR account + DR 2220, CR 2000), the
   `document_reference`, the linked archived document, and that a second POST
   returns 409. A CII document too, and one with an exempt line (no VAT leg).

## G. Definition of done (loop discipline)

1. Contract committed first, then one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 145.
3. **Independent verifier**; every finding fixed or answered in
   `Verification rounds`.
4. **Real Postgres scratch database** (schema-only clone of the deployed schema
   with 039 applied, created and dropped, confirmed gone).
5. Diff touches only: `docs/loop/f64/CONTRACT-F64-2b.md`,
   `api/src/services/e_invoice_import.py`, `api/src/routes/invoices.py`,
   `api/src/services/document_service.py` (only if a content type is missing),
   `api/tests/**`. **No migration of its own. No deploy.**

## H. Out of scope

- **Posting** the imported bill: it stays a draft; approval is the existing
  gate.
- **Reverse charge (AE)** and any other tax-engine change.
- **Credit notes (381)**: a credit is not a bill.
- **Foreign currency** (F64-3).
- **Automatic expense categorisation**: the account is the caller's.
- **PDF/A-3 Factur-X** (F64-2c) and **official XSD/Schematron validation**
  (F64-2d); this parser checks the business rules it needs, not the schema.
- Peppol transmission (hosted).


## Verification rounds (2026-11-29)

An independent verifier read the diff against this contract and returned
**PASS WITH FINDINGS** with eleven findings. All were resolved:

1. **MAJOR — BT-106 was read from the BT-109 element.** Both parsers read the
   tax-exclusive total as the line total, so a document whose
   `LineExtensionAmount` disagreed with its lines was accepted (a false 900.00
   behind a true 1000.00), and a valid document with a document-level charge was
   refused with a wrong VAT violation. BT-106 and BT-109 are now read from their
   own elements, Σ lines is checked against BT-106, BT-112 against BT-109 + BT-110,
   and a difference between BT-106 and BT-109 is an allowance this importer
   cannot allocate — refused by name (`e_invoice_import_allowances_unsupported`),
   never silently dropped. Line-level allowances are refused the same way.
2. **MAJOR — a standard-rated line with no rate was accepted as zero VAT.** Now
   BR-S-05: an `S` line must name a rate.
3. **MAJOR — the due date was parsed and discarded.** It is appended to the
   draft's description, as §C requires.
4. **MAJOR — supplier resolution could book a bill to a customer card, and a
   `both` contact was invisible.** The pool is `supplier`/`both` for names, and a
   VAT id matches any card (identity is identity). The create path now guards the
   20-character VAT column, clamps the country to two characters, and turns a
   unique-VAT clash into a named refusal instead of a 500.
5. **MAJOR — non-domain errors escaped as 500s.** Non-finite and over-precise
   decimals, a zero-value line, an inactive expense account and an ambiguous
   entity are all refused by name now.
6. **MINOR — `vat_groups` shape.** It carries `rate_bp`, the readable `rate`,
   the `category`, `base` and `tax`.
7. **MINOR — the archive is not atomic with the draft.** A storage failure after
   `create_transaction` (which commits) leaves a draft without its source XML.
   Accepted as a limit: the draft is a draft, visible and deletable; the source
   can be re-uploaded.
8. **MINOR — a misleading refusal.** `create_supplier=true` is offered only when
   there are no candidates (with candidates the answer is "choose one").
9. **MINOR — the upload was buffered before the size check.** The route reads
   `MAX_BYTES + 1`.
10. **MINOR (process) — the CII `BilledQuantity` namespace fix belongs to
    F64-2a.** It was committed separately, before this iteration.
11. **NIT — unused `buyer_name`.** It is now used: the buyer's VAT is compared
    with the entity's (`e_invoice_import_wrong_buyer`).

**Gap the verifier named and this contract now states:** a buyer check. A
supplier who sends another group company's invoice must not land in this ledger,
so BT-48 is compared with the entity's VAT number when both exist.

Verified after the fixes: `pytest api` 2580 passed / 31 skipped; chat-ui 150;
real Postgres 5/5 against the schema-only clone with 039 and 040 applied.


## Rebase note (2026-11-29, after verification)

While this iteration was being verified, `main` received PR #7 (issue #6): a
contact card now belongs to **one company's book** (`contacts.entity_id`,
migration 039). That landed on main before this work, so this branch was
rebased onto it, and two things changed as a result:

- **The migration was renumbered.** This contract's `039_einvoice_fields` is
  now **`040_einvoice_fields`**, `down_revision = "039"` (the contact scope).
  Both migrations apply cleanly in order on the schema-only clone:
  `038 → 039 (contacts) → 040 (e-invoice fields)`.
- **The supplier lookup is scoped to the company.** `_resolve_supplier` now
  reads `Contact` rows through `contact_service._book_scope(entity.id)` — the
  same predicate the capture path uses — and creates a supplier with
  `entity_id = entity.id`. Without this, an import could attach a bill to
  another company's card, which is the exact defect issue #6 fixed. The
  real-Postgres near-duplicate test seeds the candidate inside the entity's
  book, so the scoping is exercised rather than assumed.
