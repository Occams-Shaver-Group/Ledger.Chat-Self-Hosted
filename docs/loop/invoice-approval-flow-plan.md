# Invoice approval flow — the DR/CR goes through Entry preview

**Asked:** 2026-11-28. Move the Invoices panel from the bottom of the left
column to above the Entry preview; the selected invoice opens as a card; saving
it as a draft shows the DR/CR in the **Entry preview** for approve or reject,
using the existing approval workflow; on approval the entry posts as normal, and
only then is the invoice available to download or send.

Order: **F55 → F56**, F55 verified before F56 starts.

---

## What this changes, and why it is a real change

Today `send_invoice` is three jobs at once: it assigns `INV-YYYY-NNNN`, **posts
the GL entry**, and archives the PDF
(`api/src/services/invoice_service.py:362-400`). Two consequences the request
exposes:

1. **An invoice bypasses the approval workflow.** `_post_invoice_to_gl`
   (`invoice_service.py:334-400`) calls `TransactionService.post_transaction`
   **directly** — not `ensure_approved`. So a £50,000 invoice posts with no
   review, while a £500 chat entry needs one. That is a gap, not a design.
2. **"Approve" and "send" are the same click**, so the invoice is marked *sent*
   before anyone sent it, and there is no point at which a human sees the DR/CR
   before it hits the ledger.

The requested flow is the standard one: **approve → post → issue (download /
send)**. F55 moves the posting and numbering to approval and makes `send` mean
"issue this invoice": archive the PDF, mark it sent.

---

## F55 — Backend: approve posts, send issues

**Boundaries.** Do not touch the chat preview, `orchestrator.py`, or the F47–F54
document work beyond the call sites named here. No new invoice status: the
linked transaction's own status is the truth ("posted" ⇔ approved), so nothing
has to be kept in sync and an approval granted later by a second user needs no
hook.

**Work.**

1. Migration `031_invoice_transaction_link.py` (revision `"031"`, down_revision
   `"030"`): `invoices.transaction_id` (UUID NULL, FK `transactions.id`
   `ON DELETE RESTRICT`, indexed). Reversible. `Invoice` model gains the column
   and a `transaction` relationship.
2. **One builder, three callers.** Refactor `_post_invoice_to_gl` into
   - `build_invoice_postings(db, invoice) -> list[PostingCreate]` — AR 1100 Dr
     gross / Revenue 4000 Cr net / Output VAT 2210 Cr VAT, same accounts and the
     same missing-COA errors as today;
   - `post_invoice_gl(db, invoice)` — creates the transaction draft via
     `create_transaction` and **stores `invoice.transaction_id`**, but does not
     post;
   - `approve_invoice(db, invoice_id, user_id)` — the gate.
   The preview endpoint must use the **same builder**, so what is shown cannot
   drift from what posts.
3. `InvoiceService.preview_invoice(db, invoice_id) -> dict`: `{reference,
   legs: [{account_code, account_name, debit_pence, credit_pence, description}],
   subtotal, vat_total, total, balanced}`, where `balanced` is computed from the
   legs (sum debits == sum credits) and must be true — a preview that needs a
   plug leg is a bug, not a warning.
4. `approve_invoice(db, invoice_id, user_id)`:
   - only a `draft` invoice; assign the reference first if it has none
     (numbering on approval — a gap from a rejected draft is normal);
   - create the transaction draft (step 2) and commit it, so the id survives;
   - `ensure_approved(db, tx.id, user_id)` (the same gate every path uses) then
     `post_transaction`; return `{"status": "posted"|"pending_approval",
     "transaction_id", "approval_id"?}`;
   - **idempotent and retry-safe**: a second call with a posted transaction
     returns `posted` and posts nothing again; a second call while pending
     re-runs the gate (that is how the chat flow retries after an approval is
     granted) and never creates a second transaction.
5. `send_invoice`: **remove the GL posting.** Require the linked transaction to
   exist and be `posted` (else **422 `invoice_not_approved`** telling the user to
   approve first); archive the PDF (F53, unchanged); `draft → sent`. Sent
   invoices keep their archived copy semantics.
