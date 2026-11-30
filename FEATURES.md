# What ledger.chat can do

A one-page map of the product, in plain language. Every row was checked
against the running system on **2026-11-29**; where something has a limit, the
limit is in the row rather than in a footnote.

**Status key**

| Mark | Means |
|---|---|
| ✅ | Works today, tested and used |
| ⚠️ | Works, with a limit spelled out in the row |
| ⛔ | Not built (listed so you know it is deliberate) |

> This is a **self-hosted, single-company-first** bookkeeping system for sole
> traders and companies in the **UK, the US and the EU**. Each company is set
> up in its own country and keeps its books in **one base currency** (GBP, USD
> or EUR), with explicit-rate foreign-currency documents, realised settlement
> differences and period-end revaluation. It is functional but not yet
> production-certified —
> read [`README.md`](README.md#project-status-2026-11-29) before putting real
> books in it.

---

## 1. Everyday bookkeeping (in the chat)

| You can | Where | Status |
|---|---|---|
| Record an expense, income, transfer or payment by typing it | Chat box | ✅ preview → approve → post |
| Ask questions ("what's my bank balance?", "who owes me money?") | Chat box | ✅ 5 query types, answered from the ledger |
| Upload a receipt or bill (PDF/JPG/PNG) and have it become a draft | 📎 in the chat | ⚠️ extraction is text-based; you review before anything posts |
| Have every entry checked before it posts | Entry preview | ✅ nothing posts without approval |
| See the books explained in plain English | "Books in plain English" pane | ✅ generated from your real reports |

## 2. Sales and invoices

| You can | Where | Status |
|---|---|---|
| Create a draft invoice with lines in the **company's currency** and a tax rate per line | Invoices pane → `+ New` | ✅ a VAT rate on a VAT company, or a **US state** on a sales-tax company |
| Charge a tax-free or exempt sale | The line's rate | ✅ a stated `0%`/`exempt` is honoured as an exempt sale (no jurisdiction recorded); naming a state *and* stating zero is refused |
| Reverse-charge a VAT supply | The line's flag | ⚠️ VAT companies only and only at 0%; the invoice prints “Reverse charge: VAT to be accounted for by the recipient.” — no reverse-charge *reporting* is built |
| Correct a draft in place (customer, dates, lines, accounts, notes) | Click the draft — it opens editable | ✅ until a journal exists; then it is read-only and says why |
| See the number approval *would* issue | The draft's card | ✅ labelled as taken at approval — another draft approved first would take it |
| Preview the double entry, then approve it | Entry preview → Approve | ✅ approval assigns `INV-YYYY-NNNN` and posts the DR/CR |
| Find an invoice without scrolling a growing list | `Issued` filter above the list | ✅ this month / 30 / 90 days / year / all / custom |
| Get the invoice as a PDF, with your company's real details | Card → Download PDF | ✅ seller identity comes from Company settings; a missing one is refused rather than printed wrong |
| Know which account the tax credits | Automatic | ✅ **2200 Sales Tax Payable** for a US company, **2210 Output VAT** for a VAT one; US sales tax is never recoverable |
| Understand the `$` or `€` on the PDF | Automatic | ✅ the symbol is the company's currency and the code row stays; there is no conversion — a wrong currency is a wrong *company* setting |
| Mark an invoice sent and keep the exact PDF that was issued | Card → Send | ⚠️ archives the copy; it does **not** email the customer |
| Correct a sent invoice | Credit note | ✅ the original is never edited |
| Cancel an approved invoice | Card → Cancel | ✅ posts a reversing entry; the number is not reused |
| Create a part payment or chase an overdue invoice | — | ⚠️ statuses exist; no automated reminders |

## 3. Purchases, bills and contacts

| You can | Where | Status |
|---|---|---|
| Store a supplier bill with the file that justifies it | 📎 upload | ✅ content-addressed, stored in Postgres (25 MiB cap) |
| Stop the same bill being entered twice | Automatic | ✅ 409 `duplicate_document` |
| Keep the supplier's own invoice number | Automatic | ✅ printed in the description, not lost |
| Merge duplicate contacts without losing history | Contacts → merge | ✅ references repointed, balances summed, source archived |
| Keep a counterparty on every purchase | Automatic | ✅ a purchase must name who it was with (Cash is a real counterparty) |

## 4. Banking

| You can | Where | Status |
|---|---|---|
| Import a bank statement | CSV (7 UK banks + generic) or OFX | ✅ |
| Stop re-importing the same transactions | Automatic dedup | ✅ |
| Categorise with rules instead of one by one | Bank rules | ✅ 96 seeded merchant rules |
| Match bank lines to entries | Reconciliation | ✅ 1:1, 1:many, partial |
| Connect a live bank feed | — | ⚠️ provider abstraction exists; no live provider is configured |

## 5. VAT and tax

| You can | Where | Status |
|---|---|---|
| See VAT periods and 9-box returns | VAT section / reports | ✅ UK VAT companies; boxes derive from the ledger (2210/2220 + Revenue/Expense) |
| Use standard, flat-rate or cash accounting | VAT settings | ✅ these are **VAT schemes**, not the company's accounting basis |
| Prepare an MTD submission payload | VAT → MTD | ⚠️ payload and connection scaffolding exist; **nothing has been filed with HMRC**, and MTD is **UK-only** — a non-GB company gets 409 before any HMRC call |
| Reconcile a VAT return to the ledger | Reports | ✅ via the Postgres cross-check |
| Read a VAT summary for any VAT company | `GET /api/v1/tax/vat-summary` | ✅ output VAT by rate, input VAT from 2220, net payable — negative means repayable |
| Collect sales tax in several US states | Add Company → state registrations | ✅ each state is registered at a seeded blended rate (a default, not tax advice; the seed never overwrites an edited row) |
| See what sales tax was collected, by state | `GET /api/v1/tax/sales-tax-return` | ✅ posted invoices only; credit notes net; a registered state with no sales shows a zero row; exempt sales share one “no jurisdiction” row |
| Settle a sales-tax return | `POST /api/v1/tax/sales-tax-return/remit` | ⚠️ drafts **DR 2200 / CR bank**; it never posts — you approve it like any entry. No US state e-filing |

## 5a. Multi-jurisdiction (UK / US / EU)

| You can | Where | Status |
|---|---|---|
| Add a company in the UK, US or EU | Add Company → Country | ✅ GB, US, DE, FR, IE, NL; the country decides the legal types, framework, currency, fiscal-year default and tax registration |
| Get a chart of accounts that matches the country | Automatic | ✅ resolved **server-side** from country + legal type + tax flag (11 charts); a missing chart is a **422 before the company exists**, never a company with no books |
| Record a foreign-currency document | Transaction/invoice create with `currency` + `exchange_rate` | ✅ the rate is **required, never defaulted**; postings are translated to the base currency; same-currency requests need no rate |
| Settle a foreign invoice or bill and realise the difference | `POST /api/v1/invoices/{id}/settle`, `POST /api/v1/bills/{id}/settle` | ✅ caller supplies the **base cash** actually moved; gain/loss posts to 4900/5900; one full settlement per document |
| Revalue open foreign AR/AP at a period end | `POST /api/v1/fx/revaluations`, `POST /api/v1/fx/bill-revaluations` | ✅ caller supplies the closing rate; unrealised gain/loss posts to 4910/5910 with a day-one reversal; settlement inside a revalued period is refused |
| Get report wording your framework uses | Financial Reports | ✅ uk-gaap Turnover / Cost of Sales / Net Profit; us-gaap Revenue / Cost of Revenue / Net Income; IFRS Revenue / Cost of Sales / Profit for the Period — the **numbers are identical** |
| Put the company on a cash basis | Add Company → Accounting basis | ✅ the P&L recognises settled cash (accrual column and realisation trail beside it); the balance sheet and aging still answer **409** (cash semantics for them are not designed); the **trial balance works on both bases** |
| Print the right seller identifiers | Invoice PDF | ✅ Company No + VAT (GB), EIN + Sales tax permit (US), Registration No + VAT ID (EU) — each line only when the value exists |
| Correct a seeded tax rate | `tax_jurisdictions` table | ⚠️ integer **basis points**, so 8.25% is 825; 14 seeded defaults (not tax advice) and the seed never overwrites an edited row — there is no rates screen yet |
| Name the state on an invoice line | `tax_state` on the line, or the UI's state picker | ✅ one registration may be omitted; an unregistered state is refused listing the registered states; chat **asks which state** when there are several |

## 6. Reports

| You can | Where | Status |
|---|---|---|
| Profit & Loss, Balance Sheet, Trial Balance | Financial Reports pane | ✅ accrual companies; a cash-basis company's P&L is computed from settled cash, its balance sheet is refused with 409, and its trial balance still runs |
| Aged receivables / payables | Financial Reports pane | ✅ accrual companies (409 on a cash basis) |
| Report labels that match your framework | Automatic | ✅ Turnover / Revenue vs Cost of Sales / Cost of Revenue vs Net Profit / Net Income / Profit for the Period; the numbers do not change |
| Cash flow and funds statement | Financial Reports pane | ✅ |
| Chart of accounts with balances | Financial Reports pane | ✅ |
| Cross-check every report against the ledger engine | Footer of each report | ✅ "Postgres agrees / disagrees" |
| Export | API | ✅ JSON, CSV, HTML, PDF |
| Collapse a report pane when the screen is shared | ▾ in the pane header | ✅ every pane does this; the choice is remembered |

## 7. The company, users and control

| You can | Where | Status |
|---|---|---|
| Keep several companies separate | Entity switcher | ✅ each has its own chart of accounts, country, framework and books — and its **own currency** (GBP, USD or EUR) |
| Set up a US or EU company | Add Company → Country | ✅ GB/US/DE/FR/IE/NL profiles: legal types, framework and currency follow the country, and the chart is resolved server-side. A chart that does not exist is a 422 **before** the company is written |
| Choose a currency per company | Add Company | ✅ defaulted from the country; every record and display follows it. A request naming a different currency is 422 |
| Cash vs accrual accounting | Add Company → Accounting basis | ⚠️ the setting is stored; a **cash** company's P&L, balance sheet and aging are refused (409) rather than restated — the trial balance still runs |
| Give people logins with different roles | Company → users | ✅ owner / admin / accountant / bookkeeper / viewer |
| Require approval above a threshold | Approval settings | ✅ 500 default in the company's currency; a one-person book records a self-authorised decision instead of stranding the entry |
| See what changed and who did it | Audit trail on entries | ✅ |

## 8. Getting help — and getting it fixed

| You can | Where | Status |
|---|---|---|
| Report a bug without leaving the app, with the console attached | 🐞 in the topbar | ✅ captures notes, console, failed requests, the commit and a screenshot |
| Know your report is safe to send | Automatic | ✅ credentials are stripped; the screenshot is of the view, not the form |
| Know a report cannot be weaponised | Automatic | ✅ every report is triaged before publication; a suspicious one is **quarantined** and published nowhere |
| Have the bug fixed for you | Automatic | ✅ a worker picks up the issue within 30 minutes, fixes it, runs both test suites and opens a **pull request** |
| Stay in control of what ships | GitHub | ✅ the worker never merges and never pushes to `main` — a person reviews the PR |

## 9. Deliberately not built

| Not there | Why |
|---|---|
| FX and currency conversion | one currency per company by decision; a record naming another currency is refused, not converted |
| Per-country EU charts | one `eu_generic_ifrs` chart covers DE, FR, IE and NL |
| OSS / reverse-charge reporting | only the reverse-charge flag and its invoice note exist |
| US state e-filing | the sales-tax return is a calculation plus a draft remittance you approve |
| Cash-basis report recognition | a cash-basis company's P&L, balance sheet and aging are refused (409); only the trial balance runs |
| Emailing an invoice to the customer | `Send` archives and marks it sent; delivery is the hosted product's job (see `backlog/002`) |
| A customer-facing invoice link | the `viewed_at` column is written by an endpoint nothing links to |
| Payment links / taking card payments | not started |
| Filing VAT with HMRC | the MTD payload exists (UK only); submission does not |
| A live bank feed | provider abstraction only |
| Multi-tenant hosting | the deployment serves one account; the store is per-account |
| Banking-grade backups, SSO, audit export | this is self-hosted software, not a service |

---

## Where to read more

- [`README.md`](README.md) — architecture, the honest status table, and the limits of what is enforced.
- [`USER_MANUAL.md`](USER_MANUAL.md) — step-by-step operator instructions.
- [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md) — the review that decided these statuses.
- [`docs/contracts/`](docs/contracts/) — one file per feature, with the tests that prove it.

## 9. EU e-invoices, validation and foreign currency (F64)

| You can | Where | Status |
|---|---|---|
| Export an invoice as an EN 16931 e-invoice | `GET /api/v1/invoices/{id}/e-invoice?format=ubl\|cii&profile=en16931\|facturx` | ✅ UBL 2.1 and CII; the Factur-X profile requires BT-10 (buyer reference) |
| Validate before sending | `…?dry_run=true` | ✅ the Python rule report **and** the official report: XSD plus the CEN Schematron (vendored, SHA-256-pinned, run with SaxonC) — `status: pass / fail / unverified` |
| Download a hybrid Factur-X PDF | `GET /api/v1/invoices/{id}/factur-x` | ✅ the invoice PDF with `factur-x.xml` embedded, `/AF`, `/UF` and the Factur-X XMP; archived content-addressed |
| Audit the PDF structure | `…/factur-x?dry_run=true` | ✅ structure checks and `conformance: unverified` (no false PDF/A claim; veraPDF optional via `VERAPDF_BIN`) |
| Import a supplier's UBL/CII as a draft bill | `POST /api/v1/invoices/import-e-invoice` | ✅ expense account and (for a foreign bill) the rate are the caller's; duplicate and arithmetic refusals by name |
| Know what the validator enforces | docs/loop/f64/CONTRACT-F64-2d.md | ✅ XSD + EN 16931 Schematron, BR-CL-14 ISO country normalisation, CII/UBL syntax rules |
| Record and settle a foreign document | transaction/invoice create, settle endpoints | ✅ explicit rate, base postings, realised gain/loss (4900/5900) |
| Revalue open foreign AR/AP at period end | `/api/v1/fx/revaluations`, `/api/v1/fx/bill-revaluations` | ✅ unrealised pair 4910/5910 with a day-one reversal |

> Not built (hosted tier): rate feeds, Peppol access points, invoice email/pay
> links, VIES, MTD ITSA, 1099-NEC, i18n, EU data residency. PDF/A-3
> *conformance* is not claimed: the structure is produced and audited, and a
> WeasyPrint source has no ICC output intent.
