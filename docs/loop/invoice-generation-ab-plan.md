# Invoice generation — A & B (self-hosted minimum), then the hosted backlog

**Decided:** 2026-11-28. Build A and B now; C–F go to `backlog/002`.
**Found by:** "we generate transaction entries but never generate the invoice
itself" — the generator exists (`InvoiceService.generate_pdf`,
`GET /api/v1/invoices/{id}/pdf`), but it prints a hardcoded seller block, it is
unreachable from the UI, and nothing keeps the copy that was sent.

Order: **F52 → F53 → F54**, each verified before the next.

---

## F52 — The seller's own identity, and a PDF that prints it

**Why.** `generate_pdf` renders the template with `invoice`, `pence_to_pounds`
and `now` only (`api/src/services/invoice_service.py:715-719`), so
`invoice_template.html:201-206` falls back to literals — *"Agentic Accounting
Ltd, 71-75 Shelton Street, London"* — on **every** invoice. A legal document that
names a different company is worse than no document. The template's
`| default(...)` fallbacks must be **removed**, not overridden: a fallback that
prints someone else's address is the defect.

**Boundaries.** One home for the seller: the **entity** (name and VAT number
already live there). Do not add a second company-profile table, and do not read
the `business.set_profile` Contact card — that tool stays as it is, and F52 does
not change its behaviour. No invoice table change (invoices are not
entity-scoped yet; that is `backlog/002`).

**Work.**

1. `api/src/models/entity.py`: add nullable seller-identity columns —
   `address_line1`, `address_line2`, `city`, `postcode`, `country` (default
   `United Kingdom`), `company_number`, `email`, `phone`. Migration
   `029_entity_seller_identity.py` (revision `"029"`, down_revision `"028"`),
   same style as 026–028, working downgrade.
2. Validators `api/src/validators/entity.py`: add the fields to
   `EntityCreate`, `EntityUpdate` (all `Optional`) and `EntityResponse`.
   pydantic v2 **silently drops unknown kwargs** — a field missing from a
   validator disappears with no error, so assert each one round-trips.
3. Service/route: the existing entity create/update path must carry them
   (check `EntityService` and `routes/entities.py` actually assign the new
   attributes; a validator field alone does nothing).
4. `InvoiceService`: split `generate_pdf` into
   - `render_invoice_html(db, invoice) -> str` — resolves the seller and renders,
   - `generate_pdf(db, invoice) -> bytes` — `render_invoice_html` → WeasyPrint.
   The split exists so the rendered HTML is testable without a browser engine.
5. Seller resolution: reuse `_resolve_invoice_entity` (`invoice_service.py:211`)
   — same scope decision as the GL posting, so the invoice and its journal can
   never name different companies. If it returns `None`, or more than one active
   entity exists, raise **422 `seller_identity_incomplete`** (or the existing
   multi-entity error) naming the problem; never fall back to a literal.
6. Required seller fields: `name`, `address_line1`, `city`, `postcode`. If
   `vat_registered`, `vat_number` is required too (a UK VAT invoice must show
   it). Missing any → 422 listing the missing fields. A non-VAT-registered
   seller needs no VAT number and must not be blocked.
7. Template: print the real values; drop every `| default(...)` in the seller
   block; omit the VAT line when the seller is not registered.

**Acceptance criteria.**
- An invoice for an entity with an address renders HTML naming that entity, its
  address and (when registered) its VAT number, and containing **no** literal
  `Shelton Street` and no `Agentic Accounting Ltd` unless that is the entity's
  own name.
- Two active entities produce two different seller blocks; with more than one
  active entity the PDF is refused with a message saying why.
- An entity without `address_line1`/`city`/`postcode` → 422 naming the missing
  fields; a VAT-registered entity without `vat_number` → 422; unregistered →
  fine.
- `GET /api/v1/invoices/{id}/pdf` still returns `application/pdf` bytes that
  open as a PDF.
- Full api suite green; the four raw-SQLite `entities` DDLs
  (`tests/unit/test_formance_reports.py`,
  `tests/integration/{test_orchestrator_e2e,test_entity_setup_e2e,test_multi_entity_e2e}.py`)
  gain the new columns.

---

## F53 — Keep the copy that was sent

**Why.** The PDF is generated on demand, so "the invoice we sent" is not a fact
anywhere: change an address or a line and the sent document changes with it. A
self-hosted book needs the evidence.

**Work.**

1. Migration `030_document_invoice_link.py` (revision `"030"`, down_revision
   `"029"`): `documents.invoice_id` (nullable, FK `invoices.id` `ON DELETE SET
   NULL`, indexed). Reversible.
2. `DocumentService.store_document` gains `invoice_id=None` and
   `commit: bool = True`. `send_invoice` calls it with `commit=False` so the
   reference, the document row and the status commit **together** — the existing
   helper commits internally today, which would publish a half-sent invoice.
3. `send_invoice`: after the `INV-YYYY-NNNN` reference is assigned and before the
   single commit — render the PDF, store it (`application/pdf`, filename
   `invoice-<reference>.pdf`, linked to the invoice), then commit once. If
   rendering fails the send fails: an invoice is not "sent" unless its document
   exists.
4. `GET /invoices/{id}/pdf`: **serve the archived document when one exists**,
   and only render for a draft that has never been sent. Response header
   `X-Invoice-PDF-Source: archived|rendered` so the difference is visible.
5. `InvoiceResponse` gains `pdf_document_id: uuid | None` (None until sent).

**Acceptance criteria.**
- Sending an invoice creates exactly one `documents` row, `invoice_id` set,
  `content_sha256` present, content type `application/pdf`, and the bytes are a
  valid PDF whose text contains the invoice reference.
- The same invoice fetched twice returns byte-identical PDFs even after the
  entity's address is edited (archived copy wins); the header says `archived`.
- A draft that was never sent renders on demand (`X-Invoice-PDF-Source:
  rendered`) and no document row exists for it.
- A failed send (render error) leaves no `sent` status, no reference and no
  document row — one transaction.
- Full api suite green.

---

## F54 — A way for a human to do it

**Why.** `chat-ui/index.html` has no invoice screen at all (the only
`invoice`/`pdf` strings are the upload paperclip). Without a screen the feature
is API-only, which is not the self-hosted minimum.

**Boundaries.** Read + create + send + download, nothing else. No line editing,
no delete, no credit-note UI, no email, no customer link. Keep the panel's style
identical to the existing tabs; plain JS, existing fetch/notify helpers.

**Work.** A minimal Invoices panel: list (reference or `draft`, customer, date,
due date, status, total), a "New invoice" form (customer from the contacts list,
issue/due dates with `payment_terms` as the default offset, lines with
description/quantity/unit price/VAT rate), a "Send" action that surfaces 422s
readably, and a "Download PDF" action. Proxy the four calls through
`chat-ui/server.py` in the existing style (caller's token).

**Acceptance criteria.**
- From a clean state a user creates an invoice for an existing customer, sees it
  listed, sends it, and downloads a PDF that names the real seller.
- The line VAT rate choices are exactly the API's four; the total shown matches
  the API's.
- A send refused by the API (incomplete seller identity) shows the missing
  fields, not a stack trace.
- chat-ui suite green; `node --check` clean on the inline script.

---

## Deploy

Migrations 029 and 030 applied live (`alembic upgrade head`), services
restarted, the seven files rsynced, then the loop's usual live checks — including
one real invoice PDF fetched through the API and its text read back.

## Not in this plan

Delivery (email), hosted customer link, payment links, chat→invoice, entity
scoping of invoices. All of it is `backlog/002-invoice-generation-hosted.md`.
