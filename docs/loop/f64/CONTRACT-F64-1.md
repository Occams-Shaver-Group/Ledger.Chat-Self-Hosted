# CONTRACT F64-1 — cash-basis recognition (the settlement view)

Source: `docs/loop/f64/PLAN.md` (F64-1) and F63-6, which refused a cash book
rather than fake one. This contract replaces that 409 on the **P&L** with a
number, and says exactly what the number is.

Owner decision (2026-11-29): self-hosted builds cash basis; the hosted fork
inherits it unchanged.

## 0. What “cash basis” means here — and what it does not

The setting (`entities.accounting_basis = 'cash'`) is a **timing rule**, not a
second set of books. The ledger stays accrual: an invoice posts at approval
(DR 1100 / CR revenue / CR VAT). The cash P&L recognises the *same postings* on
a different date — when the trade balance settles — and never re-classifies
anything.

This is the only implementation that keeps F63-6's "one book, one truth": the
trial balance, the ledger and the balance sheet are unchanged, and the P&L
carries an auditable bridge back to the accrual figures.

**The accounting authorities this follows, and where it deliberately differs:**

| Question | Authority | This contract |
|---|---|---|
| When is revenue income? | US: IRC §446(c)(1), Reg. §1.451-1(a) (actual or constructive receipt). UK: FRS 105 (receipts and payments); ITTOIA 2005 s.25A–25F (cash basis for unincorporated businesses) | On the date the customer's cash settles the receivable |
| When is an expense deductible? | US: Reg. §1.461-1(a)(1) and §1.461-4 (economic performance **and** payment); UK: FRS 105 | On the date the supplier is paid |
| Which receipt settles which invoice? | *Clayton's Case* (1816) 1 Mer 572 (oldest debt first); debtor's right of appropriation, *Seymour v Pickett* [1905] 2 KB 715 | FIFO per contact, per side, oldest document first; a receipt dated before the debt may settle it (deposit) |
| VAT | Never revenue. UK VAT Act 1994 s.4/s.24; EU 2006/112/EC art. 63 (invoice basis), art. 167a (optional cash accounting ≤ €2m) | VAT lives in 2210/2200 and never enters revenue; cash revenue is **net**, always |
| Partial payment | Pro-rata; a mixed-rate invoice must not use one blended gross ratio | Pro-rata by **net**, per account, cumulative, integer-exact |
| Credit notes | Reduce revenue when the credit is given (or when the refund is paid) | A negative document, settled by the refund like any other |
| Bad debts | Cash basis: never recognised as revenue, so no bad-debt expense; VAT bad-debt relief (VAT Act 1994 s.36) is a VAT-scheme matter | A write-off journal (AR credit against an **expense**) is excluded, disclosed, never treated as a document |
| Depreciation | US: allowed under the cash method (§167). UK FRS 105: capital spend is deducted when paid and there is no depreciation | Excluded either way — a non-cash journal. Disclosed. |
| Capital purchases | FRS 105: deduct when paid. US: capitalise and depreciate | Classification follows the accrual books (a fixed-asset purchase stays capital), so the report is a **timing** view, not statutory accounts |

**Named limits, stated in every payload** (they are the honest boundary of a
timing view):

1. `mark_paid` is all-or-nothing; partial settlement exists only where a
   receipt was recorded. (Fixed in verification: the credit-note reversal now
   carries `contact_id=invoice.contact_id`, so a customer's refund matches the
   credit note it settles instead of becoming unapplied income.)
2. Items routed through other balance-sheet accounts (prepayments, accruals,
   payroll liabilities) are recognised when their P&L leg posts, not when cash
   moves, because this ledger does not model their settlement.
3. Foreign-currency rows are excluded, never converted (F64-3 owns FX), and the
   report says it is incomplete.
4. EU statutory accounts are accrual (Directive 2013/34/EU); this report is a
   management view there. US "constructive receipt" is not modelled (a cheque
   received but not banked).
