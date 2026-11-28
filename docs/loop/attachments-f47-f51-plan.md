# Loop plan — attachments, duplicates, contact hygiene

Five atomic features from the attachment review (2026-11-28). Each is built,
verified, and committed separately. Test commands:

```
cd api && ./.venv/bin/python -m pytest -q          # currently 1659 passed, 12 skipped
cd chat-ui && ./.venv/bin/python -m pytest -q      # currently 83 passed
```

---

## F47 — Store the uploaded document and link it to the entry

**Goal.** The bill that justified an entry must be retrievable afterwards.

**Boundaries.** Do not change the extractor (`document_extract.py`) or the
classify pipeline. Do not add a second storage mechanism: `DocumentService`
(`api/src/services/document_service.py`, MinIO, content-addressed
`documents/{digest}`, `documents` table, `/api/v1/documents` routes) already
exists and is the only place bytes are written. Do not touch chat-ui.

**Work.**
1. In `api/src/routes/orchestrator.py` `document()`: after the guards and
   BEFORE/after extraction (bytes are already in memory here), store the upload
   through `DocumentService` and remember the returned document id. A storage
   failure must NOT block the preview — log it and continue (the entry matters
   more than the copy), and report `document_id: null`.
2. Link: add `documents.transaction_id` (nullable FK, `ON DELETE SET NULL`) if
   the model lacks it — migration `027_document_link` — and set it to the draft
   id when the preview creates one. Content addressing means a second upload of
   identical bytes reuses the same object (no duplicate blob).
3. Response gains `document_id` (string|null) beside `source_text`/`filename`.
4. Add `GET /api/v1/documents/{id}/content` is already provided by the existing
   router — do not duplicate it.

**Success criteria.**
- Uploading a PDF creates exactly one `documents` row and one MinIO object; the
  response carries its id; the draft's id is on that row.
- Uploading the SAME bytes twice reuses one object (digest-keyed) and does not
  create a second blob; the second response may carry the same `document_id`.
- A storage failure yields a preview with `document_id: null` and a warning log
  (test with a patched service that raises).
- Full api suite green; new tests cover the three points above.

---

## F48 — Capture the supplier's invoice number and refuse a duplicate

**Goal.** "Have I already entered this bill?" must be answerable.

**Boundaries.** Do not invent a second reference field on the ledger:
`transactions.reference` stays the JE reference assigned at posting. The
supplier's own number goes in a NEW nullable column
`transactions.document_reference` (migration `028_document_reference`), plus an
index on `(contact_id, document_reference)`.

**Work.**
1. The `supplier-invoice` classifier already extracts facts; add the invoice
   number to the facts model IF the existing model has no field for it (check
   `api/src/validators/*facts*` / constructors). Extracted values only — never
   invent one.
2. `_classify_and_preview`: when a `supplier-invoice` preview has both a
   contact and a document reference, look for an existing transaction
   (status in draft/posted) with the same contact and the same
   `document_reference`; if found, return a structured refusal
   `duplicate_document` (409 through the route) naming the existing
   transaction id, amount and status. Nothing is created in that case.
3. Persist the reference on the draft created by the preview.

**Success criteria.**
- The same invoice number + same supplier twice → second attempt returns 409
  `duplicate_document` with the existing transaction id; NO new draft row.
- Same supplier, different number → allowed.
- Same number, different supplier → allowed.
- A document whose number cannot be read still previews (no reference stored).
- Full api suite green; each point above has a test.

---

## F49 — A description a human can read

**Goal.** Ledger rows must not carry the OCR dump.

**Boundaries.** Only the description *for document uploads* changes. A chat
message keeps its current description (the message, 300 chars). Do not touch
the constructors' posting descriptions.

**Work.**
1. Build the preview description from the facts: supplier/customer name +
   ("invoice"/"bill"/"receipt" per skill) + reference when known + effective
   date, e.g. `Jersey Telecom invoice JT-2026-8841, 12 Nov 2026`.
2. When no contact is known, fall back to the first non-empty line of the
   extracted text, stripped and truncated to 80 chars — never the whole blob.
3. Cap the result at 120 chars, collapse whitespace, and never let it be empty
   (fall back to the skill id).