6. `reject_invoice(db, invoice_id)`: a draft only. Discard the linked
   transaction **draft** (nothing to reverse if it never posted), then delete the
   draft invoice row. If the linked transaction is already `posted` → 422
   (`invoice_already_posted`) pointing at cancel/credit note. A posted invoice is
   never deleted.
7. Routes: `GET /invoices/{id}/preview`, `POST /invoices/{id}/approve`,
   `POST /invoices/{id}/reject`. `InvoiceResponse` gains `transaction_id` and
   `transaction_status`.

**Acceptance criteria.**
- Create → preview shows AR Dr `gross`, Revenue Cr `net`, VAT Cr `vat` (omitted
  when zero), `balanced: true`.
- Approve below the £500 threshold: the transaction is **posted**, the invoice
  still `draft`, `transaction_id` set, reference assigned, **and a second
  approve posts nothing new** (count the postings).
- Approve at or above the threshold: `pending_approval` with an approval id, the
  transaction stays `draft`, **nothing is posted**; approving the request and
  calling approve again posts it — still exactly one transaction.
- `send` on an unapproved invoice → 422 `invoice_not_approved`, no PDF, no
  status change; on an approved one → archived PDF + `sent`, and **the ledger is
  not touched by send** (postings count unchanged).
- Reject a draft → invoice gone, its transaction draft gone, nothing posted.
  Reject a posted one → 422, nothing deleted.
- Full api suite green (baseline **1759 passed, 12 skipped**). Existing invoice
  tests that assume "send posts" are updated to the new contract — not deleted,
  and not weakened: each keeps asserting a posting, now at approval.

---

## F56 — UI: the card above the preview, and the flow

**Work.**

1. Move `#invoices-panel` out of the left books column and into the right
   `orch-pane`, **above** the "Entry preview" header. It keeps its own header and
   list; the preview area below it is shared with the chat preview.
2. Selecting an invoice (or `+ New`) **expands it as a card in place** — the
   details form (customer, dates, lines, VAT) inline, not the current modal.
   Creating saves a draft and keeps the card open.
3. On save (or on selecting a draft), fetch `GET /invoices/{id}/preview` and
   render the DR/CR into the **Entry preview** area in the same visual language
   as a chat preview: account code and name, debit or credit, amount, and the
   totals, with **Approve** and **Reject** buttons.
4. Approve → `POST /approve`:
   - `posted` → the preview area shows "Posted — nothing else to do", and the
     card reveals **Download PDF** and **Send**;
   - `pending_approval` → the preview shows the approval requirement and keeps
     Approve available (retrying after the approval is granted is the existing
     workflow), with no download/send yet.
   Reject → `POST /reject`, the card closes, the preview clears.
5. Send → archive + `sent`; the button becomes Download PDF only. A 422 is shown
   readably.
6. The shared preview area must not confuse the two sources: a chat message
   creates a chat preview and takes the area back; an invoice selection creates
   an invoice preview. Whichever was rendered last owns the area, and each clears
   its own buttons when replaced.
7. chat-ui tests: the moved panel's ids, the preview/approve/reject/send wiring,
   and the three new proxies in `chat-ui/server.py` (caller's token). `node
   --check` clean.

**Acceptance criteria.** From a clean book with a customer and a seller
identity: select → fill → save draft → the DR/CR appears in Entry preview →
Approve → posted, Download and Send appear → Download gives a numbered PDF →
Send marks it sent and archives it. Below £500 in one click; at or above it shows
the approval requirement instead of posting.

---

## Deploy

Migration 031 applied live (`alembic upgrade head`), services restarted, and the
flow walked once on thebrick against the real API (create → preview → approve →
send), then the PDF fetched and its text read back.

## Not in this plan

Email delivery, customer links, entity scoping of invoices (all
`backlog/002`), and any change to the chat's own preview or approval path.