5. A `mark_paid` with no recorded receipt is a **provisional** settlement. When
   the cash is later recorded, revenue moves to the receipt date and the
   declaration settles nothing — so a period that rested on a declaration can
   restate. That is the cash truth, not a defect, and `declared_paid` in the
   disclosure says which revenue it affects.
6. Unapplied receipts (cash beyond every document for that contact) are
   recognised as income at the receipt date on the synthetic
   `unapplied_customer_receipts` line — a cash basis recognises cash received.
   A later document absorbs the same amount on the same date, moving the *line*
   but never the period total. **Unapplied cash is withheld while the report is
   incomplete** (an unclassified trade movement may be the document it pays),
   and a refund is the opposite sign of a receipt: cash paid out is never
   income.
7. Rows with no counterparty are matched within one "unknown" bucket per side;
   that bucket pools unrelated counterparties, which is a limit of the data,
   not an allocation rule.

## A. The recognition engine — `api/src/services/cash_basis.py` (new)

No migration. The derivation is a pure function of rows already stored, which
is what makes it auditable and reproducible: same rows → same pence.

### A.1 Load (one query pair, `as_of = data.end_date`)

- **Transactions**: `entity_id == entity.id`, `status in ('posted','reversed')`,
  `coalesce(effective_date, date(recorded_at)) <= as_of`, with
  `postings → account` eager-loaded. **From inception, not from
  `start_date`** — settlement is a cumulative fact.
- **Invoices**: `entity_id == entity.id`, with `contact`, `lines`, indexed by
  `transaction_id`. Used only for the `paid_at` declaration and the display
  reference/contact.

Control accounts are resolved **by code** — `1100` trade debtors, `2000` trade
creditors — the same codes the constructors and the invoice builder post to and
the same convention `run_ap_aging` already uses. If a code exists with the wrong
category/type (`1100` not Asset/CurrentAsset, `2000` not
Liability/CurrentLiability) the service refuses:
`cash_basis_control_account_mismatch` (409), naming the code and the type found.
A code that is absent means "this book has no trade on that side" — not an error.

### A.2 Classify every transaction (one of nine outcomes)

Per transaction, compute:
`ar_net = Σ(credit − debit)` on 1100, `ap_net = Σ(credit − debit)` on 2000,
`has_cash = any(posting.account.type == 'Bank')`,
`pl = [postings with category in ('Revenue','Expense')]`,
`pl_net = Σ(revenue credits − revenue debits) + Σ(expense debits − expense credits)`
(positive = an increase in profit).

| # | Condition | Kind | Effect |
|---|---|---|---|
| 1 | `ar_net > 0`, no cash, `pl` has a **Revenue** net credit | **sales document** | gross `= ar_net`, legs `= revenue postings` (+credit/−debit) |
| 2 | `ar_net > 0`, no cash, `pl` has a **Revenue** net debit | **sales contra** | same shape, negative legs; a document that will be settled by the refund |
| 3 | `ar_net > 0`, no cash, `pl` is **Expense** | **write-off** | excluded, disclosed (limit 5 in §0) |
| 4 | `ar_net < 0`, cash, no `pl` | **receipt** | settlement `= −ar_net` |
| 5 | `ap_net > 0`, no cash, `pl` **Expense** net debit | **bill** | gross `= ap_net`, legs `= expense postings` |
| 6 | `ap_net > 0`, no cash, `pl` **Expense** net credit | **supplier contra** | negative document |
| 7 | `ap_net < 0`, cash, no `pl` | **payment** | settlement `= −ap_net` |
| 8 | no AR/AP, cash, `pl` | **direct cash** | legs recognised in full at the transaction date |
| 9 | anything else with `pl` (no cash, no trade leg — accruals, depreciation, prepayment release) | **non-cash journal** | excluded, disclosed per account |
| — | anything else with AR/AP movement not covered (e.g. opening balances, mixed AR+AP, cash+trade+P&L) | **unclassified** | excluded, disclosed, `complete: false` |

