# CONTRACT F64-3b-2 — supplier-bill settlement differences (realised FX on AP)

Source: `docs/loop/f64/PLAN.md` (F64-3) and `CONTRACT-F64-3b.md` §E. F64-3b
gave a **sales invoice** an explicit payment allocation and posted the
realised exchange difference on settlement. A supplier bill is the same
economic event on the other side of the ledger — a foreign payable cleared
with base cash at a different rate — and this iteration gives it the same
treatment. The mechanism is mirrored deliberately: same accounts, same sign
convention, same idempotent retry, same cash-basis pin.

The asymmetry the contract must respect: **a bill is not an invoice**. There
is no bill table. A supplier bill is a `transactions` row — posted, crediting
AP (`2000`) with expense/direct-cost legs — optionally carrying a source
document through `documents.transaction_id`. So the allocation table has to
name a transaction on both sides, and the service has to be able to say, by
rule, "this transaction is a bill" without guessing.

| Iteration | Scope |
|---|---|
| **F64-3b-2 (this contract)** | Full settlement of a **supplier bill** (AP) with an explicit allocation and the realised difference posted |
| F64-3c-2 (not built) | Period-end revaluation of open foreign payables — the AP mirror of 3c |

## The accounting model

- The bill's journal carried **AP at the bill-date rate**:
  `ap_base = sum(base credit − base debit on the AP control account 2000)`,
  read from the postings the bill journal actually made — the truth F64-3a
  wrote, never a recomputation from `total_amount × rate`.
- The bank pays **base** money: the caller supplies `amount_base`, the actual
  base amount the bank debited. A fact, exactly like the rate in 3a and the
  receipt in 3b.
- `fx_difference = ap_base − amount_base` (signed). Positive is a **gain**
  (base cash paid was less than the payable carried); negative is a **loss**.
  Note the sign is reversed from 3b's AR form because the cash moves the
  other way: there `amount_base − ar_base`, here `ap_base − amount_base`.
- The journal: **DR AP `ap_base`; CR bank `amount_base`; CR Exchange Gain
  `4900` `fx_difference`** — or, for a loss, **DR Exchange Loss `5900`
  `−fx_difference`**. It balances by construction: DR AP (+ DR loss) ==
  CR bank (+ CR gain).
- The bill transaction is **not modified**: bills have no `paid` flag, and
  inventing one on `transactions` would change the meaning of an existing
  row. The settlement row is the record that the payable was cleared. The
  bill's own amounts, source document and e-invoice import remain untouched.
- **Full settlement only.** One settlement per bill; the whole AP balance
  clears. Partial allocations, multi-bill payments and on-account payments
  stay out of scope — the table's `UNIQUE` constraints say so.

## A. What changes

### A.1 Chart of accounts — no new accounts

`4900` Exchange Gain (realised) and `5900` Exchange Loss (realised) already
exist in every shipped template (F64-3b). The same refusal applies when an
entity's COA lacks them: `bill_fx_account_missing` naming the code, never a
silent creation.

### A.2 Schema (migration 045, `down_revision = "044"`)

`bill_settlements` — the allocation:

| Column | Type | Meaning |
|---|---|---|
| `id` | UUID PK | |
| `bill_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT, **UNIQUE** | the bill journal being cleared |
| `payment_transaction_id` | UUID FK `transactions(id)` ON DELETE RESTRICT, **UNIQUE** | the payment journal that moved the cash |
| `entity_id` | UUID FK `entities(id)` ON DELETE SET NULL | scope (the bill's entity) |
| `amount_base` | INTEGER NOT NULL | base minor units actually paid |
| `ap_base` | INTEGER NOT NULL | base AP the bill journal carried |
| `fx_difference` | INTEGER NOT NULL | `ap_base − amount_base`; >0 gain, <0 loss |
| `settled_on` | DATE NOT NULL | the payment date |
| `created_at` | timestamptz NOT NULL DEFAULT now() | |

`RESTRICT` rather than the invoice table's `CASCADE`: a bill is a journal,
not a document, and deleting a settled journal silently should fail loudly.
No existing row changes meaning; downgrade drops the table.

**Numbering trap, re-learned in 3b:** fetch the upstream remote and re-run
`alembic heads` immediately before creating the migration file. 044 is
`fx_revaluations`; 045 is free on `main` at `3d49ddc`.

### A.3 What counts as a bill (the identity rule)

A transaction is a **bill** when all of these hold, checked from its own row
and postings:

1. it exists and `status == "posted"` (`draft`/`reversed` refuse);
2. it has postings to the entity's AP control account — code `2000`, category
   `Liability`, type `CurrentLiability` (the cash-basis resolver's rule);
3. its AP leg is a **credit**: `credit − debit > 0` on that account;
4. it carries at least one P&L leg (an account whose category is `Expense` or
   `DirectCost`) — a bare AP journal (an opening balance, a reclassification)
   is not a bill;
5. it is **foreign**: `exchange_rate_e8` is not null and `currency` differs
   from the journal's base currency (`base_currency` or the entity's).

Condition 3 is what separates a bill from its own payment: the payment
debits AP. Condition 4 is what separates it from an AP-only adjustment. A
transaction failing any condition refuses with `bill_not_a_bill` (or the more
specific `bill_not_posted` / `fx_settlement_requires_foreign`), never a
guess — the same posture as `counterparty_required`.

A bill already carrying a settlement as its payment (`payment_transaction_id`)
refuses `bill_is_settlement`: it is cash, not a document.

### A.4 The service — `BillSettlementService.settle_bill`

New module `src/services/bill_settlement.py` (the invoice service is 2,300
lines; this is a separate concept and gets its own file).

`settle_bill(db, bill_id, data: BillSettle) -> BillSettlementResponse`

1. Lock the bill row (`FOR UPDATE`); 404 `bill_not_found` if absent.
2. Apply the identity rule (A.3); `draft` → `bill_not_posted`; `reversed` →
   `bill_reversed`; conditions 2/4 → `bill_not_a_bill`; condition 5 →
   `fx_settlement_requires_foreign`.
3. Refuse an existing settlement for this bill → `bill_already_settled`
   (409), naming the payment transaction and date.
4. Resolve `bank_account_code` in the bill entity's COA (Asset/Bank);
   missing → `bill_bank_account_missing` naming the code.
5. Read `ap_base` from the bill journal's AP postings (`credit − debit`,
   sum of base amounts). Zero or negative → `bill_payable_malformed`.
6. Resolve `4900`/`5900` only as needed by the sign of the difference;
   missing or wrong category/type → `bill_fx_account_missing` naming the code.
7. Create and post ONE base-currency payment transaction (deterministic
   idempotency key `uuid5("bill-settlement:{bill.id}")`), contact = the
   bill's contact, effective date = `settled_on`, postings as the model
   above. `transactions.currency` = the journal's `base_currency` (or the
   entity's); no rate (it is base cash). `counterparty_required` is copied
   from the bill: if the bill named a counterparty, the payment names the
   same one.
8. Insert the allocation, one commit. A retry after a crashed attempt reuses
   the same payment transaction (the deterministic key); if the allocation
   already exists, return it. A key collision with a **different** amount or
   date → `bill_settlement_conflict` (409), exactly as 3b does for a receipt.
9. Response: settlement id, bill transaction id, payment transaction id,
   `amount_base`, `ap_base`, `fx_difference`, `settled_on`.

Route: `POST /api/v1/bills/{bill_id}/settle`, `201`, body
`BillSettle {settled_on: date, amount_base: int > 0, bank_account_code: str}`
— new router `src/routes/bills.py`, included with the same `_AUTH` dependency
as the invoice router. `GET /api/v1/bills/{bill_id}/settlement` returns the
stored allocation (404 when none). Refusals use the invoice route's error
shape: `{type, code, message}`.

### A.5 The cash-basis engine (F64-1)

The AP mirror of 3b's pin:

- `CashBasisService.recognise` loads `bill_settlements` and passes
  `bill_allocations: dict[payment_transaction_id, bill_transaction_id]`
  into `derive`.
- A transaction with a bill allocation is a **pinned AP settlement**: its AP
  leg clears THAT bill for `−ap_net`, regardless of the usual
  contact/amount FIFO — so a payment whose base amount differs from the
  bill's carried amount leaves no phantom unapplied remainder and no open
  payable.
- The payment's own P&L leg (the Exchange Gain/Loss line) is recognised on
  the payment date with `source="fx_realised"` — the loss is an expense when
  the cash moved, which is what a cash basis means.
- `LIMITS` keeps the existing 3b sentence about unallocated foreign AP; its
  wording already says "settled at a later rate are not allocated yet
  (F64-3b-2)" and becomes "unless explicitly settled (F64-3b-2)".

### A.6 The direct route and the UI contract

- `bill_settlements` is returned by the settle endpoint; bills have no
  response model to extend, so a client reads the settlement from
  `GET /api/v1/bills/{bill_id}/settlement`.
- Ordinary bill payments remain unchanged: `cash_basis` FIFO still matches
  them, and a bill settled by the new endpoint is complete even though its
  payment amount differs from its document amount.

## B. Refusals (all 422 unless stated)

| Code | When |
|---|---|
| `bill_not_found` | no transaction with that id (404) |
| `bill_not_posted` | the transaction is still `draft` |
| `bill_reversed` | the transaction was reversed |
| `bill_not_a_bill` | no AP credit, or no P&L leg — not a supplier bill |
| `bill_is_settlement` | the transaction is itself a recorded payment |
| `bill_already_settled` | a settlement row exists for this bill (409) |
| `fx_settlement_requires_foreign` | the bill is in the entity's own currency (no carrying difference) |
| `bill_bank_account_missing` | `bank_account_code` not in the entity COA |
| `bill_fx_account_missing` | `4900`/`5900` missing from the entity COA, or present with the wrong category/type |
| `bill_payable_malformed` | the AP leg is zero/negative after the identity check |
| `bill_settlement_conflict` | a payment with this bill's deterministic key exists for a different cash amount or date (409) |
| `bill_settlement_refused` | the transaction service refused the payment (its own message is kept) |
| `bill_settlement_amount_invalid` | validator: `amount_base < 1` |

## C. Tests

Baseline: api **2692 passed / 42 skipped**, chat-ui **156**.

1. `api/tests/unit/test_fx_bill_settlement.py` — the posting arithmetic on a
   EUR bill at 0.85 (AP carried 1,020) paid 990 base: DR AP 1,020, CR bank
   990, CR 4900 30 (gain); paid 1,050: DR AP 1,020, DR 5900 30, CR bank
   1,050 (loss); both balance; the allocation row carries the three amounts;
   the identity rule (an AP-only journal is not a bill; a draft refuses); the
   refusals (same currency, already settled, missing bank/FX accounts,
   reversed, payment-as-bill).
2. `api/tests/integration/test_fx_bill_settlement_pg.py` — **real Postgres**
   (schema clone, 045 applied): settle a foreign bill for more and for less
   than AP; the trial balance balances; the AP control account nets to zero
   for that contact; the settlement row matches the postings; re-settling is
   refused; the cash-basis view recognises the bill's expense **and** the
   realised difference with no unapplied remainder; another contact's AP FIFO
   is undisturbed.
3. `api/tests/unit/test_cash_basis_allocation.py` — the AP pin: a payment
   with a bill allocation clears its bill even when the amounts differ, and
   an unallocated payment keeps the FIFO behaviour byte-for-byte.
4. Templates: no change (4900/5900 already asserted by the 3b test).

## D. Definition of done (loop discipline)

1. Contract committed first; one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 156.
3. **Independent verifier**, every finding fixed or answered.
4. **Real Postgres scratch database** (038 → … → 044 → 045), created and
   dropped, confirmed gone; migration downgrade/upgrade exercised.
5. **The GBP book is unchanged**: accrual P&L, balance sheet and trial
   balance byte-identical to `HEAD` on the live book (the F64-1/3a/3b/3c
   proof, repeated; the new table is empty there).
6. Diff: `docs/loop/f64/CONTRACT-F64-3b-2.md`,
   `api/alembic/versions/045_bill_settlements.py`,
   `api/src/models/bill_settlement.py`, `api/src/services/bill_settlement.py`,
   `api/src/services/cash_basis.py`, `api/src/validators/transaction.py`,
   `api/src/routes/bills.py`, `api/src/index.py`,
   `api/tests/**`. **No deploy.**

## E. Out of scope

- **Partial AP settlement, multi-bill payments, on-account prepayments**:
  full settlement only, one allocation per bill.
- **Supplier credit notes** netted against a bill: a credit note is its own
  AP-decreasing document; the identity rule refuses it as a bill
  (`bill_not_a_bill`), and netting is a later iteration.
- **Revaluation of open payables** (3c-2) — the AP mirror of the 3c pair.
- Any change to bills' creation, approval, import, VAT or source documents;
  any change to the invoice (AR) settlement path.
- A settlement-rate table: the realised amount is the caller's bank fact.
