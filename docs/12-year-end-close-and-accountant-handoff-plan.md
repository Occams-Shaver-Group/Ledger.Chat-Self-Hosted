# Year-end close and accountant handoff — build plan

**Status:** proposed; no implementation started.
**Base:** self-hosted Ledger.Chat `main` `ee5a27a`, alembic `061`.
**Date:** 2026-12-10.
**Owner:** John Pellew.

## 1. Recommendation

Build this in two independently shippable halves.

1. **Year-end close + accounts pack.** This is entirely inside Ledger.Chat: close the
   fiscal year, lock it, and produce an immutable accountant pack (PDF, CSV, ZIP and
   manifest). It has no external approval dependency.
2. **Xero Practice Manager (XPM) push.** Connect the practice's XPM account, map the
   client, create a year-end job, and upload the pack as job/client documents. XPM
   scopes require Xero app-partner registration and a security self-assessment, so
   start that application now and build this half behind a feature flag.

The pack is an **accountant handoff pack**, not statutory accounts. It gives the
accountant the ledger, the statements, the evidence and the closing entry needed to
prepare the statutory accounts. The product must not call it "statutory accounts" or
claim Companies House filing.

## 2. What the current code already gives us

| Capability | Current state | Evidence |
|---|---|---|
| Fiscal year start | `entities.fiscal_year_start` as `MM-DD`, default UK `04-06` | `api/src/models/entity.py:76` |
| P&L, balance sheet, trial balance | Computed from posted journals; JSON, CSV, HTML and PDF | `api/src/services/report_service.py:449`, `api/src/services/report_render.py:46-60`, `api/src/routes/reports.py:152-246` |
| Aged AR/AP | Detail reports with drill-down | `api/src/routes/formance_reports.py:385-560` |
| Retained earnings | A synthetic "Retained earnings brought forward" line in the balance sheet; no closing entry | `api/src/services/report_service.py:327-333` |
| Posting choke point | Every posting path funnels through `TransactionService.post_transaction` | 14 service call sites; `api/src/services/transaction_service.py:726-839` |
| Journal listing | Paginated list with date/status/contact filters; no GL export | `api/src/routes/transactions.py:241-281` |
| Period concept | VAT periods only (`open`/`closed`); no accounting period lock | `api/src/models/vat.py:30-128` |
| Scheduled reports | Daily/weekly/monthly/quarterly, email + attachment | `api/src/models/report.py:105-207`, `api/src/scheduler/mailer.py` |
| Document storage | Content-addressed bytes in Postgres; OCR-oriented | `api/src/services/document_service.py:255-330` |
| Xero / XPM outbound | **None.** No Xero client, OAuth connection, XPM client or document upload | `rg` over `api/src`, `chat-ui`, `gateway` found no outbound Xero/XPM code |
| Migration engine | Xero as a **source** only; not relevant to this outbound feature | `api/src/services/migration_batch_service.py` |

## 3. The gaps this feature must close

1. No fiscal-year record, no close state machine and no closing journal.
2. No accounting period lock: a backdated journal can still post into a prior year.
3. No retained-earnings account setting; the balance sheet line is synthetic.
4. No general-ledger or journal CSV export for an accountant.
5. No immutable "accounts pack" with a manifest and hashes.
6. No Xero OAuth connection, no token storage/refresh, no XPM client mapping.
7. No XPM job or document upload, no retry-safe external side effects.
8. No UI for year end, pack download or handoff status.

## 4. Design

### 4.1 Data model (new alembic revision `062`)

**`fiscal_year_closes`**

| Column | Purpose |
|---|---|
| `id` | UUID |
| `entity_id` | FK to `entities`, required |
| `fiscal_year_start` / `fiscal_year_end` | Derived from `entities.fiscal_year_start`; inclusive dates |
| `status` | `open` → `review` → `closing` → `closed` → `reopened` |
| `retained_earnings_account_id` | Resolved Equity account, never guessed at close time |
| `net_profit_minor` | Signed P&L result closed to retained earnings |
| `closing_journal_id` | FK to `transactions`, nullable until posted |
| `closed_at`, `closed_by` | Audit |
| `reopened_at`, `reopened_by`, `reopen_reason` | Audit |
| `pack_manifest` | JSONB: file names, sizes, SHA-256, generator version |
| `xpm_job_id`, `xpm_status` | Remote handoff state |
| `created_at`, `updated_at` | Audit |