A transaction with a trade leg and **no** `pl` and no cash (e.g. a pure
reclassification between AR accounts) is `unclassified` **only if it changes a
control account**; a plain balance-sheet journal with no P&L and no control
movement is ignored silently (it cannot affect a P&L).

### A.3 Allocate (deterministic FIFO)

Per `(contact_id, side)` — contact `NULL` forms its own single bucket, disclosed
in the limits:

- Documents sorted by `(document_date, created_at, id)`; settlements by
  `(date, created_at, id)`.
- Each settlement is applied in two passes: **pass 1** to the oldest document
  dated on or before the settlement date; **pass 2** to the oldest document of
  any date (a deposit/prepayment). Amount applied `= min(remaining, outstanding)`.
- Residual after all documents: **unapplied receipt/payment**, recognised at the
  settlement date on the synthetic account
  (`unapplied_customer_receipts` / `unapplied_supplier_payments`, fixed UUIDs in
  the `…f064` range, mirroring the `f041` retained-earnings pattern). Under a
  cash basis, cash received is income; the disclosure keeps it visible instead
  of hiding it in the trade accounts.
- Then **declarations**: for each still-outstanding document whose invoice has
  `status == 'paid'` and `paid_at`, settle the remainder at `paid_at.date()`,
  source `declared_paid`. This is the `mark_as_paid` path, which flips a status
  and records no cash — the disclosure counts it separately so a reader can see
  revenue that no bank statement evidences.
- **Receipts are allocated before declarations, always** — all receipts in the
  universe first, then the `paid_at` declarations for whatever is still
  outstanding. This is the cash truth ordering and it is the rule that prevents
  double counting: a declaration is a *proxy* for cash that has not been
  recorded yet. When the cash is later recorded, the receipt settles the
  document and the declaration settles nothing, so the revenue moves to the
  **receipt date** — the honest cash-basis answer — and is recognised once.
  A closed period whose revenue rested on a declaration can therefore restate
  when the bank receipt is entered; that is correct, and the disclosure labels
  `declared_paid` so the reader knows which revenue no bank statement evidences.
- Consequences to test: a declaration followed by a receipt produces **one**
  recognition at the receipt date, never two; and a later receipt from a
  *different* contact/document cannot move a closed window.

### A.4 Recognise (integer-exact, cumulative)

For each document, over its portions in date order:
`cum` = settled pence so far, `target = round_half_up(net_total × cum / gross)`.
`delta = target − recognised_so_far`, and `delta` is spread over the legs
pro-rata to `|leg|` with **largest remainder** (floor each, distribute the
remainder by descending fraction, tie-break by account code), sign taken from
the leg. This guarantees:

- `Σ legs recognised == round_half_up(net_total × settled / gross)` at every
  step, so a fully settled document recognises exactly its net and a partial one
  never drifts by a penny;
- repeated runs are identical (no accumulation of rounding);
- a document's total recognition can never exceed its net.

`gross <= 0` or `net_total == 0` on a document → unclassified (defensive).

### A.5 Build the P&L

The recognitions are `(account, amount, date, source)`. Filter to the reporting
window and aggregate per account; a line's amount keeps its sign. The existing
section assembly is reused: `run_pl` is refactored into a pure
`_assemble_pl(current, previous, *, data, labels, basis, framework, disclosure)`
where `current`/`previous` are `{account_id: (account, amount)}` maps, and both
the accrual path (postings → totals) and the cash path (recognitions → totals)
call it. **The accrual output must remain byte-identical** — the verifier diffs
it against `HEAD`.

`comparison=True` computes the prior window from the same universe (one load at
`as_of = end_date`).

## B. The disclosure block — schema additions in `api/src/validators/report.py`

`ProfitAndLossReport` gains one optional field; nothing is removed or renamed.
The field is `null` on an accrual report, so an accrual payload differs from
HEAD only by that null — its numbers, section membership and labels are
byte-identical (proved against HEAD on the live book, §E3).

