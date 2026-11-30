# CONTRACT F64-3b — settlement differences (realised FX)

Source: `docs/loop/f64/PLAN.md` (F64-3) and `CONTRACT-F64-3.md` §E. F64-3a
made the ledger base: a foreign document keeps its own amounts and posts in
the entity's currency at the caller's transaction-date rate. This iteration
closes the second half of IAS 21: when the cash arrives at a **different**
rate, the difference between the base cash received and the base carrying
amount of the receivable is a **realised** exchange gain or loss, recognised
in the P&L on the settlement date.

It also builds the thing the F64-3 contract said this ledger lacked: an
explicit **payment → invoice allocation**. Without it the cash-basis view
matches receipts to documents by contact and amount, so a £1,050 receipt
settling a £1,020 receivable leaves £30 unapplied and the invoice outstanding
— the FX difference would silently break the settlement view.

| Iteration | Scope |
|---|---|
| **F64-3b (this contract)** | Full settlement of a **sales invoice** (AR) with an explicit allocation and the realised difference posted |
| F64-3b-2 (not built) | Supplier bills (AP) settlement differences — same mechanism, bills are transactions not invoices |
| F64-3c (not built) | Period-end revaluation of open foreign monetary items |

## The accounting model

- The invoice's journal carried **AR at the invoice-date rate**: `ar_base =
  translate(invoice gross, invoice.exchange_rate_e8)` (F64-3a).
- The bank credits **base** money: the caller supplies `amount_base`, the
  actual base amount the bank received/credited. That is a fact, exactly like
  the rate in 3a — never defaulted, never derived from a second rate.
- `fx_difference = amount_base − ar_base` (signed). Positive is a **gain**
  (cash worth more than the receivable carried); negative is a **loss**.
- The journal: **DR bank `amount_base`; CR AR `ar_base`; CR Exchange Gain
  `fx_difference`** — or, for a loss, **DR Exchange Loss `−fx_difference`**.
  It balances by construction: DR bank (+ DR loss) == CR AR (+ CR gain).
- The invoice becomes `paid` at `settled_on`. The invoice's own totals, PDF
  and e-invoice are untouched: settlement changes cash and AR, not the
  document.
- **Full settlement only.** One settlement per invoice; the whole AR balance
  clears. Partial allocations, multi-invoice receipts and deposits are out
  of scope (3b-2), and the table's `UNIQUE(invoice_id)` says so.

## A. What changes

### A.1 Chart of accounts — two new accounts

Every shipped template (`uk_limited_company_vat`, `uk_partnership_vat`,
`eu_generic_ifrs`, `us_llc_accrual`, `us_c_corp_accrual`) gains:

| Code | Name | Category | Type |
|---|---|---|---|
| `4900` | Exchange Gain (realised) | Revenue | Revenue |
| `5900` | Exchange Loss (realised) | Expense | Expense |

Existing entities do **not** get them silently (a data migration editing
someone's chart is not additive): the settlement service refuses by name
(`invoice_fx_account_missing`) until the code exists in the entity's COA.
The refusal names the code and says why.

### A.2 Schema (migration 043, `down_revision = "041"`)

`invoice_settlements` — the allocation:

| Column | Type | Meaning |
|---|---|---|
| `id` | UUID PK | |
| `invoice_id` | UUID FK `invoices(id)` ON DELETE CASCADE, **UNIQUE** | one full settlement per invoice |
| `transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT, **UNIQUE** | the receipt journal that moved the cash |
| `entity_id` | UUID FK `entities(id)` ON DELETE SET NULL | scope (the invoice's entity snapshot) |
| `amount_base` | INTEGER NOT NULL | base minor units actually received |
| `ar_base` | INTEGER NOT NULL | base AR the invoice journal carried |
| `fx_difference` | INTEGER NOT NULL | `amount_base − ar_base`; >0 gain, <0 loss |
| `settled_on` | DATE NOT NULL | the cash date |
| `created_at` | timestamptz NOT NULL DEFAULT now() | |

No existing row changes meaning; downgrade drops the table.

### A.3 The service — `InvoiceService.settle_invoice`

`settle_invoice(db, invoice_id, data: InvoiceSettle) -> InvoiceSettlementResponse`

1. Lock the invoice row (`FOR UPDATE`); 404 if absent.
2. Refuse `cancelled` (`invoice_cancelled`). The invoice must have a posted
   journal: no `transaction_id` → `invoice_not_approved`; journal not
   `posted` → `invoice_journal_not_posted`. Status must be one of
   `sent|viewed|overdue|paid` — cash cannot arrive before the invoice was
   issued, and re-settling a provisionally `paid` invoice is allowed.
3. Refuse a settlement that already exists → `invoice_already_settled` (409).
4. Refuse a same-currency invoice → `fx_settlement_requires_foreign` (422):
   it has no carrying difference, and ordinary receipts already cover it.
5. Resolve `bank_account_code` in the invoice entity's COA (Asset/Bank);
   missing → `invoice_bank_account_missing` naming the code.
6. `ar_base` is read from the invoice journal's AR posting (1100 debit minus
   credit) — the truth the builder posted, never a recomputation. Zero/absent
   → `invoice_journal_malformed`.
