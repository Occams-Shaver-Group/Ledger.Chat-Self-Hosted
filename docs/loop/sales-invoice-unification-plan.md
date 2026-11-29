# Sales invoices: one sale, one document, one number

**Investigation and plan, 2026-11-29.** F57 is **delivered** (`beb34b3`, migrations
033–034, api 1830 / chat-ui 116 at the time). F58 (retrospective adoption) is
dropped by the owner.

## Decisions (owner, 2026-11-29)

1. **Invoice lines own their revenue account** — a nullable
   `invoice_lines.revenue_account_code`, falling back to `4000` when unset, and
   the posting groups net by account (one credit leg per account). Hand-made
   invoices get this too.
2. **A chat-requested invoice is exactly one line** — one description, one
   revenue account, one net value, one VAT rate. A request that describes more
   than one line is answered with a clarification telling the user to add the
   lines in the Invoices tab (or to start there). Complex invoices start from
   **New Invoice**.
3. **Both entry points approve through the existing workflow** — the same
   `POST /invoices/{id}/approve`, the same gate, the same numbering.
4. **`invoice_ref` stays** — it is the customer's own PO reference, printed on
   the document, and no longer confused with our `INV-YYYY-NNNN`.
5. **No ledger-only sale**: every sale captured in words produces an invoice
   document.
6. **Entity scoping now** — `invoices.entity_id`, resolved at creation and used
   by approve/send/PDF/preview; legacy rows fall back to the single active
   entity.
7. **F58 (adopt a posted sale) is not needed** on this book. The numbering gap
   it exposed in `approve_invoice` (early return before numbering) is recorded
   here and left alone until an adoption path exists.
**Reported:** the chat produced the correct accounting for *"I just sold GBP1000
of web development to ASYS.co.me, due in 30 days"* — but the New Invoice screen
stayed empty and no `INV-YYYY-NNNN` was issued. A sale can therefore exist as a
ledger entry with no physical invoice.

---

## What actually happens today (verified in code and on the live system)

| Step | Chat path (what the UI uses) | Invoice panel path |
|---|---|---|
| Understand the request | orchestrator classifies `sales-invoice` | the human fills a form |
| What is created | **nothing yet** — a preview | `POST /invoices` → an `Invoice` row |
| What approval does | creates a `Transaction` and posts it through the gate | `POST /invoices/{id}/approve` numbers it, creates its journal, posts |
| The number | `JE-YYYY-NNNN` (journal), **no invoice number** | `INV-YYYY-NNNN` |
| The document | none — nothing to print or send | PDF, archived on send |

Evidence:
- The orchestrator knows eleven constructors and **zero** references to
  `InvoiceService` (`grep -c InvoiceService api/src/services/orchestrator.py` → 0).
  `InvoiceService.create_invoice` is called from exactly two places:
  `routes/invoices.py:86` and `tool_executor.py:844` (the
  `/api/v1/chat/message` tool path, which the UI does not use).
- `sales-invoice` builds a balanced journal straight from facts —
  Dr AR 1100 / Cr Revenue per line account / Cr Output VAT 2210
  (`entry_constructors.py` `sales_invoice`). Its facts are already
  invoice-shaped: `customer_name`, `invoice_ref`, `invoice_date`, `due_date`,
  and `lines[{description, net_pence, vat_rate, revenue_account_code}]`.
- Live state for the reported sale: the contact `ASYS.co.me` exists (created by
  the capture), **no transaction and no invoice** — the sale is still a preview.
- `SalesInvoiceFacts.invoice_ref` is a **required** string, but a sale made in
  words has no invoice number to give: the classifier must invent one or ask for
  a number the system will issue anyway. It is a fact the document branch would
  supply itself.
  The one invoice in the book (`INV-2026-0001`) is the panel's, linked to its
  posted journal `JE-2026-0015`.

## Root cause

Two models of the same event, and the chat can reach only one.

A sale is modelled **twice**: as a *ledger entry* (constructors → `transactions`)
and as a *document* (`invoices` + `invoices.transaction_id` → its journal). The
link is one-way — an invoice can own a journal, but a journal cannot become an
invoice. The UI's chat talks to the orchestrator, which has no invoice skill, so
every sale captured in words takes the ledger-only branch. Invoice numbering is
assigned in `approve_invoice`, i.e. only on the document branch, so a chat sale
silently skips the `INV-` sequence. The ledger stays correct; the document — and
the numbering — are simply absent.

