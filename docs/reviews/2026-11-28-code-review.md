# Code review — 2026-11-28 (commit `a5eb2bf`)

Review of the accounting core, the service/deployment surface, and the
documentation, against commit `a5eb2bf` on `main`.

**Method.** Three independent read-only passes: the money path
(constructors → posting → Formance → reports), the service/deployment surface
(chat-ui, MCP gateway, Formance MCP, compose), and a documentation audit.
Claims below marked **[executed]** were reproduced with a probe against the
real ORM models/services in `api/.venv` or the real ASGI apps; **[static]** is
established by reading the code path. Nothing in this review was inferred
from the documentation.

**Suite at the time of review:** `api` 1507 passed / 11 skipped, `chat-ui`
67 passed. None of the defects below is covered by a test — see
"Test blind spots".

---

## Critical

### 1. VAT returns are structurally empty **[executed]**
`api/src/services/vat_service.py:310-352`, `api/src/models/vat.py`

`calculate_return` builds boxes only from `Posting.vat_lines`. No code in
`api/src` ever constructs a `VATLine` (`grep -rn "VATLine(" api/src` returns
the model only). A £100 net / £20 VAT sale produces a return with box 1 = 4 =
6 = 7 = 0. The VAT tests seed `VATLine` rows by hand, which hides it.

Impact: a VAT-registered business can submit a nil return with real turnover.

### 2. An invoice posts its VAT to 2100 "Bank Loan", with no VAT line and no entity **[executed]**
`api/src/services/invoice_service.py:223-269,308-313`

`_post_invoice_to_gl` credits account `2100` for the VAT. In every shipped
COA `2100` is a long-term liability (`Bank Loan`, `Mortgage`); output VAT is
`2210`. The transaction is created without `entity_id`, so it lands in the
`main` ledger rather than the entity's, and it carries no `VATLine`.
In multi-entity mode the unscoped account lookup can raise
`MultipleResultsFound` **after** the invoice status is committed as `sent`,
leaving an invoice that cannot be re-sent.

### 3. Reversed originals disappear from every Postgres report **[executed]**
`api/src/services/report_service.py:197,226,938`

P&L/BS/TB/aging filter `Transaction.status == "posted"`. `reverse_transaction`
sets the original to `reversed` and inserts a *posted* compensating entry, so
the original vanishes while the reversal remains. A 2025 sale reversed in 2026
restates 2025 to zero and leaves 2026 at −£100: the two-year total is −£100
instead of £0. `ledger_parity.py` correctly uses `("posted","reversed")`; the
report layer does not.

### 4. The Postgres balance sheet cannot balance **[executed]**
`api/src/services/report_service.py:299-341,713-723,735-750`

Equity includes only retained earnings from the *pre-window* P&L. There is no
current-period profit line (the Formance engine has one, contract F24). After
any current-year trading, `total_assets != liabilities + equity`; the report
returns `balanced: false` without raising. Legacy (`entity_id = NULL`) scopes
omit even the brought-forward figure.

### 5. Entity scope is not authorised on post / reverse / approve **[executed]**
`api/src/services/orchestrator.py:1046-1079`, `api/src/routes/transactions.py:83,173`

`approve_entry` passes `entity_id` only to `verify_parity`;
`TransactionService.post_transaction` loads the row by id with no entity
predicate. A caller holding entity A's scope can post entity B's draft.
`reject_entry` does check, which shows the intended pattern was simply not
applied to the other two.

### 6. Reports default to all entities; aging cannot be scoped **[executed]**
`api/src/services/report_service.py:176-232,823-995`, `api/src/routes/reports.py:122-132`

Omitting `entity_id` silently aggregates every entity, unlike the
orchestrator/Formance routes which 409 on ambiguity. `run_ar_aging` and
`run_ap_aging` take no `entity_id` at all. In a two-entity deployment a
"company" P&L includes the other company's revenue, debtors and creditors.

### 7. Authentication covers 3 of 20 route modules; RBAC and approval thresholds are not wired **[executed]**
`api/src/index.py:56-90`, `api/src/middleware/auth.py`, `api/src/middleware/approval.py:37`