**Success criteria.**
- An uploaded invoice produces a description containing the supplier name and
  the invoice number, and shorter than 121 characters, with no newlines.
- A document with no readable supplier uses ≤ 80 chars of its first line.
- Chat-message descriptions are byte-identical to before (existing test proves
  it).
- Full api suite green; tests for all three.

---

## F50 — Ask instead of silently creating a near-duplicate supplier

**Goal.** "RYMAN STATIONERY" must not become a second Ryman.

**Boundaries.** Reuse the F46 machinery: `counterparty_required` on the row,
the preview's `suggested_counterparty`, and the UI's existing "Who was this
paid to?" box. Do NOT add a new UI dialog. Do not make matching fuzzy enough to
merge genuinely different suppliers: exact (case/space insensitive) stays an
automatic match, as today.

**Work.**
1. `ContactService.find_similar(db, name, limit=3)` — normalise
   (lowercase, collapse spaces, strip punctuation and legal suffixes ltd/limited)
   and score: equal-after-normalisation = 1.0; token-subset (all tokens of one
   name present in the other) = 0.9; `difflib.SequenceMatcher.ratio() >= 0.8`.
   Return `[{id, name, type, score}]` ordered by score.
2. In `_classify_and_preview`: before `_resolve_contact` CREATES a new contact,
   call `find_similar`. If a candidate scores ≥ 0.8: do NOT create; set
   `counterparty_required=True`, `suggested_counterparty={"name": <best match>,
   "uses": null}`, and add `similar_contacts` to the preview payload. If the
   name matches an existing contact exactly, keep today's behaviour (attach,
   `created: false`).
3. The existing UI box pre-fills with the suggestion, so one click attaches to
   the existing supplier; typing the OCR'd variant would still create a new
   card, so also accept a "new supplier" confirmation only when the typed name
   differs from the suggestion — that is already how the box works (the value
   is what gets recorded).

**Success criteria.**
- With an existing "Ryman", a document naming "RYMAN STATIONERY" creates NO new
  contact; the preview requires a counterparty and suggests "Ryman".
- With an existing "Ryman", "Ryman Ltd" and "ryman" also resolve to it (no new
  card).
- "Ryman" vs "Ryder" (score < 0.8) does not block: the new contact is created.
- Exact-name capture still does not ask (no regression in the F46 tests).
- Full api suite green; tests for each point.

---

## F51 — Merge duplicate contacts

**Goal.** A twin created before F50 (or by hand) can be folded back into one
card, with its history.

**Boundaries.** No hard delete: the source is ARCHIVED (`status='archived'`,
the existing mechanism). Merge only within the same account, same type family
(supplier↔supplier, customer↔customer, other↔other; `both` may merge with
either). Refuse a self-merge with 422. Everything happens in one transaction.

**Work.**
1. `ContactService.merge(db, target_id, source_id, user_id)`:
   - load both, validate (exist, not archived, same type family, ids differ);
   - `UPDATE transactions SET contact_id=target WHERE contact_id=source`;
   - same for `invoices.contact_id` and any other FK to contacts found by
     grepping the models (report the list in the response `moved`);
   - sum `total_invoiced`, `total_paid`, `total_owing` from source into target;
   - archive the source; `instrument.log_event(event="contact_merged")`.
2. `POST /api/v1/contacts/{contact_id}/merge` body `{source_id}` → 200
   `{target: {...}, source_archived: true, moved: {...}}`; 404 unknown id,
   422 same id / type mismatch / already archived; owner/admin only.
3. chat-ui: in the Contacts panel, an "Edit" modal already exists — add a
   "Merge into…" control there (a select of same-type contacts) that calls the
   endpoint and reloads the list. Keep it small; the API is the deliverable.

**Success criteria.**
- Merging two suppliers moves every transaction, sums the balances, archives
  the source, and leaves no row pointing at the source.
- Self-merge and cross-type merge are refused (422) with a message.
- After the merge the drill-down/aging read against the target (a test asserts
  a transaction now resolves to the target's name).
- Full api suite green + chat-ui suite green; tests for each point.

---

## Run order

F47 → F48 → F49 → F50 → F51. Each: contract above → implement + tests →
independent verification (full suites) → commit on pass, revert on 3 failures.