7. Resolve `4900`/`5900` only as needed by the sign of the difference; missing
   → `invoice_fx_account_missing` naming the code.
8. Create and post ONE base-currency cash transaction (deterministic
   idempotency key `uuid5("invoice-settlement:{invoice.id}")`), contact =
   invoice contact, effective date = `settled_on`, postings as the model
   above. `transactions.currency` = the journal's `base_currency` (or the
   entity's); no rate (it is base cash).
9. Insert the allocation, set the invoice `paid` / `paid_at`, one commit.
   A retry after a crashed attempt reuses the same receipt transaction (the
   deterministic key) and, if the allocation already exists, returns it.
10. Response: settlement id, invoice id, transaction id, `amount_base`,
    `ar_base`, `fx_difference`, `settled_on`.

Route: `POST /api/v1/invoices/{invoice_id}/settle`, `201`, body
`InvoiceSettle {settled_on: date, amount_base: int > 0, bank_account_code:
str}`; refusals map through the invoice route's existing error handler.
`GET /api/v1/invoices/{invoice_id}/settlement` returns the stored allocation
(404 when none).

### A.4 The cash-basis engine (F64-1)

The allocation is what makes the settlement view exact:

- `CashBasisService.recognise` loads the entity's `invoice_settlements` and
  passes `allocations: dict[transaction_id, invoice_id]` into `derive`.
- A transaction with an allocation is a **pinned settlement**: it applies to
  THAT invoice for the AR amount it moved (`−ar_net`), regardless of the
  usual contact/amount FIFO — so a £1,050 receipt clears a £1,020 invoice
  with no phantom £30 unapplied and no open balance.
- The receipt's own P&L legs (the Exchange Gain/Loss line) are recognised on
  the settlement date with `source="fx_realised"`: the gain is income when the
  cash moved, which is what a cash basis means.
- A foreign invoice settled this way is complete even though its receipt
  amount differs from its document amount; `LIMITS` gains the AP sentence.

### A.5 The direct route and the UI contract

- `invoice_settlements` is returned by the settle endpoint; the invoice
  response gains `settlement` (null when none) so a client can show the
  realised difference without a second call.
- `mark_as_paid` is unchanged. On a foreign invoice it remains the
  provisional declaration F64-1 already discloses; settling later is allowed
  and supersedes it for cash purposes.

## B. Refusals (all 422 unless stated)