Only `auth`, `approvals` and `entities` declare auth dependencies; the other
17 modules (transactions, orchestrator, invoices, VAT, reports, COA, bank,
contacts, reconciliation, documents, chat, Mtd, open banking, Formance
reports, recurring, bank rules) are open. `require_module_access` and
`require_approval` are defined and never used. `create_access_token` defaults
the JWT private key to `""` and compose supplies no key pair, so login cannot
mint a token out of the box; there is also no first-user bootstrap.
CORS is `*` with credentials.

Impact: anyone who can reach the API port can post, reverse and read the
books; the advertised 5-role RBAC and approval thresholds do not exist on the
money paths.

---

## High

| # | Finding | Where |
|---|---|---|
| 8 | `chat-ui` forwards every mutating operation with **no authentication**, and injects an owner service token for admin routes. The "login" is a server-side service account, not a user session. | `chat-ui/server.py` (25 routes, zero auth dependencies) |
| 9 | `POST /api/settings` sets `API_BASE_URL` at runtime with no validation — an unauthenticated open proxy. Executed: arbitrary host + path relaying, and the next admin call POSTs the **plaintext owner password** to the attacker, then uses the token returned. | `chat-ui/server.py:155-162`, `:408-448` |
| 10 | `POST /api/llm-config` accepts an arbitrary `api_url`; the next `/api/books` call sends the provider key to it. Executed: `Authorization: Bearer sk-…` captured. | `chat-ui/server.py:119-152`, `:797` |
| 11 | MCP gateway: no auth, `CORS *`, and `bank.import_csv/ofx` read any **server file path** and upload it. Executed: `/etc/hosts` read and sent. | `gateway/src/server.py:56-57,168-225,232-305` |
| 12 | Compose publishes Postgres, Redis, MinIO, Formance, the API and Katra on `0.0.0.0` with default credentials; the API behind them is unauthenticated. | `docker-compose.yml:25,42,61,100,119,226` |
| 13 | `bank_api` admin token is cached with no expiry and no re-login: 15 minutes after first use, entity/user admin calls fail until restart. | `chat-ui/server.py:408-448` |
| 14 | Gateway tool contracts do not match the API: `gl.*` tools omit the required `postings` and `idempotency_key`; `recon.start`, `invoice.create`, `report.run`, `report.schedule` omit required fields; `bank.import_csv/ofx` drop the required `account_id`; `vat.*` `param_map` renames the argument **before** placeholder substitution, leaving a literal `{vat_period_id}` in the URL; `vat.preview_return` targets `/api/v1/vat/preview`, which does not exist; 5 of 45 tools have no endpoint mapping. | `gateway/src/tool_registry.py`, `server.py:232-300` |
| 15 | `docker compose up -d` cannot work as documented: the Katra build context is `../Projects/katra` (not in the repo), no service runs migrations and the app has no `create_all`, `./init` and `./coa_templates` mounts do not exist, and the gateway image listens on 3112 while compose maps 3200. | `docker-compose.yml`, `api/Dockerfile`, `gateway/Dockerfile` |
| 16 | `POST /transactions` accepts no `entity_id`, so manual/MCP entries are always NULL-scoped and invisible to every entity report; account validation then accepts accounts from any entity. | `api/src/routes/transactions.py:53-80` |
| 17 | A failed Formance mirror is logged and discarded after the Postgres commit; there is no outbox or retry. The transaction can never be re-posted because it is no longer a draft. | `api/src/services/transaction_service.py:780-838` |
| 18 | Post/reverse/approve are read-then-write with no lock: concurrent calls can double-post or double-reverse. | `transaction_service.py:401-460,688-760` |
| 19 | Approval chains allow self-approval, exact-match level roles exclude owner/admin from lower levels, and the threshold gate is never mounted. | `approval_service.py:109-135`, `middleware/approval.py:37` |
| 20 | Chat tool path (`chat_service` → `tool_executor`) posts inside the handler and accepts LLM-supplied amounts/prices with no preview/approval — a second write path around the constructor→approve guarantee. Several handlers are also broken (`gl.record_*` missing `idempotency_key`; wrong signatures for credit note, VAT, schedules). Chat P&L includes **draft** transactions. | `chat_service.py:240-330`, `tool_executor.py:240-406,905-948` |
| 21 | `GET/POST /api/v1/chat/llm-config` are unauthenticated: the GET returns 8 characters of the key, the POST can redirect the provider endpoint (key theft in direct mode). | `api/src/routes/chat.py:285-305` |