```python
class CashBasisAmounts(BaseModel):
    revenue: int; direct_costs: int; expenses: int; net_profit: int

class CashBasisLeg(BaseModel):
    account_code: str; account_name: str; amount: int

class CashBasisSettlement(BaseModel):
    document_kind: Literal["sales_invoice","sales_credit_note","bill","supplier_credit_note"]
    document_id: uuid.UUID | None          # invoices.id when the document is an invoice
    reference: str | None
    document_date: date
    contact_name: str | None
    gross: int; settled: int               # pence, signed legs carry the sign
    settled_by: Literal["receipt","payment","refund","declared_paid","mixed"]
    recognised: int                        # net recognised for this document IN THE WINDOW
    legs: list[CashBasisLeg]

class CashBasisExclusion(BaseModel):
    account_code: str; account_name: str; amount: int; count: int
    reason: Literal["non_cash_journal","write_off"]

class CashBasisUnclassified(BaseModel):
    transaction_id: uuid.UUID; reference: str | None; date: date
    ar_net: int; ap_net: int; reason: str

class CashBasisFxExcluded(BaseModel):
    kind: Literal["transaction"]; id: uuid.UUID
    reference: str | None; currency: str; amount: int

class CashBasisDisclosure(BaseModel):
    method: Literal["settlement"] = "settlement"
    label: str = "Cash basis — settlement view"
    complete: bool
    accrual: CashBasisAmounts                   # identical to the accrual report
    cash: CashBasisAmounts
    adjustment: CashBasisAmounts                # cash − accrual
    unapplied_receipts: CashBasisAmounts        # count in `count`? see below
    unapplied_payments: CashBasisAmounts
    declared_paid: CashBasisAmounts
    settlements: list[CashBasisSettlement]      # documents with activity in the window
    direct_cash: list[CashBasisLeg]             # legs recognised at the transaction date
    exclusions: list[CashBasisExclusion]
    unclassified: list[CashBasisUnclassified]
    fx_excluded: list[CashBasisFxExcluded]
    limits: list[str]
```

`CashBasisAmounts` is used for money-only aggregates; `unapplied_*` and
`declared_paid` therefore carry `revenue/direct_costs/expenses/net_profit` and
their document counts go in `settlements` (kind + source). If a count is wanted
in a test, derive it from `settlements`; do not add a second shape.

`settlements` lists only documents with at least one portion **inside the
reporting window** — it is the audit trail for the period, not the whole book.

## C. Surfaces

1. **`ReportService.run_pl`** — `_refuse_cash` is removed **for the P&L only**.
   `basis == "cash"` → `CashBasisPnl.build(...)`; accrual path untouched.
   `run_bs`, `run_ar_aging`, `run_ap_aging` keep the 409
   (`cash_basis_reports_unavailable`) with a message that now says the P&L *is*
   available on the settlement view and where, and why the balance sheet and
   aging are not (a cash balance sheet omits debtors/creditors — F64-1b).
   `run_tb` unchanged.
2. **REST** — no route change; the P&L response gains `cash_basis` (null on
   accrual). `reports.py`'s error mapping unchanged.
3. **Chat/MCP** — `_report_run` already routes through `ReportService` (F63-6
   round 1); a cash entity's `report.run profit_and_loss` now returns the
   settlement view. Add a test; change no code unless the test fails.
4. **Scheduler** — a cash entity's scheduled P&L now succeeds instead of
   recording `failed`. `scheduler/render.py` prints the basis line
   (`Cash basis — settlement view`) and one disclosure line (recognised on
   receipt/payment; accrual figure and adjustment) in both the text and HTML
   twins. The renderer reads the payload, never recomputes.
5. **Formance `/reports/formance/pl`** — for a cash entity, return the
   `ReportService` cash P&L (`report_type: "pl"`, `identities` as today) with
   `cross_check: {"diffs": [], "ok": null, "note": "cash basis is computed only
   by the Postgres engine; the Formance engine is accrual-only by construction,
   so there is no second engine to cross-check"}`. Every other Formance report
   keeps the existing mapped 409.

