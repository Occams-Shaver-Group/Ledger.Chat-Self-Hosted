# CONTRACT F64-3 — transaction-level FX (the base ledger)

Source: `docs/loop/f64/PLAN.md` (F64-3) and the owner decision that self-hosted
scope includes **transaction-level FX**. This is the largest of the three
compliance gaps, so it is split into three atomic iterations:

| Iteration | What it delivers |
|---|---|
| **F64-3a (this contract)** | A document may be in another currency: an explicit rate, postings in the entity's **base** currency, the document's own amounts kept on the document |
| **F64-3b** | Settlement differences: paying a foreign invoice at a later rate posts the realised FX gain/loss |
| **F64-3c** | Period-end revaluation of open foreign monetary items at the closing rate, with reversal |

## The accounting model (IAS 21 / FRS 102 s.30 / ASC 830)

This ledger is a **functional-currency ledger**. Every posting is in the
entity's base currency; a foreign document carries its own amounts *and* the
rate, and the journal is the base translation. That is what makes every report,
the trial balance, the VAT return and the cash-basis view keep working without
knowing about FX at all.

- **Transaction date rate.** The rate is supplied by the caller — there is no
  rate feed in self-hosted scope, and inventing a rate is exactly the kind of
  number this codebase refuses. The caller's rate is the **tax-point rate**
  (HMRC Notice 725 allows it; IAS 21 uses the transaction-date spot).
- **Translation.** `base_amount = round_half_up(doc_amount × rate_e8 / 1e8)`,
  where `rate_e8` is *base minor units per document minor unit × 1e8*
  (GBP base, EUR document at £0.85/€: one cent = 0.85p → `rate_e8 = 85_000_000`).
- **Balance is exact.** Per-line base amounts are computed cumulatively with the
  largest-remainder rule used by F64-1, so Σ base debits == Σ base credits to the
  penny, never a rounding plug.
- **The document keeps its own numbers.** `transactions.total_amount`,
  `invoices.subtotal/vat_total/total`, the PDF and the e-invoice stay in the
  document currency. Only the postings are base.

## A. What changes

### A.1 Schema (migration 041, `down_revision = "040"`)

| Column | Type | Meaning |
|---|---|---|
| `transactions.exchange_rate_e8` | `BIGINT NULL` | base minor per document minor × 1e8; NULL = the row was posted before FX and is same-currency |
| `transactions.base_currency` | `VARCHAR(3) NULL` | the entity's currency when the journal was created (a snapshot: changing the entity later must not restate history) |
| `invoices.exchange_rate_e8` | `BIGINT NULL` | the rate the invoice was approved at |

`postings.debit_amount` / `credit_amount` become **base** minor units by
definition. For a same-currency transaction that is what they already are, so
no row is rewritten and every existing report is unchanged.

### A.2 The rule that changes

`effective_currency` (transaction service) and the invoice currency check
currently **refuse** a document currency different from the entity's
("one company keeps one currency"). They now refuse only when the document
currency is foreign **and no rate is supplied**:

- same currency → rate is `1e8`, base == document (today's behaviour, byte for
  byte);
- foreign currency + `exchange_rate` → accepted, translated, posted in base;
- foreign currency + no rate → refused by name
  (`fx_rate_required`, 422), naming both currencies.

The rate is parsed from a decimal string (`"0.85"`, `"1.1723"`) into `rate_e8`
exactly; more than 8 decimals, zero or negative is `fx_rate_invalid` (422).

### A.3 Who supplies the rate

