# CONTRACT F64-3c — period-end revaluation of foreign receivables

Source: `docs/loop/f64/PLAN.md` (F64-3) and `CONTRACT-F64-3.md` §E. 3a made
the ledger base; 3b realised the difference when cash arrived. This iteration
closes IAS 21's remaining step: at a reporting date, **open foreign monetary
items are retranslated at the closing rate**, the difference is recognised as
an **unrealised** exchange gain/loss, and the revaluation is **reversed** on
the first day of the next period so it never distorts what a later settlement
realises.

| Iteration | Scope |
|---|---|
| **F64-3c (this contract)** | Period-end revaluation of open foreign **sales invoices** (AR), with the paired reversal, and the cash-basis exclusion of both entries |
| F64-3b-2 (not built) | Supplier bills (AP) settlement differences — a bill is a transaction, not an invoice |
| F64-3c-2 (not built) | AP revaluation, and multi-period revaluation chains |

## The accounting model (IAS 21 §23, FRS 102 s.30, ASC 830)

- **Closing rate, supplied by the caller.** There is no rate feed in
  self-hosted scope; the caller states the closing rate per currency for the
  period end (`{"EUR": "0.90"}`). A rate is never defaulted or guessed.
- **The item.** An invoice's receivable was posted at the invoice-date rate:
  `carrying_base = ar_base` (the journal's 1100 debit, read from the journal —
  never recomputed). The closing translation is `revalued_base =
  round_half_up(invoice.total × closing_rate / 1e8)` over the **document**
  gross. `difference = revalued_base − carrying_base`.
- **The journal.** At `period_end`: `difference > 0` → **DR AR / CR 4910
  Unrealised Exchange Gain**; `difference < 0` → **CR AR / DR 5910 Unrealised
  Exchange Loss**. It balances by construction. A zero difference posts
  nothing and records nothing.
- **The reversal.** A second, swapped journal dated `period_end + 1 day` is
  posted in the same run. The pair is the standard "revalue at close, reverse
  on day one" treatment: the closing balance sheet shows the retranslated AR,
  the next period starts from the original carrying amount, and a later
  settlement (3b) still realises against the invoice-date rate.
- **Separate accounts.** Realised (4900/5900, 3b) and unrealised
  (4910/5910) differences are different facts and must not share an account:
  a report can then show the realised P&L and the period-end revaluation
  separately.
- **The document is untouched.** `invoices.subtotal/vat_total/total`, the PDF
  and the e-invoice keep the document currency and its amounts.

## A. What changes

### A.1 Chart of accounts — the unrealised pair

Every shipped template gains:

| Code | Name | Category | Type |
|---|---|---|---|
| `4910` | Exchange Gain (unrealised) | Revenue | Revenue |
| `5910` | Exchange Loss (unrealised) | Expense | Expense |

Existing entities do not get them silently; the run refuses by name
(`fx_revaluation_account_missing`) until the codes exist with the right
category/type. (A zero-difference item needs neither account.)

### A.2 Schema (migration 044, `down_revision = "042"`)

`fx_revaluations` — one row per invoice per period end:

| Column | Type | Meaning |
|---|---|---|
| `id` | UUID PK | |
| `invoice_id` | UUID FK `invoices(id)` ON DELETE CASCADE | |
| `entity_id` | UUID FK `entities(id)` ON DELETE SET NULL | scope snapshot |
| `period_end` | DATE NOT NULL | the reporting date |
| `currency` | VARCHAR(3) NOT NULL | the invoice's currency |
| `closing_rate_e8` | BIGINT NOT NULL | base minor per document minor × 1e8 (the caller's fact) |
| `carrying_base` | INTEGER NOT NULL | the journal's AR base at the invoice rate |
| `revalued_base` | INTEGER NOT NULL | the document gross at the closing rate |
| `fx_difference` | INTEGER NOT NULL | `revalued_base − carrying_base` |
| `revaluation_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT | the period-end journal |
| `reversal_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT | the day-one reversal |
| `created_at` | timestamptz NOT NULL DEFAULT now() | |

`UNIQUE(invoice_id, period_end)` — one revaluation per item per period; a
re-run is idempotent. Index `(entity_id, period_end)`.

### A.3 The service — `FxRevaluationService.run`

`run(db, *, entity_id, period_end, rates: dict[str, str]) -> RevaluationResult`

1. Parse every rate with `fx.parse_rate_e8` (`fx_rate_invalid` on zero,
   negative, junk or >8dp), uppercasing currency keys.
2. Resolve the entity scope exactly as invoices do (explicit id, otherwise
   the single active entity; the usual 409 when ambiguous).
3. Select the entity's **open foreign invoices** in those currencies:
   `exchange_rate_e8 IS NOT NULL`, status in `sent|viewed|overdue|paid`
   (`paid` by declaration is still an open receivable), a linked journal that
   is `posted`, no settlement row, no credit note. Same-currency invoices and
   drafts never enter the run.
4. Per invoice, in one transaction each:
   - `carrying_base` = the journal's 1100 debit minus credit (read, not
     recomputed); zero/absent → `invoice_journal_malformed`.
   - `revalued_base = fx.translate(invoice.total, closing_rate_e8)`;
     `difference` as above. Zero → skip (no journal, no row).
   - Resolve `4910`/`5910` for the sign of the difference, validating
     category/type — missing or wrong → `fx_revaluation_account_missing`.
   - Post the period-end journal and the reversed journal, both base-currency
     and rate-less, with deterministic keys
     `uuid5("fx-revaluation:{invoice}:{period_end}:{leg}")`; insert the row.
   - Already revalued for this period → skip (do not re-post).