Unique `(entity_id, fiscal_year_end)`; a second close for the same year is refused.

**`period_locks`**

| Column | Purpose |
|---|---|
| `entity_id` | One row per entity |
| `locked_through` | Latest closed fiscal-year end |
| `close_id` | The close that owns the lock |
| `updated_at` | Audit |

The lock is a row read at posting time, not a cached Python global.

**`integration_connections`**

| Column | Purpose |
|---|---|
| `provider` | `xpm` |
| `tenant_id` | XPM practice/tenant identifier from the OAuth connection |
| `access_token_encrypted`, `refresh_token_encrypted` | Fernet-encrypted at rest |
| `expires_at`, `scopes`, `connected_by` | Audit and refresh |
| `status` | `connected`, `expired`, `revoked` |

Add `INTEGRATION_ENCRYPTION_KEY` as a deployment secret. Do not reuse the JWT key.

**`entity_xpm_links`**

| Column | Purpose |
|---|---|
| `entity_id` | Ledger.Chat company |
| `xpm_client_uuid`, `xpm_client_name` | Mapped XPM client |
| `linked_by`, `linked_at` | Audit |
| `auto_create_allowed` | False by default; creating a client in the practice is a deliberate action |

**`year_end_pack_files`** (or a JSONB file list plus object storage)

| Column | Purpose |
|---|---|
| `close_id` | FK |
| `filename`, `content_type`, `bytes`, `sha256` | Identity and integrity |
| `content` or `object_key` | Bytes; keep the current Postgres pattern for small packs and move to MinIO when the pack grows |

### 4.2 Fiscal-year derivation

Given `fiscal_year_start = "MM-DD"` and a year-end date:

- For UK `04-06`, FY 2026 is **2026-04-06 to 2027-04-05**.
- For a calendar year `01-01`, FY 2026 is **2026-01-01 to 2026-12-31**.
- A 29 February start is handled by using the last valid day in non-leap years.
- The UI lets the owner choose the year end; the API refuses a year not aligned to
  the entity's configured start.

### 4.3 Close flow

```
open → review → closing → closed
                    │
                    └── failure: back to review, no lock, no partial close
closed → reopened (owner/admin + reason) → review → closing → closed
```

**Review checks (warnings unless marked blocking):**

- Draft journals dated inside the year (blocking: post or move them).
- Unposted invoices/bills dated inside the year (warning).
- Open reconciliation sessions (warning).
- VAT periods overlapping the year not closed (warning; VAT is separate).
- A migration batch in progress (blocking).
- Prior fiscal year not closed (blocking; close in order).
- Retained earnings account missing or ambiguous (blocking).
- FX revaluation not run where the entity has foreign balances (warning).
- Bank accounts not reconciled to their statement at year end (warning).

**Closing journal:**

- Date: `fiscal_year_end`.
- Debit each Revenue account with a credit balance, credit each Expense account with
  a debit balance, and post the net to the retained earnings Equity account.
- One balanced journal; description `Year-end close <start> to <end>`.
- Idempotency key derived from `entity_id + fiscal_year_end`.
- The journal is posted through `TransactionService.post_transaction` with a
  privileged `close_id` argument that permits exactly that one journal through the
  period lock. It is not a general "bypass" flag.
- If every P&L account is already zero, record a zero close with no journal.

**After posting:**

1. Recompute the trial balance and assert P&L accounts are zero at year end.
2. Assert the balance sheet still balances and retained earnings moved by
   `net_profit_minor`.
3. Write `period_locks.locked_through = fiscal_year_end`.
4. Build the pack and store its manifest.
5. Set status `closed`.

The balance sheet already adds synthetic "retained earnings brought forward" and
"current period profit" lines (`report_service.py:1011-1042`). Once the closing
journal zeroes the P&L accounts, those synthetic amounts become zero and the real
Retained Earnings account carries the balance. Tests must prove there is no double
count before and after the close; if a zero synthetic row is visually confusing,
hide zero synthetic rows rather than changing the arithmetic.

**Reopen:**

- Owner/admin only, with a reason.
- Reverse the closing journal at `fiscal_year_end` (not today) so the prior year
  reopens; keep both journals and a link between them.
