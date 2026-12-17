# Year-end close, accounts pack and filing periods

This guide covers the year-end workflow in the chat UI's **Year end** pane
(next to **Reports**) and the API behind it: opening an accounting-year
period, maintaining statutory filing periods, running the pre-close review,
closing and locking the year, downloading the accountant handoff pack, and
reopening a closed year.

The accounts pack is an accountant handoff pack produced from the ledger. It
is not statutory accounts and is not a Companies House or HMRC filing; the
pack README and manifest say so explicitly.

## Preconditions

Before closing a year, check the selected company:

1. **Legal type and jurisdiction** — set in Company details (or when the
   company is created). The legal type drives the default accounting year
   and the required filing-period regime:
   - GB `limited_company`: accounting reference date (ARD) drives the year
     end; a valid `uk_ct` filing period is required.
   - GB `sole_trader` / `partnership`: the accounting year defaults to the UK
     tax year (6 April to 5 April); a valid `uk_income_tax` filing period is
     required.
   - Other legal types/jurisdictions: set an explicit accounting year start
     and filing period; any valid regime is accepted.
2. **Accounting reference date (ARD) and accounting year start** — for a
   limited company the Year end pane shows the ARD field. Saving an ARD
   updates `accounting_reference_date` and sets `fiscal_year_start` to the
   day after the ARD (`MM-DD`). Once any fiscal-year close row exists, the
   fiscal year start is immutable (the API answers 409 `fiscal_year_locked`
   if a change is attempted).
3. **Accounting year ending** — the year ending must align with the
   company's `fiscal_year_start`: the period runs from the most recent
   occurrence of that `MM-DD` on or before the year ending to the day before
   the next occurrence. An unaligned date is refused with 422
   `year_end_invalid`.
4. **Filing period** — at least one valid filing period must exist:
   - `uk_ct`: start/end ordered, period cannot exceed 12 months.
   - `uk_income_tax`: must run from 6 April to 5 April of the following year.
   - custom regime: any non-empty regime code, with start <= end.
   Add or edit filing periods in the Year end pane; validation errors are
   shown inline (both client-side and from the API).