| Surface | Field |
|---|---|
| `POST /api/v1/invoices` / `PATCH` | `exchange_rate` (required when `currency != entity.currency`) |
| `POST /api/v1/transactions` (and the capture tools) | `exchange_rate` |
| The chat/MCP capture path | the facts object gains `exchange_rate`; without it a foreign capture is refused with the same code |
| `POST /api/v1/invoices/import-e-invoice` | `exchange_rate` (the supplier's document carries amounts, not a rate) |

A rate is **never defaulted, cached or guessed** in this iteration. A stored
rate table and the feeds that fill it are a hosted concern (and F64-3c will read
a closing rate the caller supplies).

### A.4 The invoice path

`build_invoice_postings` translates each line's net, the VAT and the gross at
the invoice's rate, cumulatively so the journal balances exactly. AR is base,
revenue is base, VAT is base — the VAT return is therefore in base at the
tax-point rate, which is what HMRC and the EU VAT directive expect.

Approval stores `invoices.exchange_rate_e8` next to the existing
`transactions.exchange_rate_e8`; the invoice's own amounts and its PDF/UBL stay
in the document currency.

### A.5 The purchase side

The `supplier-invoice` constructor and the e-invoice importer take the same
rate and post base. The importer's current refusal
(`e_invoice_import_currency_unsupported`) becomes a rate requirement: a foreign
supplier invoice imports when `exchange_rate` is given, and is refused by name
when it is not.

### A.6 The cash-basis engine (F64-1)

F64-1 excludes foreign-currency rows and marks the report incomplete. With the
base ledger that exclusion is lifted for rows that carry a rate: their postings
are base, so the settlement view can recognise them. A row with no rate
(pre-FX legacy, or a foreign document that somehow bypassed the gate) is still
excluded and disclosed. `LIMITS` is amended accordingly.

## B. Reports, VAT and the e-invoice: unchanged by construction

Every report sums postings, so it is already in base. The trial balance stays
balanced. The VAT return sums 2210/2200 postings, which are base. The e-invoice
and the PDF read the invoice's own currency and amounts. **No report code
changes** — and the verifier must prove that: the same GBP book before and after
this iteration produces byte-identical P&L, balance sheet and trial balance.

## C. Tests

Baseline: api **2580 passed / 31 skipped**, chat-ui **150**.

1. `api/tests/unit/test_fx.py` — the arithmetic:
   - `rate_e8` parsing (`"0.85"` → 85_000_000; `"1.17234567"` exact; 9 decimals,
     zero, negative, junk refused);
   - a EUR invoice at £0.85/€ with two lines and 20% VAT translates to base
     postings that balance **exactly**, with the largest-remainder residue on the
     right line;
   - a same-currency document is unchanged (rate 1e8, base == document).
2. `api/tests/unit/test_fx_refusals.py` — foreign without a rate
   (`fx_rate_required`), bad rate (`fx_rate_invalid`), and the invoice/transaction
   paths both.
3. `api/tests/integration/test_fx_pg.py` — **real Postgres** (schema clone,
   041 applied): a GBP entity, an EUR invoice approved at a rate → the journal
   is base and balances, the invoice's own totals stay EUR, the trial balance
   balances, the PDF/e-invoice still say EUR, and the cash-basis view recognises
   the settled invoice instead of excluding it.
4. `api/tests/unit/test_fx_import.py` — the importer accepts a foreign document
   with a rate and refuses it without one.

## D. Definition of done (loop discipline)

1. Contract committed first; one atomic implementation commit.
2. `pytest api` green plus the new tests; `pytest chat-ui` 150.
3. **Independent verifier**, every finding fixed or answered.
4. **Real Postgres scratch database** (038 → 039 → 040 → 041), created and
   dropped, confirmed gone; migration downgrade/upgrade exercised.
5. **The GBP book is unchanged**: accrual P&L, balance sheet and trial balance
   byte-identical to `HEAD` on the live book (the F64-1 proof, repeated).
6. Diff: `docs/loop/f64/CONTRACT-F64-3.md`,
   `api/alembic/versions/041_fx.py`, `api/src/models/{transaction,invoice}.py`,
   `api/src/services/{transaction_service,invoice_service,currency,e_invoice_import}.py`,
   `api/src/validators/{transaction,invoice}.py`, `api/src/routes/{invoices,transactions}.py`,
   `api/tests/**`. **No deploy.**

## E. Out of scope (the 3b/3c iterations)

- **Settlement differences** (3b): paying a foreign invoice at a later rate
  posts a realised gain/loss. It needs the payment-to-invoice allocation that
  this ledger does not store yet; 3b adds it.
- **Revaluation** (3c): open foreign AR/AP at the closing rate, with reversal.
- **Rate feeds / providers**: hosted. A rate table, if added, is filled by the
  caller (3c), never silently.
- **Zero-decimal currencies** (JPY and friends): the minor-unit assumption is
  baked into this ledger (F63-5 says so); supporting them is its own change.
- Crypto, triangulation, and any tax-engine change.
