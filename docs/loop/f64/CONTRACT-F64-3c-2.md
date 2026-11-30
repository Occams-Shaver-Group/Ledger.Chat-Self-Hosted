# CONTRACT F64-3c-2 — period-end revaluation of foreign payables (AP)

Source: `docs/loop/f64/PLAN.md` (F64-3), `CONTRACT-F64-3c.md` §E and
`CONTRACT-F64-3b-2.md`. F64-3c retranslated open foreign **receivables** at a
closing rate and reversed the pair on day one. This iteration is the same
treatment for open foreign **payables**, so a period-end balance sheet
carries both sides of the FX exposure and the mirror pair is reversed before
any later settlement realises.

The asymmetry the contract must respect, again: **a bill is a transaction**,
not a document. An invoice's openness is a status column; a bill's openness
is only knowable from the settlement view — which F64-3b-2 gave an explicit
allocation and F64-1 gave a FIFO. The revaluation therefore asks the
cash-basis engine which bills are still fully open at the reporting date; it
does not guess from a `paid` flag that does not exist.

| Iteration | Scope |
|---|---|
| **F64-3c-2 (this contract)** | Period-end revaluation of open foreign **supplier bills** (AP), with the paired reversal, and the cash-basis exclusion of both entries |
| Earlier | 3c: AR revaluation. 3b-2: AP settlement differences |

## The accounting model (IAS 21 §23, FRS 102 s.30, ASC 830)

- **Closing rate, supplied by the caller**, exactly as 3c: a decimal string
  per currency, parsed by `fx.parse_rate_e8`, never defaulted or fetched.
- **The item.** A bill's payable was posted at the bill-date rate:
  `carrying_base` = the journal's AP `2000` credit minus debit (read from the
  journal — never recomputed). The closing translation is
  `revalued_base = fx.translate(bill.total_amount, closing_rate_e8)` over the
  **document** gross. `difference = revalued_base − carrying_base`.
- **The sign is the mirror of 3c.** A payable rising in base is a **loss**:
  `difference > 0` → **DR 5910 Unrealised Exchange Loss / CR AP**;
  `difference < 0` → **DR AP / CR 4910 Unrealised Exchange Gain**. (For a
  receivable a rise was a gain; the cash will leave, not arrive.) The journal
  balances by construction. A zero difference posts nothing and records
  nothing.
- **The reversal.** A swapped journal dated `period_end + 1 day`, posted in
  the same run. The closing balance sheet shows the retranslated AP; the next
  period starts from the original carrying amount, so a later 3b-2
  settlement still realises against the bill-date rate.
- **Separate accounts.** 4910/5910 stay the unrealised pair (3c); 4900/5900
  stay realised (3b/3b-2). No new accounts, no template change.
- **The bill is untouched.** `transactions.total_amount`, its currency, its
  source document and its e-invoice import keep the document amounts.

## A. What changes

### A.1 Openness — the one new rule

A bill is **open** at `period_end` when the cash-basis settlement view, run
as of that date, shows it as an AP `bill` document whose
`outstanding == gross`:

- no payment has been applied to it — neither an explicit `bill_settlements`
  payment nor an unallocated FIFO payment;
- a bill settled **after** `period_end` is still open at `period_end` and is
  revalued; the settlement guard (A.4) allows that later date;
- a partially paid bill is **excluded** (partial AP settlement is out of
  scope, so its document-currency open balance cannot be measured without
  inventing one);
- draft and reversed transactions never enter the view.

Selection reuses `CashBasisService.recognise(db, entity, period_end)`
(already the engine that ignores prior revaluation pairs) and intersects its
AP `bill` documents with the scope's foreign transactions in the requested
currencies, `effective_date <= period_end`, `exchange_rate_e8 IS NOT NULL`.

### A.2 Schema (migration 046, `down_revision = "045"`)

`bill_fx_revaluations` — one row per bill per period end:

| Column | Type | Meaning |
|---|---|---|
| `id` | UUID PK | |
| `bill_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT | the bill journal |
| `entity_id` | UUID FK `entities(id)` ON DELETE SET NULL | scope snapshot |
| `period_end` | DATE NOT NULL | the reporting date |
| `currency` | VARCHAR(3) NOT NULL | the bill's currency |
| `closing_rate_e8` | BIGINT NOT NULL | base minor per document minor × 1e8 |
| `carrying_base` | INTEGER NOT NULL | the journal's AP base at the bill rate |
| `revalued_base` | INTEGER NOT NULL | the document gross at the closing rate |
| `fx_difference` | INTEGER NOT NULL | `revalued_base − carrying_base` |
| `revaluation_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT | the period-end journal |
| `reversal_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT | the day-one reversal |
| `created_at` | timestamptz NOT NULL DEFAULT now() | |

`UNIQUE(bill_transaction_id, period_end)` (a re-run is idempotent), UNIQUE on
each journal, index `(entity_id, period_end)`. Additive; downgrade drops it.

### A.3 The service — `BillFxRevaluationService.run`

New module `src/services/bill_fx_revaluation.py`.

`run(db, *, period_end, rates: dict[str, str], entity_id=None) -> BillRevaluationResult`

1. Parse the rates exactly as 3c (`fx_rate_invalid`, `fx_rate_required`).
2. Resolve the scope with `InvoiceService._entity_scope_for` — explicit id
   (404 if unknown), otherwise the single active entity (409 when ambiguous).
   This is the same resolution the invoice run uses; the route reports it
   identically.
3. Resolve the AP control account `2000` (Liability/CurrentLiability). Missing
   **while the scope has posted foreign transactions in the requested
   currencies** → `fx_revaluation_account_missing` naming `2000`; otherwise
   the run simply has no candidates.
4. Run the settlement view as of `period_end`; keep AP `bill` documents with
   `outstanding == gross` whose transaction is in scope, foreign, rated,
   posted and dated on/before `period_end`.
5. Per bill, one transaction:
   - Skip when a `bill_fx_revaluations` row exists for `(bill, period_end)`.
   - `carrying_base` = the journal's `2000` credit minus debit; `<= 0` →
     `bill_journal_malformed`.
   - `revalued_base = fx.translate(bill.total_amount, closing_rate_e8)`;
     `difference` as above. Zero → skip (no journal, no row).
   - Resolve `4910` (gain) or `5910` (loss) with category/type validation —
     missing or wrong → `fx_revaluation_account_missing`.
   - Post the period-end journal and its swapped reversal, base-currency and
     rate-less, keys
     `uuid5("fx-bill-revaluation:{bill}:{period_end}:{revaluation|reversal}")`.
     A reused key is validated against date, total and legs; a mismatch is
     `fx_bill_revaluation_conflict` (409), never a relabel.
   - Insert the row; one commit per bill (a crash leaves at most a pair whose
     next run reuses and stores it — the 3c crash window, repeated).
6. Response: created rows, skipped bill ids, per-currency difference totals.

Routes, beside the invoice pair: `POST /api/v1/fx/bill-revaluations` body
`{period_end, rates, entity_id?}` (`201`) and
`GET /api/v1/fx/bill-revaluations?period_end=&entity_id=` returning stored
rows. Same `_error` mapping and auth as the existing FX routes.

### A.4 Settlement interaction (3b-2)

`BillSettlementService.settle_bill` refuses a settlement dated **on or before**
an existing bill revaluation's `period_end` →
`fx_settlement_after_revaluation` (409), naming the period end and the first
allowed date — the exact mirror of 3b's guard. Settling on `period_end + 1`
is correct: the reversal restored the original carrying amount.

### A.5 The cash-basis engine

`CashBasisService._load_revaluation_transaction_ids` already drops the 3c
pair from the timing view; it now loads `bill_fx_revaluations` too and drops
both of its journals. This is mandatory, not cosmetic: an AP revaluation loss
journal (DR 5910 / CR AP) would otherwise classify as a **bill document** and
its reversal as a **payment**, inventing a phantom payable and a phantom
settlement. `LIMITS` extends "receivables and payables" to the unrealised
sentence.

## B. Refusals (all 422 unless stated)

| Code | When |
|---|---|
| `fx_rate_invalid` | a closing rate is zero/negative/junk/>8dp |
| `fx_rate_required` | no rates supplied |
| `fx_revaluation_account_missing` | `2000` (when foreign bills exist), `4910` or `5910` missing or of the wrong category/type |
| `fx_revaluation_no_entity` | no active entity exists; a bill belongs to one |
| `bill_journal_malformed` | the bill journal has no AP leg, or the bill has no document total to retranslate |
| `fx_bill_revaluation_conflict` | a deterministic journal exists with a different date/total/legs (409) |
| `fx_bill_revaluation_refused` | the transaction service refused a revaluation journal (its own message is kept) |
| `fx_settlement_after_revaluation` | settlement dated on/before a bill revaluation's period end (409) |

## C. Tests

Baseline: api **2711 passed / 46 skipped**, chat-ui **156**.

1. `api/tests/integration/test_bill_fx_revaluation.py` — the SQLite world:
   a EUR bill at 0.85 (AP 85,000) revalued at 0.90 → **DR 5910 5,000 /
   CR AP 5,000** dated `period_end`, the swapped reversal dated the next day,
   the bill's totals untouched; the gain symmetry at 0.80 (DR AP 5,000 / CR
   4910 5,000); the pair nets to zero after the reversal on the AP account; a
   zero-difference item posts nothing; a re-run creates nothing; a bill paid
   on/before the period end is excluded; a partially paid bill is excluded; a
   draft, reversed or same-currency bill is excluded; missing `4910`/`5910`
   refuses by name; the cash-basis view ignores both entries and stays
   complete; settlement on the period end refuses (409) and settles on the
   reversal day.
2. `api/tests/integration/test_bill_fx_revaluation_pg.py` — **real Postgres**
   (schema clone, 046 applied): the balance sheet as of `period_end` carries
   the revalued AP and the unrealised loss; as of the next day both are gone;
   the trial balance balances on both dates; the cash-basis view ignores both
   entries; a settlement on the reversal day works.
3. `api/tests/unit/test_bill_revaluation_routes.py` — the POST/GET bodies,
   status codes and the named refusals.
4. Existing 3c/3b-2/cash-basis suites stay green (no behaviour change when
   the new table is empty).

## D. Definition of done (loop discipline)

1. Contract committed first; one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 156.
3. **Independent verifier**, every finding fixed or answered.
4. **Real Postgres scratch database** (038 → 046), created and dropped,
   confirmed gone; 046 downgrade/upgrade exercised.
5. **The GBP book is unchanged**: accrual P&L, balance sheet and trial
   balance byte-identical to `HEAD` (no foreign bills there; the new table
   stays empty).
6. Diff: `docs/loop/f64/CONTRACT-F64-3c-2.md`,
   `api/alembic/versions/046_bill_fx_revaluations.py`,
   `api/src/models/bill_fx_revaluation.py`,
   `api/src/services/bill_fx_revaluation.py`,
   `api/src/services/{bill_settlement,cash_basis}.py`,
   `api/src/routes/fx.py`, `api/src/index.py`,
   `api/src/validators/fx_revaluation.py`, `api/tests/**`. **No deploy.**

## E. Out of scope

- **Partial AP settlement** and therefore revaluation of a partially paid
  bill: the open balance cannot be measured in the document currency without
  an allocation model that does not exist.
- **Supplier credit notes** netted against a bill: they are separate AP
  documents and are not linked to the bill by any key.
- **Revaluation chains / carrying the revalued amount forward**: each period
  measures against the original bill-date AP, because the prior pair has
  reversed. OCI presentation, rate feeds, zero-decimal currencies.
- Any change to bill creation, import, VAT, or the AR revaluation path.
