# Investigation — Formance transaction coverage, before the eCommerce MCP wrapper

**Question asked:** does the API suite drive *every* Formance transaction shape we
could need, including ones this iteration does not use, so that an MCP wrapper for
eCommerce platforms can be built on the confident assumption that the correctors
cover all our needs?

**Verdict:** the pipeline is sound and the 11 existing correctors are well tested,
but it **cannot currently express half of what an eCommerce integration needs**.
Three of the gaps are structural — they need a change to the posting builder, not
a new constructor. Building the MCP wrapper first would mean discovering them one
platform at a time.

Read this before writing any wrapper code.

---

## 1. What the pipeline actually is

Four stages, and it is worth being precise because the gaps live in different ones:

```
business event
  → corrector (src/constructors)      11 catalogue skills → balanced journal legs
  → journal (TransactionService)      one write path; balanced Dr/Cr, one currency
  → postings (build_formance_postings) greedy Dr↔Cr pairing → Formance postings
  → mirror (inline, then outbox)      3 retries, then a durable retry queue
```

**Crucially, there are two ways in and they do not share a choke point:**

1. the **catalogued correctors** — `skills/catalog/transactions/<id>/SKILL.md`,
   exactly 11, asserted equal to `CONSTRUCTORS` by
   `tests/unit/test_constructors.py:1253`;
2. **any balanced journal** — `TransactionService.create_transaction` accepts
   whatever `PostingCreate` legs a route or service builds.

So the real invariant is: *anything expressible as a balanced, single-currency,
two-decimal journal will mirror correctly and be idempotent.* Everything else
mirrors as something less than what was meant.

## 2. The 11 correctors, and what each posts

| Skill | Legs | Notes |
|---|---|---|
| `sales-invoice` | Dr AR (1100) gross · Cr revenue per account · Cr VAT per rate | **No COGS, no stock relief** |
| `supplier-invoice` | Dr expense/direct cost · Cr AP · Dr input VAT | |
| `supplier-payment` | Dr AP · Cr bank | |
| `customer-receipt` | Dr bank · Cr AR | |
| `bank-transfer` | Dr destination · Cr source | |
| `card-purchase` | Dr expense + input VAT · Cr bank/card | VAT-inclusive split |
| `payroll` | wages, employer NI, pension, PAYE/NIC liabilities, net payable | |
| `depreciation` | Dr depreciation expense · Cr accumulated depreciation (role-resolved) | |
| `journal-accrual` | Dr · Cr at caller's accounts | the generic escape hatch |
| `prepayment` | Dr prepayment · Cr bank, then monthly release | |
| `opening-balances` | multi-line opening equity | |

Account classes are resolved from the book's own COA by canonical class. **All 11
COA templates expose the same 9 classes** (Asset Bank/CurrentAsset/FixedAsset,
Liability Current/LongTerm, Equity, Revenue, Expense, DirectCost), so a constructor
that resolves can never fail for missing class — a genuinely good foundation.

## 3. Formance's surface vs what we use

| Formance capability | Used? | Evidence |
|---|---|---|
| Multi-posting transactions | ✅ | one `send` per posting, `formance_client.py:81` |
| Transaction `reference` | ✅ | `JE-YYYY-NNNN`, `formance_client.py:150` |
| Transaction `metadata` | ✅ | `transaction_id` + description |
| Transaction `timestamp` | ✅ | client accepts it |
| **Multi-asset postings in one transaction** | ❌ | builder stamps one `{currency}/2` on every posting — `transaction_service.py:216`. **The ledger accepts it (verified live, §7); our builder cannot emit it.** |
| **Posting-level metadata** | ❌ | nothing sets it |
| **`revert` endpoint** | ❌ | reversals are new journals (see §4.8) |
| **Batch/bulk create** | ❌ | no endpoint at the expected path (405); one transaction per call |
| **Dry run** | ❌ | — |
| **Balance enforcement** | ❌ | every source is `allowing unbounded overdraft` — `formance_client.py:88` |
| Account metadata, volumes, exporters | partial | F9 report engine reads balances |

Two of these are not really gaps: relying on reversals-as-new-journals is *better*
for audit than `revert`, and disabling the overdraft check is necessary because
revenue, liability and equity accounts must be able to go negative. The multi-asset
one is a real gap.