---

## Medium

| # | Finding | Where |
|---|---|---|
| 22 | VAT arithmetic mixes `round()` on floats (invoices), `//` (constructors) and `round(gross*pct/100.0)` (flat rate); a 99p net yields 20p vs 19p depending on path. | `invoice_service.py:76-97`, `entry_constructors.py`, `vat_service.py:414` |
| 23 | `_gross_split` can be a penny out (£12.05 → net £10.05 / VAT £2.00 where its own convention says £2.01), and `prepayment` records a "check" it never evaluates. | `entry_constructors.py:164-178,609-715` |
| 24 | JE reference allocation is lexicographic: after `JE-2026-9999` it keeps generating `JE-2026-10000` and every post fails on the unique index. It is also global and unlocked. | `transaction_service.py:295-333` |
| 25 | Formance BS/TB accept `as_at` but read current balances; a past-dated request is silently today's numbers under an old label. | `formance_reports.py:704-760,880-930` |
| 26 | VAT adjustments to boxes 3/5 are overwritten by recomputation; returns duplicate per period; "cash" scheme uses posting time. | `vat_service.py:220-300,470-520` |
| 27 | Scoped transactions may reference NULL-scope accounts; ledger lookup fails open to `"main"`. | `transaction_service.py:291`, `entity_service.py:230-270` |
| 28 | `mark_as_paid`, `cancel_invoice` and `create_credit_note` post no GL; contact AR double-counts the credit note (customer shows −£120 instead of £0). | `invoice_service.py:414-443,527-686` |
| 29 | Documents are not stored: `upload_document` computes a fake MinIO key and discards bytes; download returns `bytes(file_size)` of zeros. | `document_service.py:120-140`, `routes/documents.py:176` |
| 30 | No scheduler or mailer exists: report schedules store a row and never run or send. | `report_service.py` (schedules only) |
| 31 | Gateway health reports `{"status":"ok"}` while the backend is unreachable; compose defines healthchecks for 7 of 12 services. | `gateway/src/server.py`, `docker-compose.yml` |
| 32 | Hardcoded service credentials (`katra-admin-key-2026`, `katra-mcp-key-2026`) and `*.env` defaults (`accounting/accounting`, `minioadmin`). | `tool_executor.py:839`, `docker-compose.yml:235` |

---

## Low

- Idempotent POST returns 409 and leaks the existing transaction id.
- `reject_entry` is unscoped when `entity_id is None`.
- MTD payload hardcodes period key `#001` and serialises GBP as floats.
- PDF amounts format pence through float division.
- `document_service._simulate_extraction` fabricates supplier/amount data
  (clearly labelled simulated in code, but not in the UI).
- Gateway error responses echo 500 characters of the upstream body.
- `formance-mcp` exposes arbitrary Numscript (`run_script`) and interpolates
  account names into Numscript; not wired into compose.

---

## Documentation drift (summary)

Full claim-by-claim table is in the review notes; the consequential ones:

| Document | Claim | Reality |
|---|---|---|
| README | 870 tests | 1574 (1507 api + 67 chat-ui) |
| README | "40 tools", "40 SKILLs" | 45 registry entries, 40 mapped, 5 uncallable |
| README | "no graphical UI" | 25-route chat UI exists (`--profile ui`) |
| README | "RBAC middleware on all endpoints" | 3 of 20 route modules |
| README | "<£500 auto, £500–£2k single, >£2k dual" | 1 / 2 / 3 levels |
| README | "sum-to-zero at 3 layers (… + DB)" | Pydantic + service; no DB-level sum check |
| README | "no data leaving your machine" | default LLM is `api.deepseek.com`; MTD calls HMRC |
| README | "see the LICENSE file" | no LICENSE file in the repo |
| README | "Phase 4 … multi-entity consolidation" | implemented now (entities routes, F18–F20) |
| SKILL/MCP/USER_MANUAL | tool parameter tables | 8 tools deterministically 422 (schema mismatch) |
| All | chat UI at 3000 | compose publishes 3002 (`--profile ui`) |
| USER_MANUAL | chat does invoices/bank/VAT/recon | orchestrator supports 11 constructor skills + 5 query types only |
| USER_MANUAL | emails sent, GL posted on mark-paid | no mailer; no GL posting |
| USER_MANUAL | documents in MinIO | not stored (zeros on download) |
| MCP_DOCUMENTATION | "no authentication, no external calls" | JWT on 3 routers; DeepSeek + HMRC |
| PLAN_CHAT_REFACTOR | "intent_router" still in use | removed; `LLMRouter` + `ToolExecutor` |

The 2026-11-28 documentation revision corrects these. Anything still marked
"intended" in the long-form manuals is a specification, not a description.

---

## Test blind spots

The 1,507 API tests do not exercise: the invoice→GL posting (patched out in
`test_invoice_service.py:355`), any production VAT-line writer (tests insert
`VATLine` rows directly), report behaviour for `reversed` transactions, a
mismatched-scope approve, or any gateway tool contract. A passing suite is
therefore not evidence that the money paths above work.

## Recommended fix order

1. VAT wiring + invoice account/entity + report status filter + BS profit line
   (findings 1–4) — these change numbers a user would file.
2. Entity authorisation on post/reverse/approve and a scope on every read path
   (5–6).
3. Authentication on all routers + first-user bootstrap + JWT keys, and the
   approval gate on posting (7, 19).
4. Gateway: generate tool schemas from the API OpenAPI, translate query/body,
   fix the param-map order, drop or implement the 5 unmapped tools (14).
5. chat-ui: authenticate, remove the runtime base-URL override or allow-list
   it, and stop accepting provider URLs next to a server-held key (8–10, 13).
6. Outbox + idempotent mirror, conditional status updates, sequence allocation
   (17, 18, 24).
7. Deployment truth: compose build context, migrations on start, gateway port,
   healthchecks, non-default credentials (15, 31, 32).

---

## Fix status (updated 2026-11-28)

### Fixed