- Restore the previous lock (`locked_through` becomes the prior closed year, or NULL).
- Status `reopened`; a later close creates a new closing journal and supersedes the
  old one. Do not delete or edit the old journal.

**Concurrency:** close and reopen take a transaction-scoped advisory lock keyed by
`entity_id + fiscal_year_end` (the same pattern as the JE reference allocator at
`transaction_service.py:377-407`), re-read the close row, post the closing journal
with `commit=False`, write the close/lock and commit once. This stops a concurrent
poster from slipping a journal in between the close calculation and the lock.

### 4.4 Period lock

Add a central `PeriodLockService.assert_open(db, entity_id, effective_date)` and call
it from:

- `TransactionService.post_transaction` (every current posting call site);
- `TransactionService.reverse_transaction` (it inserts a posted reversal directly at
  `transaction_service.py:1232`, so it does not pass through `post_transaction`);
- any future direct `status="posted"` writer.

The closing journal passes `close_id`; the service verifies that the transaction id is
the `closing_journal_id` on a `closing` close for the same entity and date. A caller
cannot obtain the bypass by sending a boolean.

The error is `409 {"type":"period_closed","message":...,"locked_through":...}`. The
UI must say "This year is closed; reopen it to post a correction", not "invalid
transaction".

Add a database trigger as defence in depth if the team wants a second fence; the
service check is the primary, testable one.

### 4.5 Accounts pack

Generated once, on close, and immutable thereafter. A re-generation after a code
change needs a new pack version, never an overwrite.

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
  manifest.json
  accounts-pack.zip
```

- Use the existing `render_report_pdf` / `render_report_csv` for P&L, balance sheet
  and trial balance; they already work from one computed payload.
- Add a `GeneralLedgerExportService` for GL and journal CSVs. It must query posted
  transactions and their postings, ordered by date/reference, with the account code,
  account name, description, debit, credit and running balance.
- The closing journal is included as a PDF and as a journal row; the accountant must
  see it.
- `manifest.json` records the close id, entity, period, generated-at, file sizes,
  SHA-256, source revision and a warning that the pack is not statutory accounts.
- Include the prior-year comparative trial balance and balance sheet if a prior close
  exists. If it does not, say so; do not invent comparatives.
- Do not include secrets, session tokens, internal IDs that are not useful to the
  accountant, or the LLM configuration.

### 4.6 Xero Practice Manager integration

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

**Mapping flow:**

1. Search XPM by the entity name and company number.
2. Show candidates with name, client code and status.
3. The owner confirms the client; never auto-link on a fuzzy name.
4. If no client exists, offer "Create client in XPM" as a separate, explicit action
   with the fields that will be sent.
5. Store the client UUID on `entity_xpm_links`.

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
must not be described as an XPM push.

### 4.7 API surface

```
GET    /api/v1/year-end/periods?entity_id=
POST   /api/v1/year-end/periods/{id}/review
POST   /api/v1/year-end/periods/{id}/close
POST   /api/v1/year-end/periods/{id}/reopen
GET    /api/v1/year-end/periods/{id}/pack
GET    /api/v1/year-end/periods/{id}/pack/{filename}
POST   /api/v1/year-end/periods/{id}/xpm/dry-run
POST   /api/v1/year-end/periods/{id}/xpm/push