5. **Schema** — migrations 062 and 063 must be applied. See
   [Migration 063](#migration-063).

## Roles

| Action | Allowed roles |
|---|---|
| List periods, read review, read pack metadata, download pack files, list filing periods | `owner`, `admin`, `accountant` |
| Open/review/close/reopen a period, create/update filing periods | `owner`, `admin` |
| Change ARD / fiscal year start (entity PATCH) | `owner`, `admin` |

The chat-ui proxies forward the caller's session token to the API, which
enforces these roles. They never substitute a service account and never
return the token in a response. In `SANDBOX_MODE=1`, year-end writes are
refused locally by chat-ui with 403 `sandbox_read_only` before any upstream
call; reads still work.

## Close steps

1. **Open the Year end pane** (the tab next to Reports) with the company
   selected. The pane shows the legal type, accounting year start, ARD field
   (limited companies), and the existing periods for that company.
2. **Open or select a period.** Enter the year ending and click **Open
   period** (POST `/api/year-end/periods`). Re-opening an existing active
   period returns it; opening a year that was previously reopened creates a
   new close row with the next `pack_version`.
3. **Maintain filing periods** if needed (Add filing period / Edit). Each
   row shows whether it matches the selected period's accounting year.
4. **Review year.** Click **Review year** (POST
   `/api/year-end/periods/{id}/review`). The status moves from `open` to
   `review`; the response lists every check as blocking, warning, or passed.
   See [Review checks](#review-checks).
5. **Close year.** Click **Close year** to open the confirmation dialog.
   It shows the period, status, net profit/retained earnings when already
   recorded, and what closing will do. Confirm to POST
   `/api/year-end/periods/{id}/close`.
   - The API re-runs the review. Any failed blocking check returns 409
     `close_blocked` with `detail.blockers`; nothing is closed and any
     uncommitted approval state is discarded.
   - Otherwise it posts the closing journal (zeroing Revenue/Expense
     accounts into retained earnings), verifies the ledger, locks posting
     through `fiscal_year_end`, builds the accounts pack atomically, writes
     audit rows (`close`, `pack_generated`), and returns the closed period.
   - A successfully closed period has status `closed`, `closed_at`,
     `closed_by`, `net_profit_minor` and the pack version. The pane shows
     the closed status and lock date.
6. **Download the pack.** After close the pane loads the pack metadata
   (`GET /api/year-end/periods/{id}/pack`) and lists each file with size and
   SHA-256, a per-file **Download** link, and a **Download ZIP** link
   (`accounts-pack.zip`). Files are served download-only with their
   Content-Type and `Content-Disposition: attachment` header.

## Review checks

| Key | Severity | Passes when |
|---|---|---|
| `draft_journals` | blocking | No draft journals dated within the fiscal year |
| `migration_batch` | blocking | No staged migration batches remain |
| `prior_year` | blocking | Earlier closes are closed; if Revenue/Expense activity exists before the year start, a closed prior year ends the day before it |
| `retained_earnings` | blocking | The retained earnings account resolves |
| `filing_period` | blocking | A valid filing period exists; GB limited companies need `uk_ct`, GB sole traders/partnerships need `uk_income_tax`, and no invalid filing period exists |
| `unposted_documents` | warning | No draft invoices dated within the fiscal year |
| `open_reconciliations` | warning | No open bank reconciliation sessions |
| `open_vat_periods` | warning | No open VAT periods overlap the fiscal year |
| `fx_revaluation` | warning | No foreign-currency transactions in the fiscal year |
| `bank_reconciliation` | warning | Every active bank account has a closed reconciliation through year end |

Blocking checks prevent close (409 `close_blocked`); warnings are shown in
the checklist but do not prevent close.

## Approval policy

Close and reopen reuse the deployment's approval policy
(`ApprovalSettings.dual_approval_enabled`) and the system's owner/admin
users:

- **Dual approval enabled and another active owner/admin exists** (a
  distinct user from the caller): the first close/reopen call creates a
  pending approval request linked to the close and answers **409**
  `detail.type = "approval_required"` with `detail.approval_request_id`.
  The UI keeps the confirmation dialog open and shows "Awaiting second
  owner/admin approval" with the request id. A **second distinct owner or
  admin** opens the same company's Year end pane and clicks **Close year**
  (or **Reopen year**, re-entering the reason and typed confirmation) again;
  that second call approves the request and completes the action. The
  original requester retrying gets 403 `second_approver_required`.
- **Dual approval disabled, or no other active owner/admin exists**: the
  action completes on the first call. The approval request is recorded as
  single-level (with `solo_approver = true` when the actor is the only
  owner/admin).

Reopen uses the same two-call pattern with a `reopen` approval request; a
close approval cannot authorise a reopen (the request reason prefix is
checked).

## Accounts pack contents

One close builds one immutable pack (`pack_version`, starting at 1 and
incremented for a new close of the same year):

- `00-README.txt` — handoff notes, omitted optional sections and the
  not-statutory-accounts warning.
- `01-trial-balance.csv`
- `02-profit-and-loss.pdf`
- `03-balance-sheet.pdf`
- `04-general-ledger.csv`
- `05-journal-entries.csv`
- `06-chart-of-accounts.csv`
- `07-contacts.csv`
- `08-aged-receivables.pdf`
- `09-aged-payables.pdf`
- `10-bank-reconciliation.csv`
- `11-tax-summary.csv`
- `16-closing-journal.pdf`
- `17-working-papers.xlsx` (one tab per section)
- `18-filing-period-accounts.pdf` (filing period accounts, with CT
  apportionment where applicable and a provisional marker when the filing
  period extends beyond closed years)
- `manifest.json` — file list with content types, byte sizes and SHA-256
  hashes, pack version and metadata
- `accounts-pack.zip` — deterministic ZIP of all pack files

Optional working-paper slots `12-fixed-asset-register.csv`,
`13-inventory-schedule.csv`, `14-director-loans.csv` and
`15-other-working-papers.csv` have no source model in this release; the
README and manifest record them as omitted.

Pack files are download-only. There is no upload or push to an external
service. Closing-journal and reopen-reversal transactions are excluded from
Profit and Loss reports.

## Superseded packs and reopen

1. Only a `closed` period can be reopened, and only if it is the latest
   closed year for the company (`a later fiscal year exists; reopen the
   latest closed year first` otherwise).
2. Click **Reopen year**, enter a non-empty **reason**, and type `REOPEN` to
   confirm. The dialog calls POST `/api/year-end/periods/{id}/reopen` with
   `{"reason": "..."}`. The same dual-approval two-call flow applies.
3. On success the API:
   - reverses the closing journal and records `reversal_journal_id`;
   - moves the period lock back to the prior closed year (or clears it);
   - marks the existing pack superseded (`pack_superseded_at`) and sets
     status `reopened`, `reopened_at`, `reopened_by`, `reopen_reason`;
   - writes a `reopen` audit row with the reason.
4. The pack files are not rewritten or deleted. In the pane, a superseded
   banner appears and the pack remains downloadable for reference only:
   "Pack superseded ... do not file them."
5. To close the year again, open a new period for the same year ending; it
   receives the next `pack_version` and builds a new pack. The old close row
   and its superseded pack remain for audit.

## API endpoints

API routes (FastAPI, `/api/v1`):

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/year-end/periods` | Open or return a period (`entity_id`, `year_ending`) |
| `GET` | `/api/v1/year-end/periods?entity_id=` | List periods for an entity |
| `POST` | `/api/v1/year-end/periods/{close_id}/review` | Run review checks; `open` → `review` |
| `POST` | `/api/v1/year-end/periods/{close_id}/close` | Close, lock, build pack (approval policy applies) |
| `POST` | `/api/v1/year-end/periods/{close_id}/reopen` | Reopen with `{"reason": "..."}` (approval policy applies) |
| `GET` | `/api/v1/year-end/periods/{close_id}/pack` | Pack metadata (files, hashes, version, superseded) |
| `GET` | `/api/v1/year-end/periods/{close_id}/pack/{filename}` | Download one pack file |
| `GET` | `/api/v1/entities/{entity_id}/filing-periods` | List filing periods |
| `POST` | `/api/v1/entities/{entity_id}/filing-periods` | Create filing period |
| `PATCH` | `/api/v1/entities/{entity_id}/filing-periods/{filing_period_id}` | Update filing period |
| `PATCH` | `/api/v1/entities/{entity_id}` | Update `accounting_reference_date` / `fiscal_year_start` |

The chat-ui proxy mirrors them under `/api` (same methods/bodies/query
strings): `/api/year-end/periods`, `/api/year-end/periods/{id}/review`,
`/close`, `/reopen`, `/pack`, `/pack/{filename}`, and
`/api/entities/{entity_id}/filing-periods[/{filing_period_id}]`. Upstream
status and JSON detail pass through intact; pack file downloads stream bytes
with the upstream Content-Type and Content-Disposition. All require a valid
session cookie (`aa_session`) and forward the caller's token.

## Migration 063

`api/alembic/versions/063_year_end_audit.py` (revision `063`, down revision
`062`) creates the append-only `year_end_audit_events` table for close,
reopen and pack generation. It depends on the migration 062 year-end
foundation (`fiscal_year_closes`, `filing_periods`, `period_locks`,
`year_end_pack_files`).

Columns: `id`, `close_id` (SET NULL on delete), `entity_id` (RESTRICT),
`actor_id` (SET NULL), `action` (`close` | `reopen` | `pack_generated`),
`period_start`, `period_end`, `pack_version`, `pack_hash`, `reason`, `details`
(JSONB), `created_at`. Indexes cover `entity_id`, `close_id` and
`created_at`; a check constraint restricts `action` to those three values.

Apply on the deployment after deploying the code:

```bash
cd api
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m alembic current   # expect 063
```

Downgrade drops the indexes and the `year_end_audit_events` table.

## Troubleshooting

| Symptom | Likely cause and action |
|---|---|
| 409 `period_closed` (posting/transaction) | The effective date is on or before the company's `period_locks.locked_through`. Reopen the latest closed year (owner/admin, reason) to post a correction; the detail names the date locked through. |
| 409 `approval_required` | Dual approval is on and another owner/admin exists. This is expected on the first close/reopen call: share the `approval_request_id` in the dialog with a second distinct owner/admin, who must open the Year end pane and click Close year (or Reopen year with reason + typed `REOPEN`) again. Do not open a new period. |
| 403 `second_approver_required` | The same owner/admin tried to approve their own pending request. A second distinct owner or admin must perform the second call. |
| 409 `close_blocked` | One or more blocking review checks failed. The error detail has `blockers`; fix them (post/discard drafts, close prior year, fix filing period, resolve retained earnings account) and review again. |
| 404 `pack_not_built` | The close has no pack yet (close has not completed, or the wrong close id was requested). Packs are built atomically with close; check period status and `pack_version`. |
| 404 `pack_file_not_found` / `year_end_not_found` | Filename or close id does not exist for this company. Refresh the period list and pack metadata. |
| 422 `year_end_invalid` / `filing_period_invalid` | Year ending is not aligned to `fiscal_year_start`, or the filing period violates its regime rules (`uk_ct` > 12 months; `uk_income_tax` not 6 April–5 April). Correct the dates or ARD; the pane shows server messages inline. |
| 409 `invalid_close_state` | The action is not allowed in the current status (for example closing a closed/reopened period, or reopening a year while a later fiscal year exists). Reopen the latest closed year first. |
| 409 `fiscal_year_locked` | `fiscal_year_start` cannot change once a fiscal-year close row exists. Reopen/delete is not supported; restore via a new company or leave the existing start. |
| 403 `forbidden` | The signed-in role cannot perform the action. Close/reopen/filing writes require `owner` or `admin`; `accountant` can read periods and pack. |
| 403 `sandbox_read_only` | The UI is running with `SANDBOX_MODE=1`; year-end writes are disabled in the live sandbox. Reads still work. |
| 502 `upstream_unreachable` | chat-ui could not reach the accounting API. Check the API service and `API_BASE_URL`. |