## 4. Findings, ordered by what they cost the eCommerce build

### F1 — The ledger cannot hold two currencies at once (structural)

`build_formance_postings` takes **one** `currency` and stamps `f"{currency}/2"` on
every posting (`transaction_service.py:216`). `_pence_to_major` hardcodes scale −2
(`:166`). The `Transaction` model confirms the design: `exchange_rate_e8` is
"metadata only … postings are base either way" (`models/transaction.py:105-117`).

So a foreign-currency sale is posted in base currency at the spot rate and later
revalued (`fx_revaluation.py` writes a base-currency journal). Consequences:

- Formance never sees a currency position. There is no USD balance anywhere; there
  is a GBP balance that was *derived* from one.
- A marketplace that settles in EUR into a GBP bank account cannot be represented
  as one transaction — which is exactly what Formance's multi-asset postings are
  for. This is a **functionality Formance has and we cannot reach**, and the live
  probe (§7) confirms it is reachable: two assets in one transaction return 200.
- If a rate is later corrected, the historical postings are not re-derivable from
  the ledger; they are what they were.

**Needed:** a posting builder that carries an `asset` per leg, and a journal model
that permits two assets in one entry (with an explicit conversion leg). This is the
single largest change and it touches `Transaction`/`Posting`, the mirror, and parity.

### F2 — Amounts are pence; non-2-decimal assets are inexpressible

`_pence_to_major` is `Decimal(pence).scaleb(-2)` (`:166`); the builder appends
`/2`. The *client* is precision-aware (`_asset_precision`, `_major_to_minor` refuses
a non-representable major amount, `formance_client.py:47-72`) — so the wire layer is
ready and the layer above it is not.

Blocks: JPY (0 dp), crypto/points/tokens (8+ dp), unit-based inventory quantities,
and any marketplace that pays in a non-2dp currency.

### F3 — Greedy pairing destroys the posting-level story (reconciliation risk)

`build_formance_postings` pairs debit legs to credit legs **greedily in posting
order** (`:205-223`). Every leg is fully consumed, so **per-account balances are
always correct** — but *which credit funded which debit* is arbitrary whenever a
transaction has more than one of each.

For a ledger used for balances that is fine. For a marketplace payout it is not.
A payout is one bank credit against N sale legs, fees, and refunds; the mirrored
transaction will show N fund flows that do not correspond to the payout breakdown.
Querying Formance for "what was in this payout" gives an answer that is arithmetically
right and narratively wrong.

`verify_parity` compares **balances**, not postings (`ledger_parity.py:318`), so
parity passing does not detect this.

**Needed:** either pair deterministically (one posting per journal leg, using
placeholder accounts for split legs), or accept that Postgres is the only
posting-level source of truth and say so in the API the wrapper calls.

**Fixed (F3, migration 064):** `build_formance_postings` takes an optional
`hub_code` — the account the money actually moved through. An entry that
declares one is mirrored as ONE posting per non-hub leg against it (a debit leg
is `hub -> account`, a credit leg `account -> hub`) in the leg's own asset and
precision; the hub leg itself emits nothing and the flows into it less the flows
out of it are its own posted `debit - credit`. An entry with no hub keeps the
greedy output byte-identical, including posting order. The declaration lives on
the row (`transactions.mirror_hub_account_code`), `payout` sets it to its
settlement account, and the posting path and `verify_parity` read it. Before and
after postings are in §4b.

### F4 — A sale does not relieve stock or post COGS

`sales_invoice` builds AR, revenue and VAT legs only (`entry_constructors.py:848`).
Nothing debits Cost of Sales or credits Stock. For a business selling physical
goods — which is what an eCommerce wrapper connects to — every sale leaves the
inventory accounts untouched.

`Stock`, `Cost of Sales` and `Freight & Delivery` accounts exist in the templates,
so the accounts are there; the corrector is not.

### F5 — No partial settlement

`InvoiceSettlement`'s own docstring says it: **"One full settlement per invoice
(partial allocations are a later iteration)"** (`models/invoice.py:443-445`), and
`invoice_service.py:2225` refuses a second settlement.

eCommerce reality is partial payments (deposits, part-payments) and **partial
payouts** (a marketplace paying 92% of the invoice after fees). Neither can be
recorded as a settlement.

### F6 — No partial credit note / refund

