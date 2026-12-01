# What ledger.chat can do

A one-page map of the product, in plain language. Every row was checked
against the code at HEAD on **2026-12-01**; where something has a limit, the
limit is in the row rather than in a footnote.

**Status key**

| Mark | Means |
|---|---|
| ✅ | Works today, tested and used |
| ⚠️ | Works, with a limit spelled out in the row |
| ⛔ | Not built (listed so you know it is deliberate) |

> This is a **self-hosted, single-company-first** bookkeeping system for sole
> traders and companies in **GB, the US (state and local sales-tax
> registrations), DE, FR, IE and NL** — those six are the only jurisdiction
> profiles, and they decide the legal types, charts of accounts, report
> wording and currency. Each company keeps its books in **one base currency**
> (GBP, USD or EUR); a foreign-currency document carries an explicit rate,
> with realised settlement differences and period-end revaluation recorded
> against it. Seeded tax rates are **defaults, not tax advice**. It is
> functional but not production-certified, and it is not a turnkey install —
> `docker compose up` needs credentials in the environment first (README,
> "Running with Docker"). Read
> [`README.md`](README.md#project-status-2026-11-30) before putting real books
> in it.

---

## 1. Everyday bookkeeping (in the chat)

| You can | Where | Status |
|---|---|---|
| Record an expense, income, transfer or payment by typing it | Chat box | ✅ preview → approve → post |
| Ask a question about the books | Chat box | ⚠️ five query types (trial balance, account balance, accounts, contacts, pending drafts); "who owes me money?" gets the receivables control total from the trial balance, not a per-customer list |
| Upload a receipt or bill (PDF/JPG/PNG) and have it become a draft | Paperclip in the chat | ⚠️ the text is extracted and read by the model; one document becomes one draft entry, and you review it before anything posts |
| Have a large entry checked before it posts | Entry preview | ⚠️ four posting paths only, and anything under 50,000 minor units auto-posts — see §9 |
| Switch company and keep each company's own conversation | Entity switcher | ✅ the transcript, the model context and the audit session are stored per company; switching back restores that company's chat |
| Read back the conversation behind a draft | `GET /api/v1/orchestrator/sessions/{session_id}` | ✅ every user/assistant turn is stored with its entity, payload and draft link; the read verifies a per-session SHA-256 chain and says `verified: true/false` |
| See the books explained in plain English | "Books in plain English" pane | ✅ built from your real P&L and balance sheet; no mock fallback |

## 2. Sales and invoices

| You can | Where | Status |
|---|---|---|
| Create a draft invoice with lines in the **company's currency** and a tax rate per line | Invoices pane → `+ New` | ✅ a VAT rate on a VAT company, or a registered state on a sales-tax company |
| Charge a tax-free or exempt sale | The line's rate | ✅ a stated `0%`/`exempt` is honoured as an exempt sale; naming a state *and* stating zero is refused |
| Reverse-charge a VAT supply | `reverse_charge` on the line | ⚠️ API only (no UI control, and the chat facts do not carry it); VAT companies only, at 0% only; the invoice prints "Reverse charge: VAT to be accounted for by the recipient" — no reverse-charge *reporting* is built |
| Correct a draft in place (customer, dates, lines, accounts, notes) | Click the draft — it opens editable | ✅ until a journal exists; then it is read-only and says why |
| See the number approval *would* issue | The draft's preview | ✅ labelled as proposed — another draft approved first would take it |
| Preview the double entry, then approve it | Entry preview → Approve | ✅ approval assigns `INV-YYYY-NNNN` and posts the DR/CR |
| Find an invoice without scrolling a growing list | `Issued` filter above the list | ✅ this month / 30 / 90 days / year / all / custom |
| Get the invoice as a PDF, with your company's real details | Card → Download PDF | ✅ seller identity comes from the company; a missing one is refused rather than printed wrong |
| Know which account the tax credits | Automatic | ✅ **2200 Sales Tax Payable** for a US company, **2210 Output VAT** for a VAT one; US sales tax is never recoverable |
| Mark an invoice sent and keep the exact PDF that was issued | Card → Send | ⚠️ archives the copy; it does **not** email the customer |
| Correct a sent invoice | `POST /api/v1/invoices/{id}/credit-note` | ⚠️ no UI button (API or the `invoice.credit_note` MCP tool), and the credit must reverse the **whole** invoice (a partial credit is refused 422); the original is marked cancelled and never edited, and the reversal posts directly, outside the approval gate |
| Cancel an invoice created by mistake | `POST /api/v1/invoices/{id}/cancel` | ⚠️ API only, and only while the invoice is still `draft` (approved-but-unsent counts); a sent invoice can only be credited; the number is not reused |
| Take a part payment or chase an overdue invoice | — | ⚠️ settlement is full-value only; statuses exist, but there are no automated reminders |

## 3. Purchases, bills and contacts

| You can | Where | Status |
|---|---|---|
| Store a supplier bill with the file that justifies it | Paperclip in the chat | ✅ content-addressed in Postgres (25 MiB cap) |
| Stop the same bill being entered twice | Automatic | ⚠️ only when the supplier **and** the supplier's own invoice number both match an existing entry; a bill with no number is not checked |
| Keep the supplier's own invoice number | Automatic | ✅ printed in the description, not lost |
| Merge duplicate contacts without losing history | Contacts → Merge | ✅ references repointed, balances summed, source archived; both cards must be in the same company and the same family |
| Keep a counterparty on every purchase | Automatic | ✅ posting refuses with 422 `counterparty_required`; Cash is a real counterparty |

## 4. Banking

| You can | Where | Status |
|---|---|---|
| Import a bank statement | `POST /api/v1/bank/import/csv` (7 UK banks + generic) or `…/import/ofx` | ✅ API only — there is no bank pane in the UI |
| Stop re-importing the same transactions | Automatic dedup | ✅ SHA-256 import hash for CSV, FITID for OFX |
| Categorise with rules instead of one by one | `POST /api/v1/bank/rules/load-defaults`, then apply | ⚠️ the 96-rule template is **not** seeded — it must be loaded by hand — and every action writes a free-text **category label**, never a ledger account; no rules UI |
| Match bank lines to entries | Reconciliation API | ✅ 1:1, 1:many, partial; the entry it creates is posted directly, outside the approval gate |
| Connect a live bank feed | — | ⛔ every sync path instantiates the mock provider and generates random transactions; there is no live provider to configure |

## 5. VAT and sales tax

| You can | Where | Status |
|---|---|---|
| See VAT periods and 9-box returns | `POST /api/v1/vat/periods`, `…/returns` | ⚠️ API only (no VAT pane), and periods and returns are **account-global** — no `entity_id` — so a 9-box return sums every posted transaction in the date range, across companies |
| Use standard, flat-rate or cash accounting for VAT | The period's `scheme` | ⚠️ chosen per period at create; the company's stored `vat_scheme` is never read; `cash` recognises on the row's recorded date, not the payment date |
| Submit a return to HMRC under MTD | `POST /api/v1/mtd/submit/{vat_return_id}` | ⚠️ real submission code, but UK only: the **active** entity is checked and a non-GB one is refused 409 before any HMRC call; needs `HMRC_CLIENT_ID`, `HMRC_CLIENT_SECRET` and `HMRC_VRN`; the payload's `periodKey` is hardcoded `#001`; the "digital link" check is arithmetic only (box 3 = 1+2, box 5 = 3−4) |
| Audit a VAT return | `GET /api/v1/vat/returns/{id}/audit` | ⚠️ returns the manual adjustments only; contributing postings are shown when the return is calculated and are not stored |
| Read a VAT summary | `GET /api/v1/tax/vat-summary` | ✅ output tax by rate, input VAT from 2220, net payable — negative means repayable |
| Use the company's own VAT rates, not a UK-only list | Automatic in the chat | ✅ the company's registered country supplies the labels: **DE 19% / 7% / 0% / exempt**, **GB 20% / 5% / 0% / exempt**; the chat refuses a label outside that set rather than silently booking zero (a direct invoice `POST` validates the label's shape, not the country) |
| Book a VAT-inclusive purchase without doing the arithmetic | Chat box | ✅ "€2,500 including 19% VAT" goes into `gross_pence` and is split deterministically (Dr net + Dr 2220, Cr bank the stated gross; the 2220 leg only on a VAT book); a net figure uses `net_pence` |
| Know which tax account a sale credits | Automatic | ✅ **2210 Output VAT** on a VAT company, **2200 Sales Tax Payable** on a US one; a purchase's recoverable tax debits 2220 only where the tax system has one |
| Collect sales tax in several US states | Company → state registrations | ⚠️ six seeded states only (OH, CA, NY, TX, FL, WA) at blended default rates; any other state is refused, and the rate table must have been seeded first (see §6) |
| See what sales tax was collected, by state | `GET /api/v1/tax/sales-tax-return` | ✅ posted invoices only; credit notes net; a registered state with no sales shows a zero row; exempt sales share one "no jurisdiction" row |
| Settle a sales-tax return | `POST /api/v1/tax/sales-tax-return/remit` | ⚠️ drafts **DR 2200 / CR bank**; it never posts — you approve it like any entry; no US state e-filing |

## 6. Multi-jurisdiction, currency and FX

| You can | Where | Status |
|---|---|---|
| Add a company in GB, US, DE, FR, IE or NL | Add Company → Country | ✅ the country decides the legal types, framework, currency, tax system and fiscal-year default; a non-GB company must send legal type and framework (the form does), while GB falls back to `limited_company` / `uk-gaap` |
| Get a chart of accounts that matches the country | Automatic | ⚠️ resolved server-side from country + legal type + tax flag (11 charts) **when no template is named**; an explicit `template_name` is accepted if the file exists; a missing chart is a 422 before the company row |
| Record a foreign-currency document | `currency` + `exchange_rate` on transaction/invoice create | ✅ the rate is **required, never defaulted**; postings are translated to the base currency; same-currency requests need no rate |
| Settle a foreign invoice or bill and realise the difference | `POST /api/v1/invoices/{id}/settle`, `POST /api/v1/bills/{id}/settle` | ✅ the caller supplies the **base cash** actually moved; gain/loss posts to 4900/5900; one full settlement per document |
| Revalue open foreign AR/AP at a period end | `POST /api/v1/fx/revaluations`, `POST /api/v1/fx/bill-revaluations` | ✅ the caller supplies the closing rate; unrealised gain/loss posts to 4910/5910 with a day-one reversal; a settlement inside a revalued period is refused |
| Get report wording your framework uses | Financial Reports | ✅ uk-gaap Turnover / Cost of Sales / Net Profit; us-gaap Revenue / Cost of Revenue / Net Income; IFRS Revenue / Cost of Sales / Profit for the Period — labels only, the numbers are identical |
| Put the company on a cash basis | Add Company → Accounting basis | ✅ the P&L recognises settled cash (with the accrual column beside it); the balance sheet and aging answer **409**; the trial balance runs on both bases |
| Print the right seller identifiers | Invoice PDF | ⚠️ GB Company No + VAT, EU Registration No + VAT ID, each line only when the value exists; a US invoice prints EIN, and a "Sales tax permit" line only if the VAT-registered flag is on and a number sits in the VAT-number field — nothing captures a permit separately, so US invoices usually print EIN alone |
| Correct a seeded tax rate | `tax_jurisdictions` table | ⚠️ integer **basis points** (8.25% = 825); the 17 defaults are seeded **at API boot** (idempotent, never overwriting an edited row), so a fresh install starts with them; there is no rates screen, so a change is a database edit |
| Name the state on an invoice line | The line's jurisdiction picker, or `tax_state` on the API | ✅ one registration may be inferred; several require the line to name one, unless it states 0%; an unregistered state is refused listing the registered ones |

## 7. E-invoices and validation

| You can | Where | Status |
|---|---|---|
| Export an invoice as an EN 16931 e-invoice | `GET /api/v1/invoices/{id}/e-invoice?format=ubl\|cii&profile=en16931\|facturx` | ✅ UBL 2.1 and CII; the Factur-X profile requires BT-10 (buyer reference); only a sent, numbered invoice — approved-but-unsent is still `draft` and is refused |
| Validate before sending | `…?dry_run=true` | ✅ the Python rule report **and** the official report (XSD and the vendored, SHA-256-pinned CEN Schematron run with SaxonC). The official report is on demand: a normal export runs the Python rules only |
| Download a hybrid Factur-X PDF | `GET /api/v1/invoices/{id}/factur-x` | ✅ the invoice PDF with `factur-x.xml` embedded, plus `/AF`, `/UF` and the Factur-X XMP; archived content-addressed |
| Audit the PDF structure | `…/factur-x?dry_run=true` | ⚠️ structure checks and `conformance: unverified`; the XMP itself declares PDF/A-3B, and veraPDF is optional via `VERAPDF_BIN` |
| Import a supplier's UBL/CII as a draft bill | `POST /api/v1/invoices/import-e-invoice` | ✅ the expense account and (for a foreign bill) the rate are the caller's; duplicate and arithmetic refusals by name |
| Know what the validator enforces | `docs/loop/f64/CONTRACT-F64-2d.md` | ✅ XSD + EN 16931 Schematron, BR-CL-14 ISO country normalisation, CII/UBL syntax rules |

## 8. Reports

| You can | Where | Status |
|---|---|---|
| Profit & Loss, Balance Sheet, Trial Balance | Financial Reports pane | ✅ accrual companies; a cash-basis company's P&L is computed from settled cash, its balance sheet is refused with 409, and its trial balance still runs |
| Aged receivables / payables | Financial Reports pane | ✅ accrual companies; 409 on a cash basis |
| Report labels that match your framework | Automatic | ✅ Turnover / Revenue, Cost of Sales / Cost of Revenue, Net Profit / Net Income / Profit for the Period; the numbers do not change |
| Cash flow and funds statement | Financial Reports pane | ⚠️ from the Formance mirror and accrual only; a cash-basis company is not refused and gets the accrual view |
| Chart of accounts with balances | Financial Reports pane | ✅ |
| Cross-check a report against the ledger engine | The badge on each report | ⚠️ P&L, balance sheet and trial balance only; cash flow/funds say "no Postgres equivalent", and aging reconciles by construction |
| Download a report as CSV, HTML or PDF | — | ⛔ no manual export: `POST /api/v1/reports/run` always returns JSON and only echoes the format label. The formats exist for scheduled email attachments, and the PDF is a single-page text dump |
| Collapse a pane when the screen is shared | The collapse button in the pane header | ⚠️ books, contacts, invoices and reports; the chat and Entry preview panes do not collapse |

## 9. The company, users and control

| You can | Where | Status |
|---|---|---|
| Keep several companies separate | Entity switcher | ⚠️ each company has its own chart, country, framework, currency, books **and chat transcript**, but separation is **not** enforced at the API: `GET /transactions` and `GET /bank/accounts` take no entity filter and return every company's rows, and VAT periods/returns are account-global |
| Choose a currency per company | Add Company | ✅ defaulted from the country; a currency that does not belong to the jurisdiction is refused |
| Cash vs accrual accounting | Add Company → Accounting basis | ✅ stored on the company; the report consequences are in §6 |
| Give people logins with different roles | `POST /api/v1/auth/register`; the UI only lists users | ⚠️ the first user becomes owner, later registrations need an owner/admin token, and the UI cannot create, invite or re-role anyone. Roles gate user management (owner/admin; deactivation owner-only), company edit/delete/setup (owner/admin), the approval list and settings (owner/admin) and contact merge (owner/admin) — nothing else checks a role, so a viewer can still post transactions |
| Require approval above a threshold | Approval settings | ⚠️ below 50,000 minor units (the default; dual approval can lower it) no request exists; at or above it the default is one level, capped by how many independent approvers exist. Dual approval can add tiers, but never more decisions than the book can produce. A book explicitly declared **single-signer** (the sandbox trial, `SANDBOX_MODE=1`) records the requester's own decision as `self_authorised` — one signer, never an automated zero-signer approval. The threshold is account-wide, not per company |
| See what changed and who did it | `GET /api/v1/transactions/{id}/audit` | ⚠️ a three-event timeline (created, posted, reversed); no actor attribution, and the UI never calls it |
| Prove the conversation behind a draft | `GET /api/v1/orchestrator/sessions/{session_id}` | ✅ the exact user turn, the structured assistant response, the entity/user and the draft id, with a per-session SHA-256 chain; `verified` says whether the record is intact, including after a draft is rejected |
| Drive the same books from an MCP agent | The gateway's 44 tools | ⚠️ every tool runs the chat's own `ToolExecutor` (`POST /api/v1/tools/execute`), so the schema is the contract and a refusal comes back with its reason (`isError`). The gaps are deliberate: no tool for company creation/switching, document upload, approvals, sales-tax returns, FX settlement/revaluation, e-invoices, or user management |

## 10. Getting help — and getting it fixed

| You can | Where | Status |
|---|---|---|
| Report a bug without leaving the app, with the console attached | The bug button in the topbar | ✅ captures notes, console lines, failed requests, the app version, the chat session id and a screenshot |
| Know your report is safe to send | Automatic | ⚠️ the notes are redacted before storage; the console/request context is redacted when the public issue is built, and the screenshot is stored as captured (no metadata stripping) |
| Know a report cannot be weaponised | Automatic | ✅ every report is triaged before publication (a deterministic pre-screen plus JEV); a suspicious one is **quarantined** and published nowhere |
| Have the bug fixed for you | A worker on the host | ⚠️ it picks up an `auto-fix` issue on the host's 30-minute timer, fixes it in its own clone and opens a pull request; it **asks the fixing agent** to run both suites and expects them as PR checks — the worker itself does not run or verify them |
| Stay in control of what ships | GitHub | ✅ the worker never merges and never pushes to `main`; a person reviews the PR |

---

## 11. Feature boundaries (deliberate)

These are not gaps waiting on a bug fix; each is a line we drew.

| Not built | Why, and where the line sits |
|---|---|
| Payroll | no payroll model, tax tables or filings; uploading a payslip only asks the model to read one draft entry out of it |
| Payment initiation | nothing pays a supplier or collects by card; `settle` and `remit` record the cash movement you state, no more |
| Live bank feeds | `open_banking_service.py` always returns `MockOpenBankingProvider` random data — there is no live provider path to configure |
| Inventory | no item, stock-movement or COGS models; purchases are expenses |
| Quotes and purchase orders | no tables or routes; only invoices and bills exist |
| Peppol / national e-invoice transmission | the export is EN 16931, deliberately not a Peppol BIS document; there is no access point and no send |
| Qualified e-signatures | invoices are unsigned PDFs; no signing provider is integrated |
| A VAT UI | VAT periods, returns and adjustments are API/chat only; the Financial Reports pane has no VAT report |
| Multi-tenant hosting | no account or tenant column — one deployment holds one account's rows, and companies are rows, not tenants |
| Exemption certificates | an exempt sale is a stated 0% line; no certificate is stored, checked or expired |
| Economic-nexus thresholds | the return shows tax per state for a period, but nothing compares sales with a state's nexus threshold; you pick the states to register by hand |
| Per-user audit attribution | transactions, invoices and contacts carry no `created_by`; the transaction audit is created/posted/reversed only |
| Automated tax-rate feeds | rates are the 17 defined defaults, seeded at API boot and edited in the table; nothing fetches or updates a rate |
| HMRC filing beyond UK MTD VAT | `POST /api/v1/mtd/submit` is the only filing route; no ITSA, Corporation Tax or CIS |
| US or EU filing | the sales-tax return is a calculation and a draft remittance; no state e-filing, no EU/VIES return |
| Data export and erasure tooling | no data-subject export or delete endpoint; documents and journals have no deletion path |
| Emailing an invoice to the customer | `Send` archives and marks it sent; delivery is the hosted product's job (`backlog/002`) |
| A customer-facing invoice link | `PATCH /api/v1/invoices/{id}/viewed` exists, but nothing a customer can click calls it |
| FX rate feeds or automatic conversion | every rate is the caller's explicit fact (§6); nothing quotes or applies one for you |
| Per-country EU charts | one `eu_generic_ifrs` chart covers DE, FR, IE and NL |

---

## Where to read more

- [`README.md`](README.md) — architecture, the honest status table, and the limits of what is enforced.
- [`USER_MANUAL.md`](USER_MANUAL.md) — step-by-step operator instructions.
- [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md) — the review that decided these statuses.
- [`docs/contracts/`](docs/contracts/) — one file per feature, with the tests that prove it.