| Code | When |
|---|---|
| `invoice_cancelled` | invoice cancelled / reversed |
| `invoice_not_approved` | no journal linked |
| `invoice_journal_not_posted` | journal still draft (approval pending) |
| `invoice_already_settled` | settlement row exists (409) |
| `fx_settlement_requires_foreign` | invoice is in the entity's currency |
| `invoice_bank_account_missing` | `bank_account_code` not in the entity COA |
| `invoice_fx_account_missing` | `4900`/`5900` missing from the entity COA, or present with the wrong category/type |
| `invoice_journal_malformed` | the journal has no AR leg to clear |
| `invoice_settlement_amount_invalid` | validator: `amount_base < 1` |

Implemented additions (found by the verifier, recorded here rather than
silently absorbed):

| Code | When |
|---|---|
| `invoice_not_issued` | the journal is posted but the status is not `sent/viewed/overdue/paid` — the journal checks run FIRST, so an approved-but-unsent invoice reports this, a draft with no journal reports `invoice_not_approved` |
| `invoice_credited` | a credit note already reversed the receivable (settling would clear the same AR twice) |
| `invoice_settlement_conflict` | a receipt with this invoice's deterministic key already exists for a DIFFERENT cash amount or date (409); the retry reuses a receipt only when it encodes the same settlement |
| `invoice_settlement_refused` | the transaction service refused the receipt (its own message is kept) |

## C. Tests

Baseline: api **2623 passed / 35 skipped**, chat-ui **153**.

1. `api/tests/unit/test_fx_settlement.py` — the posting arithmetic on a
   EUR invoice at 0.85 settled at 1,050 base: DR bank 1,050, CR AR 1,020,
   CR 4900 30; the loss symmetry at 990: DR bank 990, DR 5900 30, CR AR
   1,020; both balance; the allocation row carries the three amounts; the
   refusals (same currency, cancelled, no journal, already settled, missing
   bank/FX accounts).
2. `api/tests/integration/test_fx_settlement_pg.py` — **real Postgres**
   (schema clone, 042 applied): settle a foreign invoice for more and for
   less than AR; the trial balance balances; the invoice is `paid`; the
   settlement row matches the postings; re-settling is refused; the
   cash-basis view recognises the document's revenue **and** the gain with
   no unapplied remainder; the AP/AR FIFO is not disturbed for other
   contacts.
3. `api/tests/unit/test_cash_basis_allocation.py` — the pin: a receipt with
   an allocation clears its invoice even when the amounts differ, and an
   unallocated receipt keeps the FIFO behaviour byte-for-byte.
4. Templates: a unit test asserts every shipped COA template carries 4900
   and 5900 with the right categories.

## D. Definition of done (loop discipline)

1. Contract committed first; one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 153.
3. **Independent verifier**, every finding fixed or answered.
4. **Real Postgres scratch database** (038 → 039 → 040 → 041 → 042 → 043), created
   and dropped, confirmed gone; migration downgrade/upgrade exercised.
5. **The GBP book is unchanged**: accrual P&L, balance sheet and trial
   balance byte-identical to `HEAD` on the live book (the F64-1/3a proof,
   repeated; the new table is empty there).
6. Diff: `docs/loop/f64/CONTRACT-F64-3b.md`,
   `api/alembic/versions/043_invoice_settlements.py`,
   `api/src/models/invoice.py`, `api/src/services/{invoice_service,cash_basis}.py`,
   `api/src/validators/invoice.py`, `api/src/routes/invoices.py`,
   `api/src/coa_templates/*.json`, `api/tests/**`. **No deploy.**

## E. Out of scope

- **Supplier bills (AP)**: a bill is a transaction, not an invoice; the same
  allocation and realisation need their own document identity. 3b-2.
- **Partial settlement, multi-invoice receipts, on-account cash**: the table
  and the service are full-settlement only; the FIFO view still handles
  ordinary receipts.
- **Revaluation** of open foreign items (3c), **rate feeds** (hosted),
  zero-decimal currencies, and any tax-engine change.
- A settlement-rate table: the realised amount is the caller's bank fact,
  never a second rate applied to the document.