`create_credit_note` sets "the credit note total [to] the negative of the original
invoice total" (`invoice_service.py:2747`) and marks the invoice cancelled. A
partial refund — the common case — cannot be expressed; the only available
operations are "refund everything" or "write a manual journal-accrual".

### F7 — No clearing, fee, commission or refund accounts in any template

The COA is a classical SMB chart. Across all 11 templates there is **no**
marketplace fee, commission, clearing, suspense, refunds/contra-revenue, gift-card
or customer-deposit account. `Freight & Delivery` exists (an expense), `Rounding
Adjustment` exists, exchange gain/loss exists.

Accounts can be created, and `journal-accrual` can post to anything — but "the
correctors cover it" would be false for fees and payouts until an account
convention exists (a `clearing` account is the standard answer: payout lands in
clearing, fees come out, the net transfers to bank).

### F8 — No payout / batch concept

There is no transaction type representing "one payout covering many sales". It can
be composed as a single journal with many legs — which then runs into F3. This is
the shape every marketplace integration needs.

### F9 — Formance enforces no balances, so nothing here is validated by the ledger

Every source is `allowing unbounded overdraft` (`formance_client.py:88`). That is
correct for revenue/liability/equity accounts, but it also means the ledger will
accept a posting that drives a bank account negative without complaint. Any
funds-availability rule must live in the application; it cannot be delegated.

### F10 — None of this has been run against a live ledger on this machine

`VERIFICATION-BACKLOG.md` V4 and V10 apply: no Postgres, no Docker, no CI. The
parity verifier, the outbox replay and the whole mirror path are tested against
fakes. The 27 standing failures include the orchestrator tests that would exercise
the sale path end to end.

## 4b. Progress since the investigation (2026-12-02)

| Point | State |
|---|---|
| 1. Mirror proven end to end | **Done.** `api/scripts/verify_live_mirror.py` drives the real builder + real client against v2.3.21 and compares postings and balances. It immediately found a fourth defect: `create_ledger` posted to `{base}/v2/{ledger}` while every other method used `{base}/{ledger}`, so one of the two was always wrong; the base URL is now normalised once. |
| 2. Payout as a first-class journal | **Done.** `payout` corrector + `PayoutFacts` + catalogue skill; 17 tests. A marketplace settlement now posts as one balanced entry: Dr settlement + Dr fees + Dr contra-revenue refunds = Cr revenue + Cr VAT, with `net = gross - fees - refunds` **derived**, never supplied. |
| 4. Clearing-account convention | **Done, as the existing design's own mechanism**: payout takes `bank_account_code`, so naming a clearing account (e.g. `1210`) models settlement lag without a flag. No template change was needed — every constructor already resolves codes from the caller's COA. Suggesting `1210 Undeposited Funds` in the shipped templates is still worth doing. |
| 3. Partial settlement + partial credit | **Not started.** Needs schema + service work (`InvoiceSettlement` is one-per-invoice; credit notes are full-invoice). |
| 5. Multi-asset postings | **Partially done — the ledger can express and compare per-asset money; the journal feature is not started.** Per-leg `asset` exists on `Posting` (`posting_asset`, default `<currency>/2`), `build_formance_postings` pairs and balances WITHIN each asset at that asset's own precision, and `verify_parity` compares balances per `(account, asset)`: an account reused across entries in `GBP/2` and `USD/2` is checked asset-by-asset, and making one asset wrong yields exactly one mismatch naming that asset (locked by tests; the old "parity sums assets" limitation is stale). The report engine reads balances per `(code, asset)`: each statement is produced for ONE asset (P12, below), and `fold_single_asset` refuses (`ReportEngineError`, naming the code and every asset) when a caller needs one figure from a code holding two rather than netting pence against cents; `_post_cutoff_flows` adjusts the per-asset balance the posting actually moved, and `foreign_addresses` carry an `assets` map (with `value` only for a single-asset address). P12 (2026-12-03) makes every statement per asset (below). What is still missing: the conversion (FX) leg, multi-asset journals beyond the one-asset-per-account validation, and a per-asset view in the Postgres cross-check and the ageing reports (named there). |
| 6. COGS on sale | **Done for invoice sales.** Migration 060 adds `inventory_items` and `stock_movements`; a draft stores each stocked line's weighted-average cost, approval issues the units in the same transaction as the journal, and the ONE posting builder now adds Dr Cost of Sales / Cr Stock from the stored cost. **Point 7 (migration 061):** a credit note can name the invoice lines and quantities it returns (`credit_note_lines`); the credited revenue/VAT is exactly those lines, the reversed cost is exactly those units' stored cost, and the quantity goes back on the shelf — "what may still come back" is `issued (sale) − returned (sale_return)` per line, not a note marker, so a second partial credit restores the second batch. **Named limitation:** a partial credit WITHOUT line detail does not return quantity (value-only pro-rata); name the invoice line and quantity to return it. **Point 8 (migration 062):** a receipt IS the purchase document for stock — `POST /inventory/items/{id}/receive` moves the units AND posts Dr Inventory (net) + Dr input tax (when a VAT rate is given) / Cr Accounts Payable (a supplier-named credit purchase, contact set) or Cr Bank (a cash purchase), posting the journal in the same transaction as the movement (`stock_movements.transaction_id`, UNIQUE). The first sale of received stock therefore no longer relieves an Inventory account nothing debited: GL 1200 carries the same value the shelf does (7000 == 7000 after receive 10 @ £10 then sell 3). A supplier bill still does not carry stocked lines — supplier invoices are constructor-produced journals with no persisted lines or posting hook — but it no longer needs to: the receipt already posts the AP the supplier-payment path settles. |