GET    /api/v1/integrations/xpm/status
POST   /api/v1/integrations/xpm/connect
GET    /api/v1/integrations/xpm/callback
POST   /api/v1/entities/{id}/xpm-link
```

All routes are behind the existing `_AUTH` dependency. Close/reopen/connect/push are
owner/admin only. Read of the pack is owner/admin/accountant; a viewer may not read
the full ledger pack.

### 4.8 UI

Add a **Year end** pane next to Reports:

- fiscal year selector and period start/end;
- review checklist with blocking vs warning items;
- "Close year" with a preview of the closing journal and retained earnings;
- status chip and lock date;
- "Download pack" and per-file list;
- "Send to Xero Practice Manager" with dry-run summary, client match, job name and
  file count;
- a history of pushes and a "reconnect" action.

The close confirmation must show the net profit, retained earnings before/after and
the exact journal date. Reopen requires a reason and a typed confirmation.

## 5. Accounting rules and edge cases

| Case | Rule |
|---|---|
| Net profit | Credit retained earnings; debit P&L accounts. Net loss is the reverse. |
| Zero activity | Close with no journal, net 0; still lock the year and build a pack. |
| Prior year unclosed | Refuse; close in order. |
| Multiple prior years | Closing one year zeroes cumulative P&L to date; the pack labels the period. |
| Retained earnings account | Resolve by explicit setting or a unique Equity account whose name contains "retained"; ambiguous is a refusal, never a guess. |
| Foreign currency | Closing journal is in base currency; P&L postings are already base. Do not revalue in the closing entry. |
| VAT/MTD | Separate; closing does not file or amend a VAT return. |
| Fixed assets / schedules | Carried as supplied; the close does not calculate depreciation. |
| Inventory | No COGS engine; the closing entry does not fix stock. |
| Dividends | Already in Equity; closing only moves the P&L result. |
| Reopen | Reverse the closing journal at the original year end; never edit it. |
| Backdated correction | Refused while locked; reopen or post in the current year with disclosure. |
| Migration batch | Cannot close while a batch is staging/committing. |
| Statutory accounts | Out of scope; the accountant prepares them. The pack is evidence. |

## 6. Security and audit

- Close/reopen/push are owner/admin actions; pack read is owner/admin/accountant.
- Every close, reopen, pack generation and XPM push writes an audit row: actor,
  timestamp, entity, period, pack hash, remote job id.
- XPM tokens are encrypted at rest with a dedicated key; never logged.
- OAuth state and PKCE verifier are single-use and short-lived.
- The XPM client must be explicitly confirmed. A name match is not authorisation.
- The pack excludes secrets and LLM configuration.
- External calls are subject to the existing egress policy; XPM is an allowlisted
  host, not an arbitrary URL.
- A push is an external side effect: show a dry run and require confirmation.

## 7. Delivery phases

| Phase | Scope | Estimate | Exit criteria |
|---|---|---:|---|
| 0 | Accountant discovery; XPM app-partner registration/security self-assessment; confirm UK region, client name, whether she wants job or client documents, XLSX vs CSV | 1–2 days internal + 2–6 weeks Xero | Written XPM go/no-go and scope approval |
| 1 | Migration `062`: closes, locks, links, connections; fiscal-year derivation; close/reopen service; retained earnings resolution | 8–12 dev days | Close/reopen unit and integration tests pass |
| 2 | Period-lock guard in `post_transaction` and `reverse_transaction`; door-by-door tests; 409 contract | 3–5 dev days | Every posting path refuses a locked date; closing journal passes |
| 3 | Pack builder: P&L/BS/TB PDF+CSV, GL/journals CSV, manifest, ZIP, download API | 6–8 dev days | Pack totals tie; hashes match; no secrets |
| 4 | XPM OAuth, encrypted token store, client mapping, job + document upload, dry run, retry reconciliation | 8–12 dev days | Mocked XPM tests pass; real sandbox/practice test only after approval |
| 5 | Year-end UI, XPM settings, e2e and operator docs | 6–8 dev days | Playwright close → pack → dry run → push against a mock |
| 6 | Pilot on one real year with the accountant; fix and sign off | 5–10 days | Accountant confirms the pack and the XPM job are usable |

Engineering total: roughly **5–7 weeks**, plus the XPM app approval lead time. Phase 0
runs in parallel with phases 1–3.

## 8. Test plan

**Unit**

- Fiscal-year boundaries: UK 04-06, calendar, leap day, year-end 31 Dec.
- Closing journal: revenue only, expense only, profit, loss, zero, multi-account,
  foreign-currency postings, prior-year closing already present.
- Retained earnings resolution: explicit, unique name, missing, ambiguous.
- Lock: `post_transaction` refuses a locked date; `reverse_transaction` refuses;
  closing journal with the matching `close_id` passes; wrong close id fails.
- Concurrency: two closes for the same entity/year cannot both post a closing
  journal; a poster racing the close either lands before the calculation or is
  refused after the lock, never between the two.
- Pack: manifest SHA-256, file list, totals tie to the report payload, no secrets.
- Balance sheet: pre-close synthetic retained earnings/current profit; post-close
  real Retained Earnings only; no double count; the sheet still balances.

**Integration**

- Close then post a backdated journal through each door: REST transaction, invoice
  approval, bill settlement, reconciliation, recurring, FX revaluation, opening item,
  migration commit, tool executor.
- Reopen reverses at the original date and restores the previous lock.
- Re-close after reopen creates a new journal and a new pack version.
- XPM mocked server: OAuth callback, token refresh, client search, job add, document
  upload, 401/429/5xx, retry does not duplicate the job or documents.
- Dry run performs no writes.

**End-to-end**

- Playwright: close a seeded year, download the ZIP, assert P&L is zero and retained
  earnings moved; dry-run XPM, confirm, assert one job and N documents; retry and
  assert no duplicates.

**Regression**

- Existing 345-test accounting-migration suite is separate; run the self-hosted API
  and chat-ui suites in full. Add the new tests to the same runners.
- Do not weaken the existing report tests; the pack reuses their payloads.

## 9. Risks

| Risk | Mitigation |
|---|---|
| XPM app approval takes weeks | Start phase 0 now; build close/pack first; feature-flag XPM |
| XPM has no idempotency key | Reconcile by listing documents; store remote IDs; retry-safe |
| XPM document size/request limit unknown | Per-file cap, split uploads, no truncation, verify with Xero |
| Closing journal wrong for multi-year backlog | Close sequentially; refuse gaps; preview before posting |
| Period lock bypass | Central guard + reversal guard + door tests; optional DB trigger |
| Retained earnings account absent | Explicit setting or refusal; never guess by code |
| Accountant wants statutory accounts | Scope says handoff pack; accountant prepares stat accounts |
| XPM client mismatch | Explicit search/confirm; never auto-link a fuzzy name |
| OAuth tokens leak | Encrypted at rest, dedicated key, no logging, revoke path |
| Pack becomes stale after close | Immutable pack bound to close id; new version after reopen |

## 10. Open decisions for the owner/accountant

1. Which entity and fiscal year is the first close? UK `04-06` ending 2026-04-05?
2. Does the accountant want the pack filed as **job documents** or **client
   documents** in XPM? Recommendation: job documents, with the client as the owner.
3. Does she want XLSX working papers or CSV + PDF? CSV + PDF is buildable now; XLSX
   needs a workbook template and `openpyxl`.
4. Does she need prior-year comparatives in the first pack?
5. Is the practice already approved for XPM API access, and who is its XPM admin?
6. Is the practice on XPM or the newer Xero Partner Hub, and which region?
7. Should a close require a second owner/admin approval, or is owner/admin enough?
8. Should a failed XPM push fall back to email automatically, or wait for a person?

## 11. First implementation slice

The smallest useful slice, after phase 0 answers:

1. Migration `062` with `fiscal_year_closes` and `period_locks`.
2. `FiscalYearService` derivation + `PeriodLockService`.
3. Close/reopen for one entity with a retained earnings account setting.
4. `post_transaction` and `reverse_transaction` guards.
5. A read-only pack endpoint with trial balance, P&L, balance sheet and closing
   journal PDFs.
6. Tests for close, lock and pack before any XPM code.

Once that is green, add GL/journals CSV, then the XPM connection. This order keeps the
accounting core reviewable before an external API can fail it.

## 12. What not to claim

- Not statutory accounts, not Companies House filing, not a tax return.
- Not a Xero ledger sync; XPM receives a job and documents.
- Not a depreciation, amortisation or COGS engine.
- Not a replacement for the accountant's review or sign-off.
- Not a XPM integration until Xero has approved the scopes and a real practice
  document upload has been verified.

## 13. External references checked

- XPM 3.1 clients, including `POST client.api/document`:
  <https://developer.xero.com/documentation/api/practice-manager-3-1/clients#post-document>
- XPM 3.1 jobs, including `POST job.api/add` and `POST job.api/document`:
  <https://developer.xero.com/documentation/api/practice-manager-3-1/jobs#post-document>
- Practice Manager OAuth scopes:
  <https://developer.xero.com/documentation/guides/oauth2/scopes#practice-manager-account-scopes>
- Practice Manager API overview, OAuth and the app-partner/security requirement:
  <https://developer.xero.com/documentation/api/practice-manager/overview-practice-manager>
