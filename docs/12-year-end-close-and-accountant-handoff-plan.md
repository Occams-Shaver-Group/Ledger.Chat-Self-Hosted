# Year-end close and accountant handoff — build plan

**Status:** proposed; amended 2026-12-17 (owner decisions recorded); no implementation started; XPM push paused.
**Base:** self-hosted Ledger.Chat `main` `ee5a27a`, alembic `061`; amended on `9e6b8ea`.
**Date:** 2026-12-10 (amended 2026-12-17).
**Owner:** John Pellew.

## 1. Recommendation

Build the **year-end close + accounts pack** now as the sole active scope. This is
entirely inside Ledger.Chat: close the fiscal year, lock it, and produce an
immutable accountant pack (XLSX working papers plus PDF, CSV, ZIP and manifest).
It has no external approval dependency.

The **Xero Practice Manager (XPM) push** is **PAUSED / deferred**: do not build it
while approval is pending. Xero app-partner approval is uncertain because
Ledger.Chat is a potential Xero competitor. The accounts pack download (ZIP plus
individual files, XLSX and CSV + PDF, download-only) is a complete accountant
handoff without XPM. Registering as an app partner may be
pursued as an optional background step, but it is not a build dependency or a
commitment.

The pack is an **accountant handoff pack**, not statutory accounts. It gives the
accountant the ledger, the statements, the evidence and the closing entry needed to
prepare the statutory accounts. The product must not call it "statutory accounts" or
claim Companies House filing.

## 2. What the current code already gives us

| Capability | Current state | Evidence |
|---|---|---|
| Fiscal year start | `entities.fiscal_year_start` as `MM-DD`, default UK `04-06` for every legal type; no filing-period concept and no accounting reference date field | `api/src/models/entity.py:71` |
| P&L, balance sheet, trial balance | Computed from posted journals; JSON, CSV, HTML and PDF | `api/src/services/report_service.py:449`, `api/src/services/report_render.py:46-60`, `api/src/routes/reports.py:152-246` |
| Aged AR/AP | Detail reports with drill-down | `api/src/routes/formance_reports.py:385-560` |
| Retained earnings | A synthetic "Retained earnings brought forward" line in the balance sheet; no closing entry | `api/src/services/report_service.py:327-333` |
| Posting choke point | Every posting path funnels through `TransactionService.post_transaction` | 14 service call sites; `api/src/services/transaction_service.py:726-839` |
| Journal listing | Paginated list with date/status/contact filters; no GL export | `api/src/routes/transactions.py:241-281` |
| Period concept | VAT periods only (`open`/`closed`); no accounting period lock and no filing-period record | `api/src/models/vat.py:30-128` |
| Scheduled reports | Daily/weekly/monthly/quarterly, email + attachment | `api/src/models/report.py:105-207`, `api/src/scheduler/mailer.py` |
| Document storage | Content-addressed bytes in Postgres; OCR-oriented | `api/src/services/document_service.py:255-330` |
| Xero / XPM outbound | **None.** No Xero client, OAuth connection, XPM client or document upload. XPM push is paused/deferred (§4.6) | `rg` over `api/src`, `chat-ui`, `gateway` found no outbound Xero/XPM code |
| Migration engine | Xero as a **source** only; not relevant to this outbound feature | `api/src/services/migration_batch_service.py` |

## 3. The gaps this feature must close