### The payout immediately demonstrated F3 on a real ledger

Posting the five-leg worked example to v2.3.21 produced:

```
4000 -> 1000   833.33 GBP/2
2210 -> 1000    87.67 GBP/2
2210 -> 5000    29.00 GBP/2
2210 -> 4900    50.00 GBP/2
```

Every balance is right (`1000 +921.00`, `2210 -166.67`, `4000 -833.33`, `5000 +29.00`,
`4900 +50.00`), but the narrative says **the VAT account paid the fees and the
refunds**. That is F3 not as a theory but as the first real payout.

### F3 is fixed: a declared hub narrates the payout (migration 064)

An entry may now declare the account its money actually moved through.
`payout` declares its settlement account (`bank_account_code`); the declaration
travels on the row as `transactions.mirror_hub_account_code` (NULL = greedy, the
state of every pre-064 row), and `build_formance_postings`, the posting path,
the chat preview and `verify_parity` all read it. The same five-leg payout now
mirrors as:

```
4000 -> 1000   833.33 GBP/2     revenue paid into the settlement
2210 -> 1000  166.67 GBP/2      VAT paid into the settlement
1000 -> 5000   29.00 GBP/2      the settlement paid the fees
1000 -> 4900   50.00 GBP/2      the settlement paid the refunds
```

The settlement receives 833.33 + 166.67 and pays 29 + 50, netting its posted
921.00: **no balance moved** — the encoder asserts per asset that the flows into
the hub less the flows out of it are the hub's own `debit - credit` — and no
posting makes 2210 the source of 5000 or 4900. An entry with no hub keeps the
greedy output byte-identical, including posting order (locked against a frozen
copy of the old algorithm), so every existing mirror is untouched.

The catalogue's payout worked example stays as written: it is a two-leg,
deduction-free settlement whose single non-hub leg is the credit into the
settlement account, so the hub shape and the greedy pairing render the same one
posting.

Any MCP wrapper answering "what was in this payout?" from the ledger can now
read the truth: one flow per payout leg, all routed through the account the
money actually passed through.

### P12 is fixed: reports present per asset, never pence plus cents

P10 stopped one CODE holding two assets. It did not stop two assets held on
DIFFERENT codes: bank 1000 in GBP and bank 1010 in USD were summed into one
"total assets" figure. P12 closes that:

- `_ledger_balances` returns `(code, asset) -> minor units` and no longer
  refuses a code holding two assets. `fold_single_asset(balances, asset)`
  selects one asset, or refuses by name when the caller genuinely needs one
  figure.
- `generate_bs`, `generate_pl`, `generate_tb`, `generate_cash_flow` (and
  `generate_funds`) take `asset` and filter every balance and flow BEFORE any
  subtotal, identity check or profit computation, so each figure is internally
  consistent in one unit.
- `GET /{report_type}` takes `?asset=GBP/2`. With no asset and more than one
  present, it returns the envelope
  `{"multi_asset": true, "assets": [...], "reports": {asset: payload}}`; each
  inner report is identity-checked on its own. A single-asset book is
  byte-identical to before.