## D. Tests

Baseline before this change: api **2484 passed / 12 skipped**, chat-ui **145**.

1. `api/tests/unit/test_cash_basis.py` — the algorithm, on hand-built rows
   (no DB):
   - a $1,200 invoice (net 1,000 / VAT 200) marked paid → revenue **1,000**,
     never 1,200 (the VAT never enters revenue);
   - two receipts of 600 against that invoice → the same 1,000, dated at the
     receipts, in two portions (partial rounding exact);
   - a mixed-rate invoice (20% + 5%) partially settled → pro-rata by net, the
     two revenue lines sum to the cumulative target exactly;
   - **FIFO**: contact with invoices Jan/Mar, one receipt in Feb → Jan settled
     first, the surplus applied to March (pass 2) at the February date;
   - **deposit**: receipt before any invoice, then an invoice later → revenue at
     the receipt date, and *not* again at `paid_at` (no double count);
   - **credit note**: invoice 1,200, credit 360, receipt 840 → revenue 700;
     and invoice paid in full then credited and refunded → 1,000 − 300 = 700;
   - **write-off** (DR bad debt / CR AR) → excluded, no revenue effect, listed
     under `exclusions[reason="write_off"]`;
   - **bill + payment**: supplier invoice 500 + VAT 100, paid → expense 500;
   - **unapplied receipt** (customer with no documents) → revenue on
     `unapplied_customer_receipts` at the receipt date;
   - **non-cash journal** (depreciation, accrual) → excluded and disclosed;
   - **direct cash** (card purchase, cash sale) → recognised at its own date;
   - **determinism**: two runs over the same rows produce identical disclosure
     JSON;
   - **declaration, then receipt**: invoice marked paid in January, bank receipt
     entered in February for the same amount → **one** recognition, dated in
     February; January's declaration recognises nothing once the receipt exists;
   - **stability**: adding a later-dated receipt for a *different* contact (or a
     receipt beyond all documents) leaves every total in a closed window
     unchanged; a receipt that supersedes a declaration moves the revenue to the
     receipt date, and the test asserts that is the *only* movement.
2. `api/tests/unit/test_report_basis.py` — updated, not deleted: cash P&L is
   **200** with `basis == "cash"`, `cash_basis.method == "settlement"` and
   `accrual ==` the accrual run for the same rows; BS/AR-aging/AP-aging still
   409 with the new message naming the P&L; TB still 200; unscoped still
   accrual and `cash_basis is None`.
3. `api/tests/integration/test_cash_basis_pg.py` — **real Postgres**, through
   the API where possible: cash entity + COA + contact + approved invoice +
   `mark_paid` → revenue = net; receipt path; supplier bill + payment; credit
   note; a USD invoice → excluded + `complete: false` + `fx_excluded`;
   accrual entity unchanged; cash TB 200; cash BS 409; Formance `pl` returns
   the settlement view with `cross_check.ok is None`.
4. `api/tests/unit/test_report_render.py` (or the existing render test file) —
   the emailed P&L states the basis and the adjustment.

## E. Definition of done (loop discipline)

1. Contract committed first (this file), then one atomic implementation commit.
2. `pytest api` green from a clean run — no new failures, no new skips (12 is
   the baseline); `pytest chat-ui` 145 green.
3. **Independent verifier** (no part in the implementation) reads the diff
   against this contract and gets a written report; every finding is either
   fixed or answered in the contract's `Verification rounds` section.
4. **Real Postgres scratch database** (created for the run, dropped after,
   confirmed gone): the integration file passes against a **schema-only clone of
   the deployed schema** (`pg_dump -s`), including a live probe of
   `POST /api/v1/reports/run` returning the settlement view for a cash entity.