1. No fiscal-year record, no close state machine and no closing journal.
2. No accounting period lock: a backdated journal can still post into a prior year.
3. No retained-earnings account setting; the balance sheet line is synthetic.
4. No general-ledger or journal CSV export for an accountant.
5. No immutable "accounts pack" with a manifest and hashes.
6. Fiscal-year default is legal-type blind (`04-06` for every entity); no
   accounting reference date, no filing-period record and no filing-period accounts
   set (UK tax year 6 Apr–5 Apr or a company's CT accounting period).
7. No UI for year end, period/filing-period setup and pack download.
8. Deferred with the paused XPM push (§4.6): no Xero OAuth connection, token
   storage/refresh or XPM client mapping.
9. Deferred with the paused XPM push (§4.6): no XPM job or document upload or
   retry-safe external side effects.

## 4. Design

### 4.1 Data model (alembic revisions `062`–`063`)

Active tables for the accounts pack:

**`fiscal_year_closes`**

| Column | Purpose |
|---|---|
| `id` | UUID |
| `entity_id` | FK to `entities`, required |
| `fiscal_year_start` / `fiscal_year_end` | Derived from `entities.fiscal_year_start`; inclusive dates, named "year ending YYYY-MM-DD" |
| `status` | `open` → `review` → `closing` → `closed` → `reopened` |
| `retained_earnings_account_id` | Resolved Equity account, never guessed at close time |
| `net_profit_minor` | Signed P&L result closed to retained earnings |
| `closing_journal_id` | FK to `transactions`, nullable until posted; that close attempt's closing journal |
| `reversal_journal_id` | FK to `transactions`, nullable; the reversal posted on reopen, linking both journals |
| `pack_version` | Integer, starts at 1; next version on each re-close for the same entity/year |
| `pack_superseded_at` | Nullable timestamp; set on reopen when that pack is superseded (never rewritten) |
| `closed_at`, `closed_by` | Audit |
| `reopened_at`, `reopened_by`, `reopen_reason` | Audit |
| `pack_manifest` | JSONB: pack version, file names, sizes, SHA-256, generator version, filing-period snapshot |
| `approval_request_id` | FK to `approval_requests`, nullable; links the close/reopen approval decision (§4.3) |
| `created_at`, `updated_at` | Audit |

A partial unique index on `(entity_id, fiscal_year_end)` where `status <> 'reopened'`
replaces the original unconditional unique constraint: a second active close for the
same year is refused, while a reopened row is kept as history so a re-close can
insert a new close row with the next `pack_version` (and a fresh idempotency key,
§4.3).

**`period_locks`**

| Column | Purpose |
|---|---|
| `entity_id` | One row per entity |
| `locked_through` | Latest closed fiscal-year end |
| `close_id` | The close that owns the lock |
| `updated_at` | Audit |

The lock is a row read at posting time, not a cached Python global.

**`year_end_pack_files`** (or a JSONB file list plus object storage)

| Column | Purpose |
|---|---|
| `close_id` | FK |
| `filename`, `content_type`, `bytes`, `sha256` | Identity and integrity |
| `content` or `object_key` | Bytes; keep the current Postgres pattern for small packs and move to MinIO when the pack grows |

**`filing_periods`**

| Column | Purpose |
|---|---|
| `id` | UUID |
| `entity_id` | FK to `entities`, required |
| `regime` | `uk_ct` (Corporation Tax accounting period), `uk_income_tax` (6 Apr–5 Apr tax year), or a jurisdiction/custom regime key |
| `start_date` / `end_date` | Inclusive filing-period dates |
| `label` | Human label, e.g. "Tax year 2026/27 (2026-04-06 to 2027-04-05)" or "CT accounting period 2025-04-01 to 2026-03-31" |
| `statutory_reference` | Optional HMRC/Companies House/ARD reference |
| `created_at`, `updated_at` | Audit |

Validation and ownership: a `uk_ct` filing period cannot exceed 12 months; a
`uk_income_tax` period is 6 Apr – 5 Apr; owner/admin may create or edit filing
periods (subject to those checks), and a closed pack snapshots the filing period in
its manifest rather than rewriting history. Add `entities.accounting_reference_date`
(nullable date, the company's ARD) so a UK limited company's CT accounting period
can derive from it (the existing `entities.legal_type` is validated by the
jurisdiction profile; default 1 Apr – 31 Mar when no ARD is stored).

**`year_end_audit_events`** (revision `063`)

| Column | Purpose |
|---|---|
| `id` | UUID |
| `close_id` | FK to `fiscal_year_closes` (`SET NULL`), nullable; the close the action belongs to |
| `entity_id` | FK to `entities` (`RESTRICT`), required |
| `actor_id` | FK to `users` (`SET NULL`), nullable |
| `action` | `close`, `reopen` or `pack_generated` (check constraint) |
| `period_start` / `period_end` | Fiscal-year dates, nullable |
| `pack_version` / `pack_hash` | Pack version and SHA-256 hex of the pack zip (or manifest), nullable |
| `reason` | Reopen reason, nullable |
| `details` | JSONB: closing/reversal journal id, net profit, manifest pack version |
| `created_at` | Audit |

Audit rows for `close` and `pack_generated` are written in the same transaction as
the close; `reopen` is written in the same transaction as the reopen, so a failed
action leaves no audit row.

**Deferred (not built while XPM is paused):** `integration_connections`,
`entity_xpm_links` and the `xpm_job_id` / `xpm_status` columns on
`fiscal_year_closes` are not part of revision `062`. Their retained design is in the
deferred XPM section (§4.6).

### 4.2 Period model — accounting years, legal-type rules and filing periods

Two distinct periods must be kept apart (owner direction, 2026-12-17):

1. **Accounting year** — `entities.fiscal_year_start` (`MM-DD`), any 12-month window
   chosen by the owner (e.g. `01-01` → 1 Jan–31 Dec). This is the ledger close and
   period-lock year; each close is named by its year ending.
2. **Filing period** — the statutory/tax period for which a set of accounts must be
   produced (`filing_periods`). A filing period is required even when the platform
   accounting year is set to an alternate date (e.g. accounting year 1 Jan–31 Dec
   with a UK tax-year or CT accounting filing period).

**Legal-type defaults (never hardcode one default for every entity):**

- **Sole trader / partnership** (UK): tax year 6 Apr – 5 Apr; the current 2026/27
  tax year is 2026-04-06 to 2027-04-05. Default accounting-year start `04-06` and
  default filing period = the tax year.
- **Limited company** (UK): Corporation Tax accounting period — a 12-month window
  ending on the company's accounting reference date (ARD); it cannot exceed 12
  months for CT. Default the accounting year to the CT accounting period (commonly
  1 Apr – 31 Mar when no ARD is stored); store `entities.accounting_reference_date`
  so the period can derive from the ARD. Where an accounting period crosses
  31 March, apportion profits across Corporation Tax financial years (1 Apr – 31
  Mar) in the filing-period accounts.
- **Any entity:** the owner can set the accounting year to any 12-month period
  (e.g. 1 Jan–31 Dec) and define/choose the filing period; a UK CT accounting
  period cannot exceed 12 months. Unknown or unsupported legal types require an
  explicit choice — never guess.
- UK period rules apply to UK-jurisdiction entities; other jurisdictions follow
  their own profile where defined and otherwise require explicit period entry.

**Naming and alignment:**

- UK `04-06`: year ending 2027-04-05 = 2026-04-06 to 2027-04-05; year ending
  2026-04-05 = 2025-04-06 to 2026-04-05.
- Calendar `01-01`: year ending 2026-12-31 = 2026-01-01 to 2026-12-31.
- A 29 February start uses the last valid day in non-leap years.
- The UI lets the owner choose the accounting year; the API refuses a year not
  aligned to the entity's configured start.
- Do not use ambiguous "FY YYYY" labelling; use "year ending YYYY-MM-DD".
- A filing period identical to the accounting year reuses the close statements;
  when different, the pack must still include a filing-period accounts set (§4.5).

**Fiscal-year start immutability:** refuse changing `entities.fiscal_year_start`
while any `fiscal_year_closes` row exists for the entity. Reports derive their
windows from the current entity field, so a change would reclassify existing history
and invalidate closed packs. (The alternative — deriving report windows from stored
closes — is not chosen.)

### 4.3 Close flow

```
open → review → closing → closed
                    │
                    └── failure: back to review, no lock, no partial close
closed → reopened (owner/admin + reason)   [terminal row; pack superseded, journal reversed]
re-close → new close row for the same year (next pack_version) → review → closing → closed
```

**Review checks (warnings unless marked blocking):**

- Draft journals dated inside the year (blocking: post or move them).
- Unposted invoices/bills dated inside the year (warning).
- Open reconciliation sessions (warning).
- VAT periods overlapping the year not closed (warning; VAT is separate).
- A migration batch in progress (blocking).
- Prior fiscal year not closed (blocking; close in order).
- Retained earnings account missing or ambiguous (blocking).
- No valid filing period defined for the entity's legal type (blocking; define the
  UK tax year or CT accounting period first; `uk_ct` period over 12 months is
  refused).
- FX revaluation not run where the entity has foreign balances (warning).
- Bank accounts not reconciled to their statement at year end (warning).

**Approval (owner decision 2026-12-17):** close and reopen use the existing
`ApprovalSettings` / `ApprovalService` policy rather than a bespoke rule. When dual
approval is enabled and a second independent active owner/admin exists, the
close/reopen requires a second distinct owner/admin approval; when only one
owner/admin exists (no independent approver), a single owner/admin decision is
sufficient and is recorded honestly with `solo_approver` (the existing
`ApprovalService` path — never a faked second signature). One user cannot satisfy two
levels. Store the approval request on `fiscal_year_closes.approval_request_id`.

**Closing journal:**

- Date: `fiscal_year_end`.
- Scope: every account with `category in ("Revenue", "Expense")`, including
  `type="DirectCost"`. For each, compute the signed net balance (debit minus credit)
  of posted postings up to `fiscal_year_end`, and post the exact opposite of that
  signed balance to the same account: credit a debit balance, debit a credit
  balance, regardless of the account's normal side. This zeroes contra balances too
  (e.g. a revenue account with a debit balance or an expense account with a credit
  balance).
- Post the balancing net to the retained earnings Equity account. The retained
  earnings posting equals `net_profit_minor` (credit for a profit, debit for a loss),
  and the journal must balance.
- One balanced journal; description `Year-end close <start> to <end>`.
- Idempotency key: **not** derived from `entity_id + fiscal_year_end` —
  `transactions.idempotency_key` has a table-wide unique index
  (`ix_transactions_idempotency_key`, `api/src/models/transaction.py:183`), so a
  re-close after reopen would collide with the reversed original. Derive it with
  uuid5 from a fixed namespace and the close row id:
  `uuid5(CLOSE_NAMESPACE, str(close.id))`. A reopened close row is terminal and a
  re-close inserts a new close row (§4.1), so the key is fresh per close attempt
  while a retry of the same close is idempotent.
- The journal is posted through `TransactionService.post_transaction` with a
  privileged `close_id` argument that permits exactly that one journal through the
  period lock. It is not a general "bypass" flag.
- If every P&L account is already zero, record a zero close with no journal.

**After posting:**

1. Recompute the trial balance and assert P&L accounts are zero at year end.
2. Assert the balance sheet still balances and retained earnings moved by
   `net_profit_minor`.
3. Write `period_locks.locked_through = fiscal_year_end`.
4. Build the pack and store its manifest (including `pack_version`).
5. Set status `closed`.

The balance sheet already adds synthetic "retained earnings brought forward" and
"current period profit" lines (`report_service.py:1011-1042`). Once the closing
journal zeroes the P&L accounts, those synthetic amounts become zero and the real
Retained Earnings account carries the balance. Tests must prove there is no double
count before and after the close; if a zero synthetic row is visually confusing,
hide zero synthetic rows rather than changing the arithmetic.

**Reopen:**

- Owner/admin only, with a reason; subject to the same approval policy as close
  (§4.3 Approval — second distinct owner/admin when dual approval is on and a
  second exists, otherwise solo owner/admin recorded honestly).
- Only the latest closed fiscal year may be reopened: refuse if any later fiscal
  year is closed for the entity. Otherwise restoring the lock would silently unlock
  later closed years.
- Reverse the closing journal at `fiscal_year_end` (not today) through an explicit
  privileged path authorised by the close row: exactly `closing_journal_id` of a
  close transitioning `closed` → `reopened`, in the same transaction. This is not a
  boolean flag and not merely an unlocked date. Note the original closing journal
  becomes status `reversed`; both journals are retained and linked (store the
  reversal in `reversal_journal_id`; the reversal references the original, and the
  close row holds both ids).
- Restore the previous lock (`locked_through` becomes the prior closed year's end,
  or NULL; the owning `close_id` follows that close or is cleared), set status
  `reopened`, and mark the existing pack superseded (`pack_superseded_at`, never
  rewritten), all in one transaction under the advisory lock.
- A re-close creates a new close row/version, a new closing journal and a new pack
  version; the old pack stays immutable but labelled superseded.

**Concurrency:** close and reopen take a transaction-scoped advisory lock keyed by
`entity_id + fiscal_year_end` (the same `pg_advisory_xact_lock` pattern as the JE
reference allocator at `transaction_service.py:377-407`), re-read the close row,
post the closing journal with `commit=False`, write the close/lock and commit once.
This stops a concurrent poster from slipping a journal in between the close
calculation and the lock. Use a distinct key namespace from `JE_REFERENCE_LOCK_KEY`
(`7_431_000_002`, `api/src/services/transaction_service.py:39`) and from the invoice
allocator (`INVOICE_REFERENCE_LOCK_KEY = 7_431_100_000`,
`api/src/services/invoice_service.py:70`): for example
`YEAR_END_LOCK_KEY_BASE = 7_431_200_000` plus
`int.from_bytes(sha256(f"{entity_id}:{fiscal_year_end.isoformat()}").digest()[:4], "big") % 1_000_000_000`,
giving the disjoint range 7_431_200_000–8_431_199_999. As with the existing keys,
the base must never change once deployed.

### 4.4 Period lock

Add a central `PeriodLockService.assert_open(db, entity_id, effective_date)` and call
it from:

- `TransactionService.post_transaction` (every current posting call site);
- `TransactionService.reverse_transaction` (it inserts a posted reversal directly at
  `transaction_service.py:1232`, so it does not pass through `post_transaction`);
- any future direct `status="posted"` writer.

**NULL `effective_date` rule:** call `assert_open` with
`transaction.effective_date or date.today()`, matching `post_transaction`'s existing
fallback (`effective = transaction.effective_date or date.today()`,
`transaction_service.py:808`). `effective_date` is nullable and the fallback is
evaluated, not persisted; the lock check must use the same effective date as the
posting path.

The closing journal passes `close_id`; the service verifies that the transaction id is
the `closing_journal_id` on a `closing` close for the same entity and date. A caller
cannot obtain the bypass by sending a boolean. `reverse_transaction` keeps its
refusal for locked dates and permits only the close-authorised reversal path from
§4.3 (a close transitioning `closed` → `reopened`, reversing exactly its
`closing_journal_id`, authorised by the close row).

The error is `409 {"type":"period_closed","message":...,"locked_through":...}`. The
UI must say "This year is closed; reopen it to post a correction", not "invalid
transaction".

Add a database trigger as defence in depth if the team wants a second fence; the
service check is the primary, testable one.

### 4.5 Accounts pack

Generated once per close version, on close, and immutable thereafter. On reopen the
existing pack remains immutable but is labelled **superseded** (`pack_superseded_at`
on the close row, reflected in API, UI and manifest metadata); a re-close builds a
new pack version. Never overwrite a pack.

Delivery is **download-only** (owner decision 2026-12-17): the ZIP plus individual
files via the API and UI. No email-pack button and no email delivery in the active
scope; XPM email fallback remains deferred (§4.6).

```
<entity>-<fy-end>/
  00-README.txt
  01-trial-balance.csv
  02-profit-and-loss.pdf
  03-balance-sheet.pdf
  04-general-ledger.csv
  05-journal-entries.csv
  06-chart-of-accounts.csv
  07-contacts.csv
  08-aged-receivables.pdf
  09-aged-payables.pdf
  10-bank-reconciliation.csv
  11-tax-summary.csv
  12-fixed-assets.csv          (if supplied)
  13-scheduled-postings.csv    (if supplied)
  14-dimensions.csv            (if supplied)
  15-stock-valuation.csv       (if supplied)
  16-closing-journal.pdf
  17-working-papers.xlsx
  18-filing-period-accounts.pdf  (when filing period differs from the accounting year)
  manifest.json
  accounts-pack.zip
```

- Use the existing `render_report_pdf` / `render_report_csv` for P&L, balance sheet
  and trial balance; they already work from one computed payload.
- Build the XLSX working papers with `openpyxl` from the same computed payloads
  (tabs: Trial Balance, P&L, Balance Sheet, General Ledger, Journals, Chart of
  Accounts, Contacts, Aged Receivables, Aged Payables, Bank Reconciliation, Tax
  Summary, Closing Journal, Filing Period Accounts). Both XLSX working papers and
  CSV + PDF are in the first pack (owner decision 2026-12-17); the XLSX totals must
  tie to the CSV/PDF payloads. Add `openpyxl` to the API dependencies.
- Add a `GeneralLedgerExportService` for GL and journal CSVs. It must query posted
  transactions and their postings, ordered by date/reference, with the account code,
  account name, description, debit, credit and running balance.
- **Filing-period accounts set (owner rule 2026-12-17):** the pack must produce a
  set of accounts for the filing period even when the accounting year differs from
  it. If the filing period equals the accounting year, record that in README and
  manifest and reuse the close statements. If different, add
  `18-filing-period-accounts.pdf` and the `Filing Period Accounts` workbook tab
  (trial balance, P&L, balance sheet for the filing window), with the filing-period
  regime, label, start/end and status in the manifest.
- Filing-period P&L excludes closing-journal and reopen-reversal postings (close
  artifacts) so the result reflects activity for the filing window; it must tie to
  the underlying posted ledger.
- Where a UK CT accounting period crosses 31 March, show the profit split across
  Corporation Tax financial years (1 Apr – 31 Mar). The pack does not compute tax
  and is not a tax return.
- If a filing window extends into an accounting year that is not closed (or beyond
  available data), mark the filing-period accounts **provisional** and list the
  unclosed/missing periods; never invent data.
- The closing journal is included as a PDF and as a journal row; the accountant must
  see it.
- `manifest.json` records the close id, entity, period ("year ending YYYY-MM-DD"),
  pack version, superseded flag, generated-at, file sizes, SHA-256, source revision,
  the filing-period snapshot (regime, label, start/end, equal to accounting year,
  final/provisional) and a warning that the pack is not statutory accounts.
- Include the prior-year comparative trial balance and balance sheet whenever a
  prior close exists (owner decision 2026-12-17: yes, include if a prior year
  exists). If no prior close exists, say so; do not invent comparatives.
- Do not include secrets, session tokens, internal IDs that are not useful to the
  accountant, or the LLM configuration.

### 4.6 Xero Practice Manager push — DEFERRED / PAUSED (not built)

**Status: PAUSED / deferred.** Do not build XPM while Xero app-partner approval is
pending. Xero app-partner approval may not be granted because Ledger.Chat is a
potential Xero competitor. No XPM code, tables, routes, scopes, UI or tests are in the
active build; migration `062` does not create XPM tables. The accounts pack download
(§4.5) is the accountant handoff while approval is sought. App-partner registration
may be pursued as an optional background step, but it is not a build dependency or a
commitment. This section retains the verified XPM design and the deferred material
moved out of the active sections so the work can be revived if approval ever arrives.

**What XPM is:** practice management (clients, jobs, tasks, time, billing, documents).
It is not the client's ledger and it is not a statutory accounts engine. A push means
"create the year-end job and file the pack", not "post the ledger into Xero".

**API facts verified on 2026-12-10:**

- Base URL: `https://api.xero.com/practicemanager/3.1/`.
- OAuth 2.0, Xero identity; Practice Manager scopes. Least privilege:
  `practicemanager.client`, `practicemanager.job`, plus `offline_access`.
- Practice Manager scopes require Xero app-partner registration and a security
  self-assessment before the scopes are available. This is an external lead-time
  item; start it before writing the client.
- Clients: `GET client.api/search?query=`, `GET client.api/get/{uuid}`,
  `POST client.api/add`.
- Jobs: `POST job.api/add` with `name`, `description`, `clientUuid`, `startDate`,
  `dueDate`, optional `templateUuid`; `POST job.api/task` to add tasks.
- Documents: `POST client.api/document` or `POST job.api/document` with `clientUuid`
  or `job`, `title`, `text`, `folder`, `fileName`, and base64 `content`;
  `GET client.api/documents/{uuid}` / `GET job.api/documents/{jobNumber}` to list.
- No idempotency key is documented. Retries must reconcile by listing documents and
  matching title/file name; store the remote result locally.
- No document size limit is stated in the public page. Enforce a conservative
  per-file cap (start at 8 MiB), split the pack into individual files, and upload the
  ZIP only if it fits. Log a clear refusal rather than truncating.
- XPM returns XML or JSON; use JSON.

**Connection flow:**

1. Owner/admin clicks "Connect Xero Practice Manager".
2. API creates a state + PKCE verifier, redirects to Xero identity with the least
   scopes.
3. Callback validates state, exchanges the code, discovers the XPM tenant, stores the
   encrypted tokens.
4. UI shows the practice name and connection status.
5. Disconnect/revoke: `DELETE /api/v1/integrations/xpm/connection` revokes at Xero
   where supported, clears the encrypted tokens, marks the connection `revoked` and
   writes an audit row.

**Mapping flow:**

1. Search XPM by the entity name and company number.
2. Show candidates with name, client code and status.
3. The owner confirms the client; never auto-link on a fuzzy name.
4. If no client exists, offer "Create client in XPM" as a separate, explicit action
   with the fields that will be sent.
5. Store the client UUID on `entity_xpm_links`.
6. Unlink: `DELETE /api/v1/entities/{id}/xpm-link` removes the mapping and writes an
   audit row.

**Push flow:**

1. **Dry run** returns: client match, job name, files, total bytes, and any existing
   job/document that would be reused.
2. On confirm, create or reuse a job named
   `Year-end <start> to <end> — <entity>` with type/template if configured.
3. Upload each pack file as a job document in folder `Year end <fy-end>`, title
   prefixed with the period.
4. Upload `manifest.json` last.
5. Record `xpm_job_id`, each document result and the remote URLs.
6. A retry lists the job's documents first and skips files whose title/file name
   already exists; it does not create a second job.
7. If XPM returns 401, mark the connection expired and ask the owner to reconnect.
   If 429/5xx, back off and resume; do not lose the local pack.

**Fallback:** the existing scheduler mailer can email the pack to the accountant if
XPM is unavailable. This is a fallback, not a substitute for the integration, and
must not be described as an XPM push. (The active pack is download-only per the 2026-12-17
decision.)

**Deferred data model (not built; retained for revival):**

**`integration_connections`**

| Column | Purpose |
|---|---|
| `provider` | `xpm` |
| `tenant_id` | XPM practice/tenant identifier from the OAuth connection |
| `access_token_encrypted`, `refresh_token_encrypted` | Fernet-encrypted at rest |
| `expires_at`, `scopes`, `connected_by` | Audit and refresh |
| `status` | `connected`, `expired`, `revoked` |

Unique constraint on `(provider, tenant_id)` so concurrent OAuth callbacks cannot
create duplicate connections for the same practice tenant.

Add `INTEGRATION_ENCRYPTION_KEY` as a deployment secret. Do not reuse the JWT key.

**`entity_xpm_links`**

| Column | Purpose |
|---|---|
| `entity_id` | Ledger.Chat company |
| `xpm_client_uuid`, `xpm_client_name` | Mapped XPM client |
| `linked_by`, `linked_at` | Audit |
| `auto_create_allowed` | False by default; creating a client in the practice is a deliberate action |

Future columns on `fiscal_year_closes` (not in `062`): `xpm_job_id`, `xpm_status`
(remote handoff state).

**Deferred API routes (not built):**

```
POST   /api/v1/year-end/periods/{id}/xpm/dry-run
POST   /api/v1/year-end/periods/{id}/xpm/push
GET    /api/v1/integrations/xpm/status
POST   /api/v1/integrations/xpm/connect
GET    /api/v1/integrations/xpm/callback
DELETE /api/v1/integrations/xpm/connection
POST   /api/v1/entities/{id}/xpm-link
DELETE /api/v1/entities/{id}/xpm-link
```

Connect, push, disconnect/revoke and link/unlink are owner/admin only; status read is
owner/admin. Add a unique constraint on `integration_connections(provider, tenant_id)`.

**Deferred UI (not built):**

- "Send to Xero Practice Manager" with dry-run summary, client match, job name and
  file count;
- push history;
- reconnect, disconnect/revoke and unlink actions.

**Deferred security and audit controls (not built):**

- XPM tokens are encrypted at rest with a dedicated key; never logged.
- OAuth state and PKCE verifier are single-use and short-lived.
- The XPM client must be explicitly confirmed. A name match is not authorisation.
- External calls are subject to the existing egress policy; XPM is an allowlisted
  host, not an arbitrary URL.
- A push is an external side effect: show a dry run and require confirmation.
- Every XPM push writes an audit row: actor, timestamp, entity, period, pack hash,
  remote job id. Disconnect/revoke and unlink write audit rows too.

**Deferred tests (not built):**

- XPM mocked server: OAuth callback, token refresh, client search, job add, document
  upload, 401/429/5xx, retry does not duplicate the job or documents.
- Dry run performs no writes.
- Disconnect/revoke clears tokens; unlink clears the mapping; duplicate
  `(provider, tenant_id)` connection is refused.
- End-to-end: dry-run XPM, confirm, assert one job and N documents; retry and assert
  no duplicates.

**Deferred risks (moved from §9):**

| Risk | Mitigation (if revived) |
|---|---|
| XPM app approval takes weeks or is refused | Paused; accounts pack is the handoff; registration optional, not a commitment |
| XPM has no idempotency key | Reconcile by listing documents; store remote IDs; retry-safe |
| XPM document size/request limit unknown | Per-file cap, split uploads, no truncation, verify with Xero |
| XPM client mismatch | Explicit search/confirm; never auto-link a fuzzy name |
| OAuth tokens leak | Encrypted at rest, dedicated key, no logging, revoke path |

**Deferred decisions (moved from §10):**

1. Does the accountant want the pack filed as **job documents** or **client
   documents** in XPM? Recommendation: job documents, with the client as the owner.
2. Is the practice already approved for XPM API access, and who is its XPM admin?
3. Is the practice on XPM or the newer Xero Partner Hub, and which region?
4. Should a failed XPM push fall back to email automatically, or wait for a person?

**Deferred delivery:** XPM OAuth, encrypted token store, client mapping, job and
document upload, dry run and retry reconciliation was previously estimated at 8–12
dev days plus external approval lead time. It is removed from the active phases; no
estimate commitment while paused.

### 4.7 API surface

Active routes (accounts pack only):

```
POST   /api/v1/year-end/periods                         (creates/opens a close period)
GET    /api/v1/year-end/periods?entity_id=
POST   /api/v1/year-end/periods/{id}/review
POST   /api/v1/year-end/periods/{id}/close
POST   /api/v1/year-end/periods/{id}/reopen
GET    /api/v1/year-end/periods/{id}/pack
GET    /api/v1/year-end/periods/{id}/pack/{filename}
GET    /api/v1/entities/{id}/filing-periods
POST   /api/v1/entities/{id}/filing-periods
PATCH  /api/v1/entities/{id}/filing-periods/{filing_period_id}
```

Accounting-year start (`entities.fiscal_year_start`) and the company ARD
(`entities.accounting_reference_date`) are set through entity settings (extend the
existing entity update route if needed). XPM routes are moved to the deferred
section (§4.6). All active routes are behind the existing `_AUTH` dependency.
Close/reopen are owner/admin actions subject to the approval policy (§4.3). Filing
period create/edit is owner/admin. Read of the pack is owner/admin/accountant; a
viewer may not read the full ledger pack.

### 4.8 UI

Add a **Year end** pane next to Reports:

- fiscal year ("year ending YYYY-MM-DD") selector and period start/end, with the
  legal-type default (UK tax year 6 Apr–5 Apr for sole trader/partnership; CT
  accounting period for a limited company) and an explicit override to any 12-month
  period;
- company ARD (`accounting_reference_date`) field for limited companies;
- filing period settings: regime (UK tax year / CT accounting period / custom),
  start/end, label, validation (CT ≤ 12 months), and whether it equals the
  accounting year;
- review checklist with blocking vs warning items;
- "Close year" with a preview of the closing journal, retained earnings and the
  approval requirement (second distinct owner/admin when dual approval is on and a
  second exists, otherwise single owner/admin);
- status chip and lock date;
- "Download pack" and per-file list, including the filing-period accounts file when
  it differs;
- pack version and superseded indicator;
- reopen with a reason and a typed confirmation (same approval policy).

The close confirmation must show the net profit, retained earnings before/after and
the exact journal date. Reopen requires a reason and a typed confirmation.

"Send to Xero Practice Manager", push history and reconnect are moved to the deferred
section (§4.6).

## 5. Accounting rules and edge cases

| Case | Rule |
|---|---|
| Closing journal direction | Post the exact opposite of each P&L account's signed net balance for every account with `category in ("Revenue", "Expense")` (including `type="DirectCost"`), regardless of normal side, so contra balances are zeroed. Retained earnings posting equals `net_profit_minor` (credit profit, debit loss); one balanced journal. |
| Zero activity | Close with no journal, net 0; still lock the year and build a pack. |
| Prior year unclosed | Refuse; close in order. |
| Multiple prior years | Closing one year zeroes cumulative P&L to date; the pack labels the period. |
| Retained earnings account | Resolve by explicit setting or a unique Equity account whose name contains "retained"; ambiguous is a refusal, never a guess. |
| Legal-type period defaults | Sole trader/partnership: UK tax year 6 Apr–5 Apr (2026/27 = 2026-04-06 to 2027-04-05). Limited company: CT accounting period — a 12-month window to the ARD, commonly 1 Apr–31 Mar, never over 12 months. Owner may set any 12-month accounting year; never guess for an unknown legal type. |
| Filing period | Always define a filing period (regime + dates) even when the accounting year is an alternate period (e.g. 1 Jan–31 Dec). `uk_ct` > 12 months refused; `uk_income_tax` = 6 Apr–5 Apr. |
| Filing-period accounts | Pack includes a filing-period accounts set when it differs from the accounting year; filing P&L excludes closing/reversal journals; CT profit split across CT financial years (1 Apr–31 Mar) when the period crosses 31 March; provisional if an underlying accounting year is open. |
| Comparatives | Include prior-year comparative trial balance and balance sheet whenever a prior close exists (owner decision 2026-12-17: yes). |
| Close/reopen approval | Reuse ApprovalSettings/ApprovalService: second distinct owner/admin when dual approval is on and a second exists; solo owner/admin when only one exists, recorded honestly with `solo_approver`. |
| Fiscal-year start change | Refuse while any `fiscal_year_closes` row exists; reports derive windows from the current entity field, so a change would reclassify history. |
| Foreign currency | Closing journal is in base currency; P&L postings are already base. Do not revalue in the closing entry. |
| VAT/MTD | Separate; closing does not file or amend a VAT return. |
| Fixed assets / schedules | Carried as supplied; the close does not calculate depreciation. |
| Inventory | No COGS engine; the closing entry does not fix stock. |
| Dividends | Already in Equity; closing only moves the P&L result. |
| Reopen | Latest closed year only; refuse if a later year is closed. Reverse the closing journal at the original year end via the close-row-authorised path; never edit it. Mark the pack superseded; a re-close creates a new journal and pack version. |
| Backdated correction | Refused while locked; reopen or post in the current year with disclosure. |
| Migration batch | Cannot close while a batch is staging/committing. |
| XPM push | Deferred — paused pending Xero app-partner approval; not part of the active close. |
| Statutory accounts | Out of scope; the accountant prepares them. The pack is evidence. |

## 6. Security and audit

- Close/reopen are owner/admin actions subject to the approval policy (second
  distinct owner/admin when dual approval is on and a second exists; solo
  owner/admin fallback recorded with `solo_approver`); filing-period create/edit is
  owner/admin; pack read is owner/admin/accountant.
- Every close, reopen and pack generation writes an audit row: actor, timestamp,
  entity, period, pack version, pack hash (close/reopen reasons included).
- The pack is immutable per close version; a reopen marks it superseded rather than
  rewriting it.
- The pack excludes secrets, session tokens and LLM configuration.
- XPM token, OAuth, client-confirmation, egress and dry-run controls are moved to the
  deferred section (§4.6).

## 7. Delivery phases

Active phases (accounts pack only):

| Phase | Scope | Estimate | Exit criteria |
|---|---|---:|---|
| 0 | Accountant discovery: pilot is a UK limited company (owner decision 2026-12-17) — confirm its ARD, first CT accounting period/year ending and accountant pack requirements. Pack format (XLSX working papers and CSV + PDF), download-only delivery, comparatives (yes if prior close exists) and approval rule (second owner if config/second exists, else single owner/admin) are decided (2026-12-17); job vs client docs is moot without XPM | 1–2 days internal | Pilot entity ARD, first accounting year ending and `uk_ct` filing period recorded |
| 1 | Migration `062`: `fiscal_year_closes` (incl. pack version/superseded and `approval_request_id`), `period_locks`, `year_end_pack_files`, `filing_periods`; `entities.accounting_reference_date`; fiscal-year and legal-type/filing-period derivation; retained-earnings resolution; close/reopen service with ApprovalService policy; `fiscal_year_start` mutation guard | 9–13 dev days | Close/reopen, period-default and filing-period unit and integration tests pass |
| 2 | Period-lock guard in `post_transaction` and `reverse_transaction` + close-authorised reversal + NULL `effective_date` fallback + door-by-door tests + 409 contract | 3–5 dev days | Every posting path refuses a locked date; only the close-authorised reversal passes |
| 3 | Pack builder (XLSX working papers + PDF/CSV/ZIP/manifest/hash, filing-period accounts set with CT 31-March apportionment, comparatives when prior close exists, superseded label) | 8–10 dev days | Pack totals tie across XLSX/CSV/PDF and filing-period accounts; hashes match; no secrets |
| 4 | Year-end UI + filing-period/accounting-year settings, approval state, e2e, operator docs | 6–8 dev days | Playwright close → pack → reopen flow green; docs updated |
| 5 | Pilot on one real year with the accountant; fix/sign off | 5–10 days | Accountant confirms the pack is usable |

Engineering total: **31–46 dev days** (phases 1–4: 26–36 dev days; phase 5 pilot:
5–10 days), roughly **6–10 weeks** at five dev days per week. Phase 0 adds 1–2 internal
days. The earlier 5–7 weeks estimate was under-scoped and included XPM phases; XPM
phases are removed from the active plan (see §4.6; no estimate commitment).

## 8. Test plan

**Unit**

- Fiscal-year boundaries ("year ending" derivation): UK 04-06, calendar, leap day,
  year-end 31 Dec; alignment refusal; `fiscal_year_start` mutation refused once a
  close row exists.
- Legal-type period defaults: sole trader/partnership default tax year 6 Apr–5 Apr
  (2026/27 = 2026-04-06 to 2027-04-05); limited company CT accounting period default
  1 Apr–31 Mar or ARD-derived, > 12 months refused; owner override accounting year
  1 Jan–31 Dec with separate filing period; unknown legal type requires explicit
  choice.
- Filing period: `uk_ct` ≤ 12 months enforced; tax year exact dates; filing period
  equals accounting year reuses statements; filing period differs produces the
  filing-period accounts set; filing P&L excludes closing/reversal journals; CT
  period crossing 31 March apportioned across 1 Apr–31 Mar years; provisional
  labelling when an overlapping accounting year is open.
- Approval: with dual approval enabled and a second independent owner/admin, close
  and reopen require a second distinct approver; same user cannot satisfy two
  levels; with only one owner/admin the action succeeds and records
  `solo_approver`; approval request is linked on the close row.
- Closing journal: revenue only, expense only, profit, loss, zero, multi-account,
  foreign-currency postings, prior-year closing already present; contra P&L balances
  (revenue account with debit balance, expense account with credit balance,
  `DirectCost` type) zeroed; retained earnings posting equals `net_profit_minor`.
- Retained earnings resolution: explicit, unique name, missing, ambiguous.
- Lock: `post_transaction` refuses a locked date; `reverse_transaction` refuses;
  closing journal with the matching `close_id` passes; wrong close id fails; NULL
  `effective_date` uses `date.today()` matching `post_transaction` and the fallback
  is not persisted.
- Close-authorised reversal while locked: allowed only via the close row
  transitioning `closed` → `reopened` for exactly its `closing_journal_id`; generic
  reversal of a locked-date journal is still refused.
- Reopen: refused when a later year is closed; latest-year-only; reverses at the
  original year end; restores the previous lock (prior closed year or NULL).
- Re-close after reopen: fresh idempotency key (`uuid5(CLOSE_NAMESPACE, str(close.id))`
  on the new close row), new closing journal, new pack version; retrying the same
  close is idempotent and does not duplicate the journal.
- Advisory-lock namespace separation: year-end keys never collide with
  `JE_REFERENCE_LOCK_KEY` (7_431_000_002) or `INVOICE_REFERENCE_LOCK_KEY`
  (7_431_100_000) ranges.
- Concurrency: two closes for the same entity/year cannot both post a closing
  journal; a poster racing the close either lands before the calculation or is
  refused after the lock, never between the two.
- Pack: manifest SHA-256, file list, totals tie to the report payload, no secrets;
  XLSX working papers open with `openpyxl`, contain the required tabs, and their
  totals tie to the CSV/PDF payloads; pack superseded labelling on reopen (old pack
  immutable, manifest version/new version on re-close).
- Balance sheet: pre-close synthetic retained earnings/current profit; post-close
  real Retained Earnings only; no double count; the sheet still balances.

**Integration**

- Close then post a backdated journal through each door: REST transaction, invoice
  approval, bill settlement, reconciliation, recurring, FX revaluation, opening item,
  migration commit, tool executor.
- Reopen reverses at the original date and restores the previous lock.
- Re-close after reopen creates a new journal and a new pack version.
- Filing-period accounts file/tab produced when filing period differs; prior-year
  comparatives included when a prior close exists.
- XPM mocked-server tests are deferred with the paused push (§4.6) and are not part
  of the active test plan.

**End-to-end**

- Playwright: set the accounting year and filing period, close a seeded year,
  download the ZIP, assert P&L is zero, retained earnings moved and the
  filing-period accounts are present when different; reopen with reason + typed
  confirmation and assert the old pack is labelled superseded; re-close and assert
  a new pack version.
- XPM end-to-end tests are deferred (§4.6).

**Regression**

- Existing 345-test accounting-migration suite is separate; run the self-hosted API
  and chat-ui suites in full. Add the new tests to the same runners.
- Do not weaken the existing report tests; the pack reuses their payloads.

## 9. Risks

| Risk | Mitigation |
|---|---|
| Accidental unlock of later closed years on reopen | Latest-year-only reopen; refuse if any later year is closed; restore previous `locked_through` (or NULL) and owning `close_id`; integration test |
| Idempotency key collision on re-close | `uuid5(CLOSE_NAMESPACE, str(close.id))`; re-close inserts a new close row; table-wide unique index is the backstop; re-close test |
| Contra-balance mis-close | Opposite-of-signed-balance across all Revenue/Expense accounts including DirectCost; assert all P&L zero and retained earnings equals `net_profit_minor`; contra unit tests |
| `entities.fiscal_year_start` mutation reclassifying history | Refuse mutation while any `fiscal_year_closes` row exists; test; reports keep deriving from the current entity field |
| Wrong period default by legal type | Legal-type defaults (sole trader tax year vs Ltd CT period/ARD), explicit owner override, refusal for unknown legal type; unit tests cover each default |
| Filing-period accounts distorted or incomplete | Filing P&L excludes closing/reversal journals; CT 31-March apportionment; provisional labelling and missing-period list when an accounting year is open; tests |
| Dual approval unavailable (single owner) | Reuse `ApprovalService` solo_approver path; record honestly; never fabricate a second signature |
| Closing journal wrong for multi-year backlog | Close sequentially; refuse gaps; preview before posting |
| Period lock bypass | Central guard + reversal guard + door tests; optional DB trigger |
| Retained earnings account absent | Explicit setting or refusal; never guess by code |
| Accountant wants statutory accounts | Scope says handoff pack; accountant prepares stat accounts |
| Pack becomes stale after close | Immutable pack bound to close id and pack version; reopen marks superseded; re-close creates new version |

XPM risks are moved to the deferred section (§4.6).

## 10. Open decisions for the owner/accountant

**Decided 2026-12-17:**

- **Period model is legal-type dependent:** UK sole traders/partnerships use the
  tax year 6 Apr – 5 Apr (2026/27 = 2026-04-06 to 2027-04-05); UK limited companies
  use their Corporation Tax accounting period (12-month window to the ARD, commonly
  1 Apr – 31 Mar, never over 12 months; CT financial year 1 Apr – 31 Mar apportionment
  when a period crosses 31 March). The owner can set the accounting year to any
  12-month period (e.g. 1 Jan–31 Dec); a separate **filing period accounts set** must
  still be produced for the statutory/tax filing period.
- **Comparatives:** include prior-year comparative trial balance and balance sheet
  whenever a prior close exists.
- **Approval:** require a second distinct owner/admin when dual approval is enabled
  and a second independent owner/admin exists; otherwise a single owner/admin
  approval is sufficient (`solo_approver` recorded honestly).
- **Pack format:** both XLSX working papers and CSV + PDF in the first pack.
- **Delivery:** download-only (no email-pack button).

**Pilot selection (owner decision 2026-12-17):** the pilot is a **UK limited
company** — Corporation Tax accounting period (a 12-month window to its ARD, default
1 Apr – 31 Mar), filing period regime `uk_ct`. The accounting year is the CT
accounting period unless the owner overrides it.

XPM decisions (job vs client documents, XPM API approval, XPM vs Partner Hub,
failed-push email fallback) are moved to the deferred section (§4.6).

## 11. Build sequence (ready for execution)

Ordered atomic slices for the accounts-pack half only; no XPM. Do slices 1–3 first
(accounting core), then guards, pack and UI.

| # | Slice | Pass gate |
|---|---|---|
| 1 | Migration `062` + models: `fiscal_year_closes` (incl. pack version/superseded, `approval_request_id`), `period_locks`, `year_end_pack_files`, `filing_periods`; `entities.accounting_reference_date`; alembic upgrade/downgrade test | `alembic upgrade head` and downgrade pass; migration test green |
| 2 | `FiscalYearService` (legal-type defaults: sole trader tax year, Ltd CT period/ARD, owner override, "year ending" derivation, leap day, alignment refusal) + filing-period derivation/validation (CT ≤ 12 months, tax year exact, 31-March split flag) + `PeriodLockService` + retained-earnings resolution + `fiscal_year_start` mutation guard | Unit tests for derivation, legal-type/filing-period rules, resolution and mutation refusal pass |
| 3 | Close/reopen service (contra-safe closing journal, `uuid5(close.id)` idempotency, distinct advisory lock, latest-year-only reopen, close-authorised reversal, lock restore, superseded pack, `ApprovalService` dual-if-available/solo fallback) + close/reopen tests | Close/reopen tests pass, including approval policy, re-close versioning, fresh key and lock restore |
| 4 | Period-lock guards in `post_transaction` and `reverse_transaction` with close-row authority, NULL `effective_date` fallback, 409 contract, door-by-door tests | Every posting path refuses a locked date; only authorised closing journal/reversal passes |
| 5 | Pack builder (XLSX working papers + PDF/CSV, filing-period accounts set with CT apportionment and provisional labelling, comparatives when prior close exists) + manifest + hashes + ZIP + download API + superseded labelling + no-secrets test | Pack totals tie across XLSX/CSV/PDF and filing-period accounts; manifest hashes match; no secrets |
| 6 | Year-end API routes + filing-period CRUD + approval-aware close/reopen + role checks + audit rows | Route tests pass for roles, approval policy, filing periods, 409 contract and audit rows |
| 7 | Year-end UI pane (accounting-year/filing-period settings incl. ARD, checklist, close preview + approval state, status/lock, pack download/list, reopen flow) + Playwright e2e + operator docs | Playwright close → download → reopen flow green; operator docs updated |
| 8 | Full API + chat-ui suites green with zero NEW failures vs HEAD baseline; pilot readiness handback | Suite diff vs HEAD baseline shows no new failures; pilot checklist signed off |

## 12. What not to claim

- Not statutory accounts, not Companies House filing, not a tax return or tax
  computation. Filing-period accounts are ledger statements with CT financial-year
  apportionment where applicable, not an HMRC or Companies House filing.
- Not a Xero ledger sync. XPM push is paused/deferred and not built; the accounts
  pack is the handoff.
- No XPM promise may be made to customers or accountants: Xero app-partner approval
  is not guaranteed because Ledger.Chat is a potential Xero competitor.
- Not a depreciation, amortisation or COGS engine.
- Not a replacement for the accountant's review or sign-off.
- Not an XPM integration until Xero has approved the scopes and a real practice
  document upload has been verified.

## 13. External references checked — deferred reference retained for a future XPM revival

These references are retained for a future XPM revival only; they are not active
dependencies while the XPM push is paused.

- XPM 3.1 clients, including `POST client.api/document`:
  <https://developer.xero.com/documentation/api/practice-manager-3-1/clients#post-document>
- XPM 3.1 jobs, including `POST job.api/add` and `POST job.api/document`:
  <https://developer.xero.com/documentation/api/practice-manager-3-1/jobs#post-document>
- Practice Manager OAuth scopes:
  <https://developer.xero.com/documentation/guides/oauth2/scopes#practice-manager-account-scopes>
- Practice Manager API overview, OAuth and the app-partner/security requirement:
  <https://developer.xero.com/documentation/api/practice-manager/overview-practice-manager>