- An unknown asset is a 422 naming the present assets; the CoA report accepts
  `asset` and otherwise refuses by name, telling the caller to pass one.
- The Postgres cross-check and the ageing reports have no per-asset view. The
  envelope marks `cross_check.ok = null` with that reason rather than diffing
  one asset against a cross-asset total; the ageing reports keep their existing
  refusal.

## 5. What an eCommerce event needs — coverage today

| Event | Covered? | Blocker |
|---|---|---|
| Sale, one currency, paid in full | ✅ | |
| Sale on account + later receipt | ✅ | |
| Sales tax / VAT per line, multi-rate | ✅ | |
| Refund, **full** | ✅ | credit note cancels the invoice |
| **Refund, partial** | ❌ | F6 |
| **Payment, partial / deposit** | ❌ | F5 |
| **Marketplace payout, net of fees** | ✅ | one settlement per payout, mirrored as one flow per leg through the declared settlement hub (F3 closed, 064); partial payouts need F5 and the fee/clearing account convention (F7) is still a suggestion, not a template role |
| **Marketplace fee / commission** | partial | no account convention (F7); journal-accrual can post it |
| **Sale in a foreign currency** | partial | posted at spot in base (F1); no position, no FX leg |
| **Settlement in a second currency** | ❌ | F1 |
| **COGS / stock relief on sale** | partial | invoice sales only (point 6); a partial credit returns quantity when it names the invoice line (point 7), otherwise value only. The PURCHASE side is covered for stocked items: a receipt posts Dr stock/input tax, Cr AP or bank (point 8) |
| Shipping income | partial | needs a revenue account; `Freight & Delivery` is an expense |
| Gift card / customer deposit (liability) | partial | accounts creatable, no corrector |
| Multi-entity / multi-company | ✅ | T6a/T6b work |
| Idempotent re-delivery | ✅ | outbox `reference` + `transaction_id` metadata |

## 6. The minimum before the wrapper

Ordered so that each step unblocks a class of platforms rather than one platform:

1. **Payout as a first-class journal** (F8 + F3) — a `payout` corrector that takes
   gross sales, fees, refunds and net, and posts them as *explicit, paired* legs.
   This is the single highest-value addition and needs no schema change.
2. **Partial settlement and partial credit** (F5, F6) — schema change on
   `InvoiceSettlement`/`CreditNote` and their services. Unblocks deposits,
   part-payments and partial refunds.
3. **A clearing-account convention** (F7) — a documented role account
   (`Asset (CurrentAsset)`) plus account names in the templates, so every platform
   posts fees and payouts the same way.
4. **Multi-asset postings** (F1, F2) — the structural one: per-leg `asset`, an
   explicit conversion leg, and a journal that may hold two assets. Do this last,
   and do it deliberately, because it changes `Transaction`, the mirror and the
   parity verifier together.
5. **COGS on sale** (F4) — **done for invoice sales** (migration 060, point 6).
   A partial credit's cost reversal is value-only; returning the units needs a
   line-level (not monetary) partial credit, which the current credit-note API
   does not express.

## 7. Live verification — run against the real ledger, 2026-12-02

The open question was whether Formance **v2.3.21** accepts multi-asset postings.
It does — along with more than expected. Probes ran against
`ghcr.io/formancehq/ledger` **v2.3.21** on `thebrick` (`127.0.0.1:3068`), inside a
scratch ledger, so no existing ledger was touched.

| Probe | Result | Meaning |
|---|---|---|
| Two assets in one transaction (`USD/2` + `GBP/2`) | **200** | multi-asset postings work; **F1 is closable** |
| `JPY/0 100` | **200** | zero-decimal assets fine; **F2 limit is ours, not the ledger's** |
| `BTC/8 12345678` | **200** | 8-decimal assets fine |
| Transaction `metadata` with a nested object | **400** | metadata is `map[string]string` only — flatten or JSON-encode |
| Source negative without overdraft clause | **400 `INSUFFICIENT_FUND`** | the ledger *would* enforce balances (**F9 confirmed**) |
| Same with `allowing unbounded overdraft` | **200** | we disable that check on every source, deliberately |
| `POST /transactions/batch` | **405** | no batch endpoint at that path |
| `POST /transactions/dry-run` | **405** | no dry-run at that path |
| `DELETE /{ledger}` | **405** | **a ledger cannot be deleted through the API** |
| Transaction `revert` | not reached | the probe could not get an id back — see below |