5. `git diff --stat` touches only `docs/loop/f64/CONTRACT-F64-1.md`,
   `api/src/services/cash_basis.py`, `api/src/services/report_service.py`,
   `api/src/validators/report.py`, `api/src/routes/formance_reports.py`,
   `api/src/scheduler/render.py`, `api/tests/**`. No migration.
6. No deploy; production stays F63 (`5ed939d`, schema 038).

## F. Out of scope

Cash balance sheet, cash aging, cash-basis sales-tax/VAT returns (a sale-date
tax), FX (F64-3), changing `mark_paid` to record partial payments, any change to
the tax engine, a stored allocation table (revisit only if the derived
allocation is ever shown to be unstable — the stability test is the guard).


## Verification rounds (2026-11-29)

An independent verifier read the diff against this contract and returned
**FAIL** with fifteen findings. All were resolved in the working tree:

1. **BLOCKER — a product credit note could never be settled.** `create_credit_note`
   built its reversal journal with no `contact_id`, so the credit note sat in the
   NULL bucket while the customer's refund sat in the contact bucket and became
   unapplied income (verified scenario: revenue 2200 where the truth is 0).
   Fixed at the breach, not the symptom: the reversal now carries
   `contact_id=invoice.contact_id` (`invoice_service.create_credit_note`), the
   same field `approve_invoice` and the cancellation reversal already set.
2. **BLOCKER — an unapplied refund was recognised as positive revenue.** The
   unapplied amount now takes the settlement's direction
   (`amount = −direction × remaining`), so a refund reduces revenue and a
   supplier refund reduces expense. Tested both sides.
3. **MAJOR — the Formance route swallowed any database error.** It now logs the
   failure, skips the Postgres cross-check and says so in `cross_check.note`
   (`ok: null`) instead of silently presenting accrual engine numbers as
   cross-checked.
4. **MAJOR — integration coverage was thin.** The real-Postgres file grew from
   four to eight tests (bill + payment, foreign-currency exclusion, the bridge
   equalling the accrual report, the cash trial balance, the HTTP route) and runs
   against the **deployed** schema, not a `create_all` approximation.
5. **MAJOR — chat showed cash numbers without saying so.** `_format_pl` now
   prints the basis line, the accrual figure and the cash adjustment; the chat
   test asserts the label, so it can only pass on a real settlement view.
6. **MINOR — `settled_by` reported `mixed` for a single refund.** `refund` is now
   its own value.
7. **MINOR — the NULL-contact bucket was undisclosed.** Added to `LIMITS` (limit 7).
8. **MINOR — `fx_excluded.kind == "invoice"` was unreachable.** The variant is
   gone; FX is excluded at transaction level.
9. **MINOR — a zero-net (VAT-only) document's cash became income.** Such a
   document is now `unclassified` per A.4, and unapplied cash is withheld while
   the report is incomplete (limit 6).
10. **MINOR — exclusion `count` counted postings.** It now counts journals.
11. **MINOR — the control-account gate checked type but not category.** It now
    requires Asset (1100) and Liability (2000) as well.
12. **NIT — dead helpers and an `Any` leak.** The two helpers the refactor
    orphaned are gone; `_assemble_pl` takes `Optional[CashBasisDisclosure]`.
13. **NIT — the skip count.** The suite is 2514 passed / 20 skipped: the 12
    pre-existing skips plus the 8 conditional real-Postgres tests.
14. **NIT — test quality.** The determinism test now compares the disclosure
    JSON; the mixed-rate comment states the correct target formula.
15. **NIT — contract tension.** A.5 now says what is true: numbers and section
    membership are identical; the only addition is the null `cash_basis` field.

Verified after the fixes: `pytest api` 2514 passed / 20 skipped; chat-ui 145;
real Postgres 8/8 against the schema-only clone; the accrual P&L is still
byte-identical to HEAD on the live book (empty diff over 83 lines of JSON); and
the live book's settlement view is `complete: true` with 10 documents and no
unclassified or foreign-currency rows.
