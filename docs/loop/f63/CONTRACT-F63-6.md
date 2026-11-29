# CONTRACT F63-6 — Phase 4: reports that say what they are

Source: `docs/reviews/multi-jurisdiction-gap-2026-11-29.md`, Phase 4, and the
owner decision **accounting basis is a company setting — one book, one truth**.
Two entities now differ in ways a report must not ignore: the **framework**
(`uk-gaap` / `us-gaap` / `ifrs`, which changes what the lines are called) and the
**basis** (`accrual` / `cash`, which changes whether the numbers are even
derivable).

Today `report_service.py` hard-codes `"Revenue"`, `"Direct Costs"`, `"Gross
Profit"`, `"Net Profit"` (`:480`, `:524`, …) and never reads either setting.

## A. Presentation per framework — `api/src/services/report_presentation.py` (new)

A curated table, not a heuristic:

| key | uk-gaap | us-gaap | ifrs |
|---|---|---|---|
| revenue | Turnover | Revenue | Revenue |
| direct_costs | Cost of Sales | Cost of Revenue | Cost of Sales |
| expenses | Administrative Expenses | Operating Expenses | Operating Expenses |
| gross_profit | Gross Profit | Gross Profit | Gross Profit |
| net_profit | Net Profit | Net Income | Profit for the Period |
| equity | Capital and Reserves | Stockholders' Equity | Equity |

```python
def labels_for(framework: str | None) -> dict[str, str]   # unknown/None -> uk-gaap
```

`run_pl` and `run_bs` resolve the entity once (the pattern already exists in
`_fiscal_year_start` at `:347`) and use these labels for section names and the
grand totals. **Numbers never change** — only the words. A test pins each
framework's P&L labels and asserts the totals are identical across all three.

## B. Basis is read, and a cash book is refused rather than faked

`run_pl`, `run_bs` and `run_aging` resolve the entity's `accounting_basis` and
add `"basis": "accrual" | "cash"` plus `"framework": ...` to the payload, so every
report states what it is.

For a **cash** entity those three endpoints return **409**
`cash_basis_reports_unavailable`:

> "Cash-basis reports are not available: this ledger records accrual entries
> (an invoice posts at approval), and a cash-basis statement needs payment
> allocation, which the system does not do. The entity is set to 'cash'; the
> trial balance remains available because it is basis-independent."

Reasons, stated so nobody "fixes" this by adjusting revenue with the receivables
movement: that adjustment moves the VAT in AR into revenue (wrong), and without
per-invoice settlement there is no honest cash revenue figure. A wrong number is
worse than a clear refusal.

`run_tb` **keeps working** for a cash entity — a trial balance lists balances and
does not depend on the basis; it carries the same `basis` label so the reader
knows. Unscoped reports (no entity) keep today's behaviour and say
`"basis": "accrual"`.

## C. The invoice says who the seller is, in that jurisdiction's words

`invoice_template.html` prints `Company No:` and `VAT:` unconditionally-ish
(`:213-214`, `:332-333`). A US invoice should not call the EIN a company number,
and an EU invoice should say VAT ID.

- `render_invoice_html` passes `identity_labels` from a small table keyed by the
  seller's `jurisdiction` (`identity_labels_for(jurisdiction, tax_system)`):
  - GB → `{"number": "Company No", "tax": "VAT", "registration": "VAT No"}`
  - US → `{"number": "EIN", "tax": "Sales tax permit", "registration": "Permit No"}`
  - EU member → `{"number": "Registration No", "tax": "VAT ID", "registration": "VAT ID"}`
  - unknown → the GB wording (the legacy book).
- The template uses the labels for the seller block and the footer; it prints a
  line only when the value exists (today's conditional behaviour), so a US
  company with no EIN prints no EIN line rather than an empty "Company No:".
- **No new columns.** `company_number` carries the jurisdiction's company/EIN
  number; `vat_number` carries the VAT/sales-tax/permit number. That is what the
  fields already mean to the people who filled the setup form.

## D. Tests

1. `test_report_presentation.py` — the table; unknown framework → uk-gaap;
   `run_pl` labels per framework with identical totals (a parametrised test over
   the three frameworks on the same transactions).
2. `test_report_basis.py` — an accrual entity: payload `basis == "accrual"`;
   a cash entity: `run_pl`/`run_bs`/`run_aging` 409 with the message naming the
   entity and the trial balance still 200 with `basis == "cash"`; an unscoped run
   is accrual.
3. `test_invoice_identity_labels.py` — GB/US/EU label sets; a US invoice prints
   `EIN` and not `Company No`; an EU invoice prints `VAT ID`; a missing value
   prints no line.

## E. Out of scope

Implementing cash-basis recognition (payment allocation — its own feature);
framework-specific *layouts* or extra statements (ASC 842 etc.); the catalogue's
teaching content; currency (done); the tax returns (done); `render.py`'s layout.

## Definition of done

- `pytest api`, `pytest chat-ui` green (baseline api 2418/12, chat-ui 145).
- Real Postgres (scratch, dropped): a US-gaap entity's P&L section names are
  American and its totals are unchanged; a cash entity's P&L is 409 while its TB
  is 200; a US invoice prints `EIN`, a GB invoice prints `Company No`.
- No migration; `git diff --stat` inside A–D; no deploy.


## Verification rounds (2026-11-29)

Round 1 found four defects, all fixed:

1. **The email renderer did not use the labels.** `scheduler/render.py` hard-coded
   "Revenue / Cost of sales / Net profit" in both the text and the HTML twin, so a
   UK-gaap email disagreed with its own JSON. The renderer now reads the payload's
   `section_name` and the two totals labels, with a legacy fallback.
2. **Chat/MCP bypassed the gate.** `tool_executor.report.run` summed postings
   itself — no entity scope, no basis gate, no labels — so a cash entity's chat
   user got accrual figures pooled across every entity. It now calls
   `ReportService` with the active entity, and the numbers equal the REST
   endpoint's by construction.
3. **The scheduler never gave the report an entity**, so a single-cash-entity
   deployment emailed an unscoped accrual P&L and recorded it *generated*. The
   single active entity is now resolved before the run, so the gate and the
   framework apply, and a cash book records `failed`.
4. **The refusal lost its code at the REST boundary** and one label key
   (`registration`) was dead. Both fixed; the body carries
   `{"type": "cash_basis_reports_unavailable", "message": ...}`.

Round 2 confirmed the four and found one residual: the chat `trial_balance`
branch still used a dead direct path that summed every entity's postings and
raised `NameError` (an unimported `Transaction`) — pre-existing, not a
regression, but it falsified "report.run routes through ReportService". It now
uses `ReportService.run_tb` scoped to the entity; the test proves the branch runs
through the service (and a cash entity's trial balance still works, because a
trial balance is basis-independent).