### Three live defects in our client, found by these probes

All three were invisible to the test suite because **every test mocked
`create_transaction` or faked the ledger**. The tests encoded the same
assumptions as the code, so they agreed with each other and both were wrong.

1. **`create_transaction` raised after a successful post.** v2.3.21 answers
   `{"data": {"id": 6, ...}}` — an *object*, id in `id`. The client did
   `rows[0].get("txid")` on it → `KeyError: 0`. The transaction was already
   committed, so the caller caught the exception, logged "failed to post", and
   queued the payload for retry — **and every retry created another
   transaction**. Reproduced live: `KeyError: 0` at `formance_client.py:188`.
2. **`get_transaction` lost the id.** `_normalise_transaction` read `txid`; the
   wire field is `id`, so every transaction came back `txid: null`.
3. **`create_ledger` could never create a ledger.** It posted to
   `{base_url}/v2/{ledger}` while every other method built
   `{base_url}/{ledger}/…` — so whichever way a deployment configured the base
   URL, half the client was wrong. With `/v2` in the config it requested
   `/v2/v2/{ledger}`, got a 404, and the broad `except` logged it as "Formance
   may be started later". Found by `scripts/verify_live_mirror.py`, the first
   check that ever pointed this client at a real server. Fixed by normalising
   the prefix once in `__init__`, so both spellings of the configuration work.

4. **`get_balances` requested an endpoint that does not exist.**
   `GET /{ledger}/balances` → **404**. Balances are an expansion of the accounts
   collection: `GET /{ledger}/accounts?expand=volumes`, rows shaped
   `{"address": ..., "volumes": {"GBP/2": {"input","output","balance"}}}`. This
   means the **parity verifier could never have read a live ledger** — its
   comparison was against an error.

All four are fixed, with a regression file taken from the recorded payloads
(`api/tests/unit/test_formance_client_wire.py`) and a repeatable live check
(`api/scripts/verify_live_mirror.py`). Proven live after the fix: create →
`{"txid": 8}`, get → `txid 8`, balances → `1100 +20.00 / 4000 -20.00`, and the
whole pipeline end to end — `verify_live_mirror.py` reports
`PASS postings and balances round-tripped` against v2.3.21.

### Consequence for the eCommerce plan

The correctors were never the weak link. **The transport under them was.** It is
worth stating plainly: the mirror had never reliably worked against the pinned
version, and nothing in the suite could have told us. Before the wrapper is
built, the mirror needs one end-to-end run against the live ledger with a real
journal — that is V1/V3's command, and it is now cheap to do.

### Housekeeping

The probes ran inside `probe-cov-1796250407`. It **cannot be removed** — there
is no delete-ledger endpoint (405), and ledgers share storage rather than each
owning a schema, so removing it means surgery on shared tables. It is left in
place deliberately and named here. It contains probe transactions only.

Also noted: the deployment runs `ghcr.io/formancehq/ledger:latest`, whose current
label happens to be 2.3.21. The label and the tag can diverge on the next pull;
pin the digest before production.

## 8. What I could not verify here

- **Posting-level metadata**: not probed. Transaction metadata is
  `map[string]string`; whether postings can carry their own is unconfirmed.
- **`revert`**: the probe could not retrieve a transaction id (defect 1 above)
  before running it. Now that ids parse, this is a one-call check — but it is
  not done, so nothing in this document depends on it.
- Anything requiring the application to be running: there is no API container
  on thebrick, only its database. The mirror path is proven at the client layer,
  not inside a live request.

## 9. Method

Read, in this order: `src/services/transaction_service.py` (posting builder, mirror
trigger), `src/constructors/{__init__,entry_constructors,facts}.py`,
`src/services/formance_client.py`, `src/models/{transaction,invoice,ledger_outbox}.py`,
`src/services/{ledger_outbox,ledger_parity,fx_revaluation,invoice_service}.py`,
`src/coa_templates/*.json`, `src/skills/registry.yaml`, `skills/catalog/transactions/`,
`tests/unit/test_constructors.py`. Counts and class sets were computed from the
files, not read off documentation.