(The tool path can create invoices — `invoice.create` exists — but the app's
chat box does not use that path, and it needs the invoice's fields spelled out.)

## What it costs

- A sale with no document: nothing to send, nothing to file, no archived copy.
- Invoice numbers are assigned in approval order of *documents*, not of sales;
  a chat sale leaves no gap but consumes nothing, so the sequence reflects the
  panel's activity, not the business's.
- The same sale can be entered twice — once in chat, once in the panel — with
  no duplicate guard (the panel has none for sales; F48's guard is on supplier
  bills).

---

## Options

**A. Unify: `sales-invoice` creates the invoice (recommended).**
The chat's preview becomes an `Invoice` draft (with lines); approval runs
`approve_invoice` — number, journal, gate — and the panel's own card, PDF and
send then apply. One sale, one document, one number, one journal.

**B. Adopt: issue an invoice for a sale already posted.**
An "Issue invoice" action on a posted sale creates the `Invoice` draft, links
the existing journal (`invoices.transaction_id`), assigns a number and archives
the PDF — without posting a second time. Needed for the sales already booked
this way (and as the migration path for anything captured before A ships).

**C. Add `invoices.entity_id` first.**
The invoice module is single-entity: `_resolve_invoice_entity` refuses when more
than one entity is active (`invoice_service.py:211-230`). The chat's transaction
path *is* entity-scoped. Making chat create invoices without this would refuse
multi-entity sales that work today — so C is a prerequisite for A on a
multi-entity book, and unnecessary on this one (one active entity).

**D. Leave it and document it.** Rejected: it is the reported defect.

**Recommendation: A + C** (adopt is dropped — see decisions).

---

## Contract sketch — F57 (unify) and F58 (adopt)

### F57 — the chat's sale becomes an invoice

1. `_classify_and_preview`, skill `sales-invoice`: instead of constructing legs
   directly, create an **`Invoice` draft** from the facts —
   `contact_id` (resolve/create as today), `issue_date` = `invoice_date`,
   `due_date` = `due_date` or `issue_date + contact.payment_terms`, lines =
   facts lines with `quantity=1`, `unit_price=net_pence`, `vat_rate`, and (see
   open question 1) the line's revenue account.
2. The preview is rendered from `preview_invoice` — the same legs, so the Entry
   preview keeps its shape and the UI needs no new component.
3. Approval calls `approve_invoice` (numbering, journal, gate). Reject discards
   the invoice draft (already implemented).
4. `sales-invoice`'s own constructor stays for compatibility but is no longer on
   the chat path. The `invoice_ref` fact becomes optional and is **ignored** —
   the system numbers the invoice (open question 2).
5. The panel's invoice list/card sees the chat-created draft immediately; the
   user can complete or send it from there.

### F58 — issue an invoice for a sale already posted

1. `POST /invoices/{id}/adopt` (or `POST /sales/{transaction_id}/invoice`):
   creates a draft invoice linked to a **posted** sale transaction, with its
   lines derived from the journal (AR gross / revenue / VAT) and its dates from
   the transaction.
2. `approve_invoice` must handle "the journal is already posted" by **assigning
   the reference** — today it returns `posted` *before* numbering
   (`invoice_service.py:598-604`), so an adopted invoice would have no number.
   Fix that: number first, then short-circuit.
3. No second posting: the invoice's journal is the transaction that already
   exists.
4. The action belongs in the invoice panel (a "New from a posted sale" entry) and
   as a chat follow-up ("invoice that"), not as an automatic background job.

### Acceptance criteria

- "Sold £1,000 of web development to ASYS.co.me, due in 30 days" → preview shows
  AR Dr £1,200 / Revenue Cr £1,000 / VAT Cr £200 (20%), approve → `INV-2026-000N`
  issued, journal posted **once**, the panel lists it, Download prints it with
  the real seller.
- The number is in sequence with the panel's invoices; a rejected draft leaves a
  gap (existing behaviour) and is not reissued if a later number exists.
- Adopting a posted sale yields an invoice with a number, an archived PDF on
  send, and **no new posting** (count postings before/after).
- No duplicate sale: approving the same chat preview twice does not create two
  transactions (already true) and does not create two invoices.
- Existing invoice tests and the 1,812-test suite stay green.

### Risks

- **Per-line revenue accounts.** `InvoiceLine` has no account field; the
  constructor supports one per line. Without it, every chat sale posts to 4000.
  Either accept 4000 for now (a documented narrowing) or extend `InvoiceLine`
  with an optional account code (migration 033) and use it in
  `build_invoice_postings`. The latter is the honest fix and also improves
  hand-made invoices.
- **VAT rounding parity.** `_calculate_vat` floors per line; the constructor's
  `_vat_for_line` must agree — a penny difference between the preview and the
  posted invoice would be a bug users notice. Pin with a test that compares both
  for the same facts.
- **Entity scope.** See C. On a single-entity book nothing changes; on a
  multi-entity book F57 must refuse with the existing 409 rather than silently
  book to the wrong entity.
- **Two invoice paths.** The `invoice.create` tool remains; keep it, but it must
  produce the same shape (it does).
- **The 13 constructor skills.** Only `sales-invoice` moves. `supplier-invoice`
  has no document module (no purchase-bill table) — out of scope, and the F48
  duplicate check stays on the transaction path.

### Open questions (a human should settle these before build)

1. **Per-line revenue account on an invoice line** — add it (migration 033) or
   post every sales line to 4000?
2. **The `invoice_ref` fact** — ignore it (system numbers), or keep it as the
   *customer's* PO reference printed on the document?
3. **Entity scoping (C)** — needed now, or defer while one entity is active?
4. **Should a chat sale ever be ledger-only?** (e.g. "record the sale, I'll
   invoice later") — if yes, the classifier needs a second intent; if no, every
   sale produces a document.

### Sequencing

F58 (small: adopt + number-before-short-circuit) can ship first and fixes the
sales already booked. F57 is the real unification and needs open question 1
answered. Effort: F58 ~half a cycle; F57 one cycle with the rounding test.