5. Response: the created rows, the skipped invoices, and per-currency totals
   of the differences. A re-run over the same period creates nothing.

Crash window (implementation note): `create_transaction` commits each journal
before the row is inserted, so a crash between them leaves the pair on the
books without its `fx_revaluations` row. The next run reuses both journals by
their deterministic keys, validates their date and total, and inserts the row;
until that run the pair is merely two AR/P&L entries with no cash leg, which
the cash-basis view classifies as documents (never as recognised income) and
which no 3b receipt can absorb (those are pinned). A re-run is the repair.

Route: `POST /api/v1/fx/revaluations` body
`{period_end: date, rates: {currency: decimal-string}, entity_id?: UUID}`
(`201`), and `GET /api/v1/fx/revaluations?period_end=&entity_id=` returning
the stored rows. Both sit behind the router's existing auth.

### A.4 Settlement interaction (3b)

`settle_invoice` refuses a settlement dated **on or before** an existing
revaluation's `period_end` (`fx_settlement_after_revaluation`, 409): the
revaluation pair assumes the period's postings are final, and a settlement
dated inside that period would double-count against the reversal. Settling on
`period_end + 1 day` or later is correct — the reversal has already restored
the original carrying amount, and the settlement realises against it.

### A.5 The cash-basis engine (F64-1)

A revaluation moves AR against a P&L account with **no cash**, and its
reversal does the same on day one. The cash-basis view ignores both entries
entirely (neither recognition nor unclassified): it is a timing view, and an
unrealised difference is not cash income. `LIMITS` says so. The test asserts
a revalued-but-unsettled invoice still contributes nothing, and a later
settlement recognises the document's revenue plus only the realised 3b
difference.

## B. Refusals (all 422 unless stated)

| Code | When |
|---|---|
| `fx_rate_invalid` | a closing rate is zero/negative/junk/>8dp |
| `fx_revaluation_account_missing` | `4910`/`5910` missing or of the wrong category/type |
| `invoice_journal_malformed` | the invoice journal has no AR leg |
| `fx_settlement_after_revaluation` | settlement dated on/before a revaluation's period end (409) |

## C. Tests

Baseline: api **2655 passed / 39 skipped**, chat-ui **153**.

1. `api/tests/integration/test_fx_revaluation.py` — the SQLite world:
   a EUR invoice at 0.85 (AR 102,000) revalued at 0.90 → DR AR 6,000 / CR
   4910 6,000 dated `period_end`, the swapped reversal dated the next day,
   the invoice totals untouched; the loss symmetry at 0.80; the pair nets to
   zero after the reversal; a zero-difference item posts nothing; a re-run
   creates nothing; settled/invalid/credited invoices are excluded.
2. `api/tests/integration/test_fx_revaluation_pg.py` — **real Postgres**
   (clone, 043 applied): the balance sheet as of `period_end` carries the
   revalued AR and the unrealised gain; as of the next day both are gone;
   the trial balance balances on both dates; the cash-basis view ignores
   both entries and stays complete; settlement on the reversal day works and
   settles against the original AR.
3. `api/tests/unit/test_fx_revaluation_rates.py` — rate parsing/refusals and
   the deterministic-key/per-invoice idempotency at the seam.
4. Template test extended: every chart carries 4900/5900 **and** 4910/5910
   with the right categories and no VAT; the count pins move by +2.

## D. Definition of done (loop discipline)

1. Contract committed first; one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 153.
3. **Independent verifier**, every finding fixed or answered.
4. **Real Postgres scratch database** (038 → 044), created and dropped,
   confirmed gone; 043 downgrade/upgrade exercised.
5. **The GBP book is unchanged**: accrual P&L, balance sheet and trial
   balance byte-identical to `HEAD` (no foreign invoices exist there; the
   new table stays empty).
6. Diff: `docs/loop/f64/CONTRACT-F64-3c.md`,
   `api/alembic/versions/044_fx_revaluations.py`,
   `api/src/models/fx_revaluation.py`, `api/src/services/fx_revaluation.py`,
   `api/src/services/{invoice_service,cash_basis}.py`,
   `api/src/routes/fx.py`, `api/src/index.py`,
   `api/src/coa_templates/*.json`, `api/tests/**`. **No deploy.**

## E. Out of scope

- **Supplier bills (AP) revaluation** — needs the bill document identity of
  3b-2.
- **Revaluation chains / re-revaluing an adjusted carrying amount**: every
  period end measures against the original invoice-date AR, because the
  previous period's pair has reversed. That is the standard treatment; a
  policy that carries the revalued amount forward is not built.
- **OCI presentation** (IAS 21's net-investment exception), rate feeds,
  zero-decimal currencies, tax-engine changes.