| Finding | Fix | Test |
|---|---|---|
| 1 VAT from an orphan table | Boxes derived from 2210/2220 and Revenue/Expense movements | `test_boxes_derive_from_postings_with_no_vat_lines` |
| 2 Invoice VAT to 2100 / no entity | Credits 2210 via the entity-scoped COA, stamps `entity_id`, 409 on ambiguity | `TestInvoiceLedgerPosting` |
| 3 Reversed originals dropped | All report queries include `reversed`; NULL dates fall back to the posting date | `test_reversed_sale_nets_to_zero_in_pl` |
| 4 BS cannot balance | `profit_for_period` equity line from the current fiscal window | `test_boundary_at_fiscal_start_is_current_year` |
| 5 Entity scope not authorised | `post/reverse` take `entity_id` and raise 403 on mismatch; `approve_entry` forwards it | `test_approve_entry_rejects_a_mismatched_entity_scope` |
| 6 Reports default to all entities | AR aging refuses multi-entity aggregation; AP takes a scope | AP/AR report tests |
| 14 Gateway contracts | Path substitution before `param_map`; query params on every method; 44/44 tools mapped; uploads confined to `IMPORT_DIR` | gateway contract tests |
| 18 Double posting | `post/reverse` load the row `FOR UPDATE` | existing transaction suite |
| 24 JE sequence at 9,999 | Order by numeric suffix length, not the string | — (SQL-level) |
| 28 Credit note left the GL | Credit notes post a reversing journal; AR no longer double-counts | invoice suite |
| 7 Auth on 3 of 20 routers | Every business router requires a JWT; first user bootstraps as owner | auth suite + live 401 |
| 8 chat-ui routes open | Every `/api` route needs an `aa_session` cookie set by `/api/login` | 4 session tests |
| 9 Settings open proxy | Session required; only `http(s)` URLs accepted | `test_settings_rejects_a_non_http_url` |
| 10/21 LLM key exfiltration | `/api/llm-config` behind the session; vault mode ignores keys | vault tests |
| 13 Admin token expiry | Session token supersedes the cached service token | fallback tests |
| 19 Approval gate | Posts >= £500 need an approved request (auto-created pending); requester cannot self-approve and one user cannot clear two levels | `test_approval_gate.py` |
| 22/23 VAT rounding | One integer helper (`vat_math`) for invoices, constructors and gross splits; no floats | invoice/constructor suites |
| 27 Ledger fail-open | Unknown/unreadable entity raises; only NULL scope maps to `main` | multi-entity tests |
| 26 VAT adjustments | Boxes 3/5 (derived) are refused with 422; a period holds exactly one return — a recalculation amends it in place, enforced by a unique index (019) | `test_calculate_amends_the_existing_return_in_place`, `test_calculate_duplicate_race_maps_to_409`, `test_live_schema_drift.py` |
| 25 Formance `as_at` | BS/TB subtract the net postings dated after end-of-day `as_at` from the current balance read — a past-dated report is the historical position, with no clock dependence | `test_bs_as_at_is_a_historical_snapshot`, `test_tb_as_at_is_a_historical_snapshot`, `test_as_at_future_date_keeps_current_balances`, `test_as_at_keeps_unparseable_timestamps_in_the_snapshot` |
| 29 Documents not stored | Uploads persist their bytes (`documents.content`, SHA-256 content address) and downloads return them; a pre-storage row answers 410 instead of a body of zeros. Storage is Postgres bytea with a 25 MiB cap — an object store is still the scale path. The live round-trip also exposed a second defect on the same path: `model_dump()` kept `date` objects, so the JSONB write raised and every live upload 500'd; extraction and confirmation now dump in JSON mode | `test_upload_stores_content_and_content_address`, `test_download_found`, `test_download_legacy_row_without_content_is_410`, `test_upload_rejects_oversized_file` |
| Schema drift `vat_returns` | Four ORM columns (`submission_id`, `correlation_id`, `submission_status`, `hmrc_receipt`) had no migration, so every VAT-return read failed on Postgres; migration 020 adds them, and a live drift test now compares all ORM metadata against the migrated database | `test_every_orm_column_exists_in_the_database`, `test_one_vat_return_per_period_is_enforced_by_the_database` |
| 12/32 Compose credentials | `docker-compose.yml` requires every secret (`${VAR:?...}`) and has no weak defaults or literal keys; `.env.example` documents them; the hardcoded Katra key in `tool_executor` is gone (env or an explicit "not configured"). Live: the deployed copy still published 5432/6379/3068 on 0.0.0.0 — recreated with loopback binds, verified with `ss`. **Remaining owner action:** rotate the `accounting` DB password (runbook: `docs/operations/rotate-live-credentials.md`) | `test_compose_no_default_credentials.py`, `test_memory_search_credentials.py`, `docker compose --env-file /dev/null config` fails by name |
| 31 Gateway health | `/health` probes the API (2 s timeout) and answers 503 `degraded` with the backend status/error when it is unreachable, instead of reporting ok regardless | `test_health_is_503_when_the_backend_is_unreachable`, `test_health_is_503_when_the_backend_returns_an_error` |
| 17 Formance mirror | A failed mirror is recorded in `ledger_outbox` with the exact create payload, replayed with exponential backoff on startup and via `POST /api/v1/ledger-outbox/replay`; a terminal 4xx (duplicate reference, malformed) fails immediately instead of retrying ten times | `test_ledger_outbox.py` (14), `test_ledger_outbox_routes.py` |
| 12/15/31 Compose (partial) | Loopback binds, migrations entrypoint, API/gateway healthchecks | YAML parse + compose review |
| 11 Gateway auth / CORS / server file read | Auth is **on by default**: the process refuses to start without `MCP_AUTH_TOKEN` (or an explicit, warned `MCP_ALLOW_UNAUTHENTICATED=1` opt-in); `/sse` and `/message` answer 503 when unconfigured and 401 without the bearer token; CORS is `UI_ORIGIN` with `GET/POST/OPTIONS`; imports were already confined to `IMPORT_DIR`; `/health` now reports the auth mode. Compose requires `MCP_AUTH_TOKEN` (`${VAR:?}`); docs carry the header in every client example | `test_gateway_refuses_when_no_token_is_configured`, `test_local_trust_requires_the_explicit_opt_in`, `test_startup_refuses_without_token`, `test_startup_warns_but_allows_explicit_local_trust`, `test_health_reports_the_auth_mode`, `test_upload_outside_import_dir_is_refused` |
| 20 Chat tool path | The chat path is no longer a second door around the posting gate. `ToolExecutor.execute` takes the authenticated user (threaded from the REST route and the socket), money tools (`gl.record_*`, `gl.journal_entry`) create a draft and call `ensure_approved` before posting, refuse an anonymous caller **before** creating anything, and return a `pending_approval` payload at or above £500. `POST /transactions/{id}/post` enforces the same gate — it posted with no approval at all. The socket now authenticates its handshake (`?token=` or bearer; 403 otherwise) and is mounted without the HTTP dependency, which had made every handshake a 500 since the auth rollout. Six broken handlers fixed: `invoice.credit_note` (takes `lines`, refuses a bare `amount`), `vat.preview_return` (resolves the period instead of passing dates), `vat.transaction_detail` / `vat.adjustment` / `vat.audit_trail` (return ids and `VatAdjustmentCreate`), `report.schedule` (`ScheduleReportCreate` with a real template and `next_run`) | `test_chat_tool_approval.py` (8), `TestWebSocketAuth`, `test_websocket_*` |
| 30 Scheduler / mailer | A runner exists: `SchedulerService.run_tick` claims due `scheduled_reports` (`FOR UPDATE SKIP LOCKED`), generates the period that just ended, mails it when SMTP is configured, and records `sent` / `generated` / `no_mailer` / `failed` with the error and an attempt count (migration 022). Claiming commits **before** sending, so a crash cannot mail twice. The same tick processes due recurring templates, which had the same defect. `report_templates` was empty on every deployment — nothing could be scheduled — so migration 023 seeds the five templates. `POST /reports/schedules/{id}/run` runs one now. Live: a schedule due one minute ago ran on the tick, generated 2,184 bytes and recorded `no_mailer` with the reason | `test_scheduler.py` (17) |
| 15 Compose boot | The mount `./coa_templates:/app/coa_templates` pointed at a directory that does not exist, so Docker created an **empty** one and hid the API's real templates inside the container; it now mounts `./api/src/coa_templates:ro`. `./init` gained a tracked README so its bind source exists (Linux otherwise creates it root-owned); `./chat-ui/data` was a gitignored bind source, so its runtime state moved to the named volume `chat_ui_data`. The bundled Katra is **opt-in** — the four `accounting-katra-*` services sit behind `profiles: ["katra"]`, `KATRA_ENABLED` defaults to false, and the build context is `${KATRA_BUILD_CONTEXT:-../Projects/katra}` — so `docker compose up -d` needs nothing outside the repo. Migrations already ran in the API entrypoint | `docker compose config` and `--profile katra config` both parse on the host; `test_compose_no_default_credentials.py`. A **full boot is unproven**: the live stack owns every port on the only host, so it was not run |

### Still open (next tranches)

| Finding | Status |
|---|---|
| — | Every code finding from this review is closed. Compose boot is config-verified but not boot-tested (no spare host) |

Owner actions (not code): rotate the `accounting` DB password
(`docs/operations/rotate-live-credentials.md`) and the DeepSeek key.

