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

> This is a **self-hosted, single-company-first** bookkeeping system for UK
> sole traders and limited companies. It is functional but not yet
> production-certified — read [`README.md`](README.md#project-status-2026-11-29)
> before putting real books in it.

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
| Create a draft invoice with lines in pounds and a VAT rate per line | Invoices pane → `+ New` | ✅ |
| Correct a draft in place (customer, dates, lines, accounts, notes) | Click the draft — it opens editable | ✅ until a journal exists; then it is read-only and says why |
| See the number approval *would* issue | The draft's card | ✅ labelled as taken at approval — another draft approved first would take it |
| Preview the double entry, then approve it | Entry preview → Approve | ✅ approval assigns `INV-YYYY-NNNN` and posts the DR/CR |
| Find an invoice without scrolling a growing list | `Issued` filter above the list | ✅ this month / 30 / 90 days / year / all / custom |
| Get the invoice as a PDF, with your company's real details | Card → Download PDF | ✅ seller identity comes from Company settings; a missing one is refused rather than printed wrong |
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
| See VAT periods and 9-box returns | VAT section / reports | ✅ boxes derive from the ledger (2210/2220 + Revenue/Expense) |
| Use standard, flat-rate or cash accounting | VAT settings | ✅ |
| Prepare an MTD submission payload | VAT → MTD | ⚠️ payload and connection scaffolding exist; **nothing has been filed with HMRC** |
| Reconcile a VAT return to the ledger | Reports | ✅ via the Postgres cross-check |

## 6. Reports

| You can | Where | Status |
|---|---|---|
| Profit & Loss, Balance Sheet, Trial Balance | Financial Reports pane | ✅ |
| Aged receivables / payables | Financial Reports pane | ✅ |
| Cash flow and funds statement | Financial Reports pane | ✅ |
| Chart of accounts with balances | Financial Reports pane | ✅ |
| Cross-check every report against the ledger engine | Footer of each report | ✅ "Postgres agrees / disagrees" |
| Export | API | ✅ JSON, CSV, HTML, PDF |
| Collapse a report pane when the screen is shared | ▾ in the pane header | ✅ every pane does this; the choice is remembered |

## 7. The company, users and control

| You can | Where | Status |
|---|---|---|
| Keep several companies separate | Entity switcher | ✅ each has its own chart of accounts and books — **each in GBP, with a UK chart** |
| Set up a US or EU company | Add Company | ⛔ **not built**: the form offers UK legal types and `uk-*` charts only, and `us-gaap` is rejected by the database. Gap analysis and plan: [`docs/reviews/multi-jurisdiction-gap-2026-11-29.md`](docs/reviews/multi-jurisdiction-gap-2026-11-29.md) |
| Choose a currency per company | Add Company | ⚠️ the column exists (`entities.currency`), but the form never sets it and every amount is displayed and mirrored as GBP |
| Cash vs accrual accounting | — | ⛔ not built (the `cash` option on an entity is a *VAT scheme*, not an accounting basis) |
| Give people logins with different roles | Company → users | ✅ owner / admin / accountant / bookkeeper / viewer |
| Require approval above a threshold | Approval settings | ✅ £500 default; a one-person book records a self-authorised decision instead of stranding the entry |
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
| Emailing an invoice to the customer | `Send` archives and marks it sent; delivery is the hosted product's job (see `backlog/002`) |
| A customer-facing invoice link | the `viewed_at` column is written by an endpoint nothing links to |
| Payment links / taking card payments | not started |
| Filing VAT with HMRC | the MTD payload exists; submission does not |
| A live bank feed | provider abstraction only |
| Multi-tenant hosting | the deployment serves one account; the store is per-account |
| Banking-grade backups, SSO, audit export | this is self-hosted software, not a service |

---

## Where to read more

- [`README.md`](README.md) — architecture, the honest status table, and the limits of what is enforced.
- [`USER_MANUAL.md`](USER_MANUAL.md) — step-by-step operator instructions.
- [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md) — the review that decided these statuses.
- [`docs/contracts/`](docs/contracts/) — one file per feature, with the tests that prove it.
