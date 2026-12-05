# Agentic Accounting — LLM-native double-entry accounting for UK, US and EU small businesses

A self-hosted accounting backend for sole traders, solopreneurs, digital traders, eComm brands and companies in the
**UK, the US and the EU**. A company's country decides its legal types, chart
of accounts, reporting framework, tax system and currency; the company keeps
**one base currency** (GBP, USD or EUR) and may record **foreign-currency
documents** at an explicit transaction-date rate, with realised settlement
differences and period-end revaluation (F64-3). Every operation is an HTTP
endpoint; **44 of the 153 API operations** are also MCP tools, so an LLM agent
can run most of the books; a small chat UI covers the same ground for a human.

Money is **integer minor units** (pence/cents) everywhere. Double-entry is
enforced by validators and by the posting service before insert — see
[What is actually enforced](#what-is-actually-enforced) for the limits.

**New here?** [`FEATURES.md`](FEATURES.md) is a one-page table of what this
system can do, where to do it, and — just as important — what it cannot do yet.

If you install and you like the new accounting experience, please leave a github STAR, thank you.

---

## Project status (2026-11-30)

This repository is **functionally complete for the documented scope, but not
certified**: the known hardening gaps are listed below, and
[`docs/COMPLIANCE.md`](docs/COMPLIANCE.md) states what may and may not be
claimed in each region. A full review is in
[`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md).
The short version:

| Area | State |
|---|---|
| Multi-jurisdiction (F63) | Implemented and deployed: Add Company is country-driven for **GB, US, DE, FR, IE and NL** — country → legal types → framework → currency → tax registration → accounting basis → fiscal year. The form fills framework and legal type from the profile; the raw API requires both for non-GB entities (only currency, tax system and fiscal year default). Migrations **036–038** (`jurisdiction_and_tax`, `legal_types_per_jurisdiction`, `line_jurisdiction`). 11 charts (8 UK + `us_llc_accrual`, `us_c_corp_accrual`, `eu_generic_ifrs`), resolved **server-side** from country + legal type + registration when the client omits `template_name`; the chart is preflighted before the company row is created, though a later setup failure can still leave an entity without books |
| Compliance queue (F64) | **Implemented and deployed** (F64 landed at schema 046; head is now 052): cash-basis P&L (F64-1); EN 16931 e-invoice export — UBL 2.1 and Factur-X/CII — with **official XSD + Schematron validation** (vendored artefacts) and a hybrid Factur-X PDF (F64-2a–2d); supplier e-invoice import (F64-2b); a foreign-currency ledger with explicit rates, settlement differences and period-end revaluation for **both AR and AP** (F64-3a–3c-2). Cash-basis **balance sheet and aging stay refused** until their cash semantics are designed |
| Tax records | Integer **basis points** (8.25% = 825), 17 default rates in `tax_jurisdictions` (GB 20/5/0/exempt; US OH/CA/NY/TX/FL/WA blended state+local; DE 19/7/0/exempt; FR 20%; IE 23%; NL 21%), seeded at API boot since F64-2e and idempotent — the seed never overwrites an edited row. These are defaults, not tax advice |
| Sales tax and VAT returns | `GET /api/v1/tax/sales-tax-return` (collected tax by jurisdiction from posted invoices, credit notes netted, zero rows for registered states with no sales, one "no jurisdiction" row for exempt sales), `POST …/remit` drafts DR 2200 / CR bank without posting, `GET /api/v1/tax/vat-summary` (output tax by rate, input VAT from 2220, net payable). Each refuses the wrong tax system with 409 |
| Double-entry engine, COA, contacts, transactions, invoices, bank import, reconciliation, VAT records, UK MTD submission, reports, multi-entity scoping | Implemented; unit- and integration-tested. MTD is a real HMRC client (test API by default) with MVP limits: the period key is hardcoded `#001`, the UK gate checks the active entity, and the digital-link check is arithmetic |
| Formance mirror + parity checker | Implemented; live suite passes against Formance v2.3.21 |
| Chat UI (`chat-ui/`) | Implemented: entity switcher, COA/contacts/accounts admin, chat with a **per-company transcript**, plain-English books, invoices (draft → approve → PDF/send, correctable in place), Financial Reports, collapsible panes, and in-app bug reporting. The server keeps an append-only, hash-chained audit of every orchestrator turn, linked to the draft it produced |
| MCP gateway (`gateway/`) | 44 tools over SSE, every one executed by the API's own `ToolExecutor` (`POST /api/v1/tools/execute`) — the chat's implementation, not a REST guess. Auth is fail-closed (`MCP_AUTH_TOKEN`); money tools run as the gateway's API user and pass the posting gate |
| Authentication | **Enforced everywhere.** Every business router requires a JWT; the chat UI has a session login; the MCP gateway requires `MCP_AUTH_TOKEN` and refuses to start without it; the chat socket authenticates its handshake. The entities router has exactly **one** public route — `GET /api/v1/entities/setup-options`, which the Add Company form loads before any other entity call; `GET /api/v1/entities` and every other entity route still require a JWT |
| Posting gate | **Enforced on four paths, not every one** — `POST /api/v1/transactions/{id}/post` (via `ensure_approved`), the orchestrator approve, the chat `gl.*` tools and `POST /invoices/{id}/approve`. At or above the 500 threshold (in the company's currency) a draft needs an approved request. A book explicitly declared **single-signer** (the sandbox trial, `SANDBOX_MODE=1`) records the requester's own decision as `self_authorised` — one signer, never an automated zero-signer approval. Reconciliation `create_and_match`, invoice credit notes, the invoice cancel reversal and recurring processing post directly and are **not** gated (known gap, pre-existing) |
| VAT to the ledger | Wired: return boxes derive from the 2210/2220 and Revenue/Expense movements, so a filing reflects the ledger. A US invoice credits **2200 Sales Tax Payable** instead (never recoverable); a VAT invoice credits 2210 |
| Reports | Reversed originals are included, so a reversal nets to zero; the Postgres balance sheet carries current-period profit and balances. Line **wording follows the framework** (uk-gaap Turnover / us-gaap Revenue / IFRS Revenue) with identical numbers; a **cash-basis** company's P&L is computed from settled cash (the accrual column and the realisation trail are shown beside it); its balance sheet and aging are still refused with 409 (their cash semantics are not designed yet), while the trial balance stays available on both bases |
| Invoice generation | The seller's own identity prints on the PDF, taken from the entity, under the jurisdiction's labels — Company No/VAT (GB), EIN (US; a state sales-tax permit number is not captured), Registration No/VAT ID (EU), each line only when the value exists; the invoice is **refused** rather than printed with a wrong company |
| Invoice approval | An invoice's DR/CR goes through the approval gate (approve → posted → download/send); its credit note and cancel reversal do not. `send` no longer posts; it archives the copy it issues |
| In-app bug reporting | A 🐞 button in the topbar captures notes, console lines, failed requests (with a bounded redacted error detail), the commit, the chat session id and a screenshot; the buffer survives a reload. Every report is **triaged before publication** (a deterministic pre-screen plus JEV) — note the JEV call itself sends the notes and up to 4,000 characters of console to OpenRouter. A quarantined or held report is published nowhere. `DISABLE_EXTERNAL_EGRESS=true` forbids that call entirely (see [Air-gapped operation](#air-gapped-operation-disable_external_egress)) |
| Automated bug fixing | A worker picks up `auto-fix` issues every 30 minutes (oldest first), fixes one in its own clone and opens a **pull request a human merges** — there is no code path that pushes to `main`. It asks the agent to run both suites; it does not run or gate them itself |
| Approvals on a single-user book | A request no one else can decide is **decided and recorded** (`self_authorised`, one signer), instead of stranding the entry. A sandbox/trial book is single-signer by declaration (`SANDBOX_MODE=1`), not by counting user rows. Below the threshold the mode is `not_required`: no request exists |
| Documents | Uploaded bills are stored in Postgres with a SHA-256 content address (25 MiB cap); a bill's supplier number is kept and a second entry of the same bill is refused |
| Document storage | Uploaded files are stored; every invoice **sent since F53** has an archived copy of the PDF it issued, and downloads return the bytes. A sent invoice with no archive answers 409 `invoice_pdf_not_archived` |
| Schedules, email | A runner ticks every 60 s, runs due report schedules and recurring templates, and mails reports through SMTP **or AgentMail via the capability broker** (the inbox key stays in the vault) — recording `sent` / `generated` / `no_mailer` / `failed` |
| `docker compose up` | **Needs `.env` secrets and a first owner** — use the [agent installation skill](.agents/skills/ledger-chat-install/SKILL.md) or [Running with Docker](#running-with-docker) |

Do not put real books in this without reading the review first.

## Agent installation skill

If you are an AI coding agent (Kolega-Code, Claude Code, Codex, Hermes,
OpenClaw, OpenCode, …), start with
[`.agents/skills/ledger-chat-install/SKILL.md`](.agents/skills/ledger-chat-install/SKILL.md).
It is the verification-first quick start: `.env` secrets, JWT keys, the first
owner, the UI, the MCP gateway, optional Katra memory, verification and safe
teardown. Claude Code discovers the same file through
`.claude/skills/ledger-chat-install/SKILL.md`.

The root [`SKILL.md`](SKILL.md) is a different document: the generated MCP tool
contract for the 44 tools, not the installer.

---

## Architecture

```
                    ┌──────────────┐        ┌──────────────┐
   MCP agent ──────►│ mcp-gateway  │───────►│              │
   (SSE :3200)      │ 44 tools     │        │ accounting-  │      ┌──────────────┐
                    └──────────────┘        │ api          │─────►│ Formance     │
                    ┌──────────────┐        │ FastAPI      │      │ ledger :3068 │
   Browser ────────►│ chat-ui      │───────►│ 155 ops      │      └──────────────┘
   (:3002)          │ :3000        │        │ :8000        │      ┌──────────────┐
                    └──────────────┘        └──────┬───────┘─────►│ Postgres     │
                                                   │              └──────────────┘
                                                   └─────────────►│ Redis, MinIO │
                                                                  └──────────────┘
```

| Service | Container port | Host default | Notes |
|---|---|---|---|
| `accounting-api` | 8000 | `${API_PORT:-8000}` | FastAPI, 159 operations |
| `mcp-gateway` | 3200 | `${MCP_PORT:-3200}` | SSE transport, 44 mapped tools |
| `chat-ui` | 3000 | `${UI_PORT:-3002}` | only with `--profile ui` |
| `postgres` | 5432 | 5432 | app database |
| `redis` | 6379 | 6379 | chat state |
| `minio` | 9000 / 9001 | 9000 / 9001 | object store (not used by documents yet) |
| `formance-ledger` | 3068 | `${FORNANCE_PORT:-3068}` | double-entry engine + reports |
| `formance-postgres` | — | — | Formance storage |
| `accounting-katra-server` | 3113 / 9013 | same | MCP + HTTP API |
| `accounting-katra-{mongo,redis,minio}` | — | — | Katra backing services |

Twelve services in total in `docker-compose.yml`. The **live** deployment on
thebrick does not use compose for the app: the UI runs on `3000` and is
published over HTTPS on `:4443` (see
[`docs/operations/live-deployment.md`](docs/operations/live-deployment.md)),
because a plain-HTTP page makes Chrome block the invoice PDF download.

---

## What is actually enforced

- **Integer minor units.** No float is accepted for a money amount in the
  transaction, invoice or VAT models — pence/cents/cent, kept in the same
  integer columns. VAT arithmetic goes through the integer basis-point helpers
  (`api/src/services/vat_math.py`); the one float field is a VAT period's
  flat-rate *percentage*, not an amount.
- **One base currency per company; explicit FX.** Postings are always in the
  entity's base currency. A foreign document carries an explicit
  transaction-date rate (`exchange_rate_e8`, never defaulted, never fetched);
  the journal is translated at that rate, settlement realises the difference
  against a caller-supplied base cash amount, and a period end retranslates
  open items at a caller-supplied closing rate. There is no rate feed, no
  cross-company conversion and no inferred rate.
- **Balanced entries.** `TransactionCreate` validates debits == credits and
  rejects zero/negative totals; `post_transaction` re-checks before insert.
  There is **no database-level sum-to-zero trigger**, so the "three layers"
  claim in older docs is two layers in practice.
- **Immutable postings.** Journal entries are append-only; corrections are
  reversals.
- **Formance parity.** `ledger_parity.py` compares Postgres and Formance
  exactly, including duplicate rows and foreign addresses.

---

## Features

**Implemented and tested**

- Chart of accounts: **11 templates** — the 8 UK ones (sole trader, limited
  company, partnership, micro-entity, property landlord, …) plus
  `us_llc_accrual`, `us_c_corp_accrual` and `eu_generic_ifrs` — 4-digit
  categories, VAT rate metadata, per-account CRUD and drill-down. When the
  client omits `template_name`, the template is resolved **server-side** from
  country + legal type + tax registration; an explicit `template_name` is
  accepted if the file exists, so a script can still choose a chart.
- Accounting advice (F69): a complex accounting question — for example a COA
  review for monthly fixed-asset depreciation — is answered from the entity's
  full chart of accounts, framework, jurisdiction and accounting basis.
  `deepseek-flash` gets a senior-accountant brief, a 60,000-character snapshot,
  a 16,000-token completion budget (reasoning + answer) and up to 180 seconds;
  it presents accounting-policy
  options for the owner to choose and returns the standards basis, a COA
  gap-analysis table and the posting pattern. The transaction/JEV path keeps
  its 2,048-token, zero-temperature budget. Tune with `ADVICE_LLM_*` in
  `.env.example`.
- Multi-jurisdiction setup (F63): Add Company takes a country
  (GB/US/DE/FR/IE/NL) and offers only that country's legal types, frameworks,
  currency and tax registration; the currency, framework and tax system
  default from the profile *in the form* (omitting `tax_system` on a US
  company can no longer put it under UK VAT), the raw API requires framework
  and legal type for non-GB entities, the fiscal year is defaulted (GB 04-06,
  US/EU 01-01), and the accounting basis is a company setting.
- Transactions: constructors for the common UK patterns (expense, income,
  transfer, sales/purchase invoice, payments, prepayments), preview → approve
  → post, reversal with a compensating entry, JE numbering, audit trail.
- Contacts: customers/suppliers/both, **one book per company** (a second
  company starts with zero contacts; dedup, merge and the capture lookup are
  all entity-scoped), find-or-create from a transaction,
  AR/AP balances, archive, **near-duplicate detection** on capture (asks
  instead of creating "RYMAN STATIONERY" beside "Ryman"), and **merge**
  (`POST /api/v1/contacts/{id}/merge`) which repoints every reference,
  sums the balances and archives the source — nothing is deleted.
- Invoices: draft → **approved (posted)** → sent → paid/overdue → cancelled;
  per-line tax — a VAT label (`20%`, `5%`, `0%`, `exempt`) on a VAT company, or
  a **US state** (`tax_state`) on a sales-tax company, with the rate taken from
  the registration (a single-registration company may omit it); a stated 0% or
  exempt is honoured as an exempt sale, and naming a state *and* stating zero
  is refused. The tax leg credits **2210** for VAT and **2200 Sales Tax
  Payable** for US sales tax (which is never recoverable); `reverse_charge` is
  a VAT-only flag at 0% and prints the reverse-charge note.
  `INV-YYYY-NNNN` numbering on approval (gaps are normal);
  credit notes; the DR/CR previewed in the Entry preview and posted through
  the approval gate; a PDF that prints the seller's real identity and is
  **archived** at send (`documents.invoice_id`, `X-Invoice-PDF-Source`); an
  Invoices panel in the chat UI beside the preview. A draft is **editable in
  place** (`PATCH /api/v1/invoices/{id}`) until a journal exists, opens in the
  panel already editable, and shows the number approval *would* issue — labelled
  as taken at approval, because two drafts cannot both get it.
- Bank: CSV (seven UK banks — Barclays, HSBC, Lloyds, Monzo, NatWest,
  Revolut, Starling — plus a generic layout) and OFX import, dedup, 96
  merchant rules (loaded by hand; they set category labels, not ledger
  accounts), reconciliation sessions (1:1, 1:many, partial). The open-banking
  provider is a **mock**: every sync generates test transactions and there is
  no live bank integration to configure.
- VAT: periods, 9-box returns, three schemes, adjustments, and a real
  **MTD submission** to HMRC (test API by default; needs `HMRC_CLIENT_ID`,
  `HMRC_CLIENT_SECRET`, `HMRC_VRN`) — **UK only**: MTD answers 409 when the
  active entity is not GB, before any HMRC call. MVP limits: the period key is
  hardcoded `#001`, the digital-link check is arithmetic only, and the audit
  endpoint returns manual adjustments — the per-box contributing entries are
  computed in the calculate response, not persisted. Cash-scheme recognition
  uses the posting date, an approximation, not the payment date.
- Tax returns (F63): `GET /api/v1/tax/sales-tax-return` — tax collected per
  jurisdiction for a period, from **posted** invoices only (a draft or a
  cancelled invoice without a credit note does not count), credit notes net
  against it, a registered state with no sales shows a zero row, and exempt
  sales share one "no jurisdiction" row. `POST …/remit` drafts **DR 2200 /
  CR bank** and never posts — approving it is the normal transaction flow.
  `GET /api/v1/tax/vat-summary` — output VAT by rate, input VAT from 2220,
  net payable (negative means repayable). Both refuse the wrong tax system
  with 409.
- Reports: Postgres P&L / balance sheet / trial balance / AR / AP aging, plus
  Formance report types with a cross-check. Formats: JSON, CSV, HTML, PDF.
  Line wording follows the entity's framework (uk-gaap Turnover / Cost of
  Sales / Net Profit, us-gaap Revenue / Cost of Revenue / Net Income, IFRS
  Revenue / Cost of Sales / Profit for the Period) and the **numbers are
  identical** across frameworks. A **cash-basis** company's P&L is recognised
  from settled cash (Sections 3h of the user manual), and its balance sheet
  and aging answer 409 until cash semantics for them exist; the trial balance
  stays available on both bases.
- Multi-entity: entities, per-entity COA/ledger, country/currency/framework
  and scoping on most read paths; one base currency per company, with
  explicit-rate foreign documents.
- Documents: PDF/JPG/PNG upload → OCR/text extraction → draft transaction →
  review and confirm; the uploaded file is stored and **linked to the entry it
  justifies**; the ledger description is composed from the facts (supplier +
  invoice number + date), not the OCR blob; a supplier's own invoice number is
  kept and a duplicate bill is refused with **409 `duplicate_document`**.
- Approvals: threshold tiers and a multi-level service (see limits).
- Recurring templates: CRUD, pause/resume, process.
- Chat UI: 51 proxy routes — login/session, health, entity switcher, COA/contact/account CRUD,
  chat (11 constructor skills + 5 query types), plain-English books, reports,
  bug reports. Every pane collapses to its header, and the invoice list is
  filtered by issue date (this month / 30 / 90 days / year / all / custom)
  **at the API**, so the count beside the title is the true count.
- MCP gateway: 44 tool definitions over SSE.
- Katra memory integration (optional) and vault-backed LLM calls
  (`LLM_VAULT_URL`, contract F43).
- Bug reporting and self-repair (contract F62): triage before publication,
  GitHub issue labelled `auto-fix`, a copy emailed, and a worker that turns it
  into a reviewed pull request. See `docs/contracts/F62-bug-reporting.md`.

**Not implemented, despite older docs / still open**

- Emailing *invoices*: `send` archives and marks the copy sent — nothing leaves
  the machine. The mailer exists for scheduled reports only, and by design it
  degrades attachments to inline text, so a PDF attachment is unproven.
- A customer-facing link for an invoice (the `viewed_at` column is written by
  an endpoint nothing links to yet).
- Object-store documents: bytes live in Postgres; MinIO is the scale path.
- **FX rate feeds and automatic conversion**: foreign documents are accepted
  with an explicit caller-supplied rate and are translated, settled and
  revalued (F64-3). There is no rate feed, no defaulting and no conversion of
  a document that omits its rate.
- **Per-country EU charts**: one `eu_generic_ifrs` chart covers DE, FR, IE and
  NL. **OSS and reverse-charge reporting** are not built — only the
  reverse-charge flag and its invoice note. **US state e-filing** is not
  built: the sales-tax return is a calculation plus a draft remittance.
- **Cash-basis recognition**: the P&L is computed from settled cash; the
  balance sheet and aging are refused (409), not restated. The VAT period's
  `cash` scheme selects by *posting* date, not payment date — an approximation,
  not HMRC Cash Accounting. `POST /api/v1/bank/accounts` still writes an
  unscoped GBP account row (decorative for the ledger — the entity's currency
  decides every posting), because that route takes no entity.
- RBAC beyond auth: every business router requires a JWT, but roles are not
  enforced module-wide — a `viewer` can call most write routes. Owner/admin is
  required for entity update/delete/setup, user management, contact merge and
  approval settings. See the per-route table in the review.
- **Multi-entity isolation** is by `entity_id` on rows and on the scoped
  services, but several read paths are account-global: `GET /transactions` has
  no entity filter, VAT periods/returns have no `entity_id`, and the MTD gate
  checks only the **active** entity. The UK 9-box return therefore spans every
  entity, and it sums account **code** `2210` — which the US charts use for
  *Customer Deposits*. Do not run a UK VAT return on a deployment that also
  keeps US books until this is scoped (see `docs/COMPLIANCE.md` §3).
- A background worker for the Formance outbox: a failed mirror is recorded
  (`GET /api/v1/ledger-outbox`, `POST /api/v1/ledger-outbox/replay`).
  Startup calls `LedgerOutboxService.replay_pending_safely()`, so replay is
  not only operator-driven; the manual route exists for a stuck row.

---

## Running with Docker

`docker compose up -d` does **not** work from a clean checkout today. The real
preconditions are:

1. **Memory is opt-in.** The default stack has no Katra: the four
   `accounting-katra-*` services sit behind the `katra` profile and
   `KATRA_ENABLED` defaults to false, so `docker compose up -d` builds
   nothing from outside this repository. To run the bundled appliance:
   ```bash
   docker compose --profile katra up -d      # builds ${KATRA_BUILD_CONTEXT:-../Projects/katra}
   ```
   and set `KATRA_ENABLED=true` plus `KATRA_MCP_URL` in `.env`. Pointing at
   an external Katra (or another memory service) needs only `KATRA_MCP_URL`.
2. **Migrations and the default tax rates.** The API container runs
   `alembic upgrade head` in its entrypoint before serving (head `052`).
   Without Docker, `alembic upgrade head` from `api/` is still the manual
   step. The 17 default tax rates come from a service
   (`seed_tax_jurisdictions`), not a migration: the API seeds them on boot,
   idempotently, and never overwrites an edited row — a deployment that only
   runs `alembic upgrade` and then starts the API needs no extra step.
3. **LLM provider.** The default is DeepSeek with an empty key, so chat and
   `/api/books` return 401 until you set one:
   ```bash
   export LLM_API_KEY=...        # or LLM_VAULT_URL for a Katra-vault key
   ```
4. **JWT keys + first user.** Generate an RS256 pair and put the two
   one-line values in `.env`:
   ```bash
   ./scripts/gen-jwt-keys.sh
   ```
   Then the first `POST /api/v1/auth/register` creates the owner without a
   token; log in to the UI with those credentials.
5. **UI profile.** The chat UI is behind a profile:
   `docker compose --profile ui up -d`, then <http://localhost:3002>.
6. **Gateway token.** `MCP_AUTH_TOKEN` is required; the gateway refuses to
   start without it. Generate one with `openssl rand -hex 32`.

### Chat memory

`MEMORY_BACKEND` chooses where a conversation turn outlives its Redis
session. The seam is two operations (`store_conversation_event`,
`get_recent_events`), so the choice is a deployment decision, not a code one:

| Value | Store | When |
|---|---|---|
| `postgres` (default) | `chat_memory_turns`, scoped by `user_id`, GIN index on `to_tsvector` | Free tier: no extra service, backed up with the ledger |
| `agmt` | an AGMT store per account (`AGMT_URL`), turns private to `user_id` unless `AGMT_SHARED_ID` is set | Paid/managed tier |
| `katra` | the Katra MCP client | An existing Katra deployment |
| `none` | Redis only (1 h TTL) | Stateless installs |

AGMT isolation was measured against a real store: with a private scope the
owner reads their turns and another user id reads none; with `AGMT_SHARED_ID`
set both read them, which is a team decision, not a default. An AGMT process
has a 350 MB floor, which is why raw transcripts stay in Postgres and AGMT is
for distilled memory.

Chat turns are also scoped per company: the chat UI keeps each entity's
transcript and its own audit session id under a per-entity local-storage key,
and a company switch loads that company's conversation (a switch mid-reply is
held until the turn finishes, so a reply is never filed under the wrong
company). Each request carries its `entity_id`, and the server records the
turn against that book.

### Orchestrator chat audit (F71)

Beside the transcript the server keeps `orchestrator_turns`, an append-only
record with one row per user and assistant turn — the exact prompt, the
structured response (preview legs, clarification, error), the user, the
entity and the draft transaction it produced. A per-session SHA-256 chain
(`prev_hash` → `hash`) makes tampering detectable, and
`GET /api/v1/orchestrator/sessions/{session_id}` returns the turns *and* the
verification result, so the response itself says whether the transcript is
intact. A non-admin may only read a session whose turns are all their own.
The identifiers are deliberately plain UUIDs, not foreign keys: a cascading
delete would rewrite a row covered by its own hash. Recording is additive and
best-effort — a failed audit write is logged and never breaks the chat
response — and the response carries `X-Chat-Session`, the same id the bug
report attaches. The table is live-migrated on boot.

---

## API surface

**159 operations over 131 paths** (26 route modules, 28 tags including
Health), described by the live OpenAPI schema at
`/docs` and `/openapi.json`. Groups: auth, entities, coa, contacts,
transactions, orchestrator, chat, invoices, bank, bank rules, reconciliation,
vat, mtd, tax returns, reports, formance reports, documents, approvals,
recurring, open banking, ledger outbox, fx, bug reports, tools, health.
(Counted from the running OpenAPI schema on 2026-11-30; the schema is
authoritative.)

The chat UI and MCP gateway sit on top of these; they do not have privileged
access to anything the API does not expose.

## MCP surface (honest count)

- There are **two catalogues, for two surfaces**, and they are not the same
  list: `api/src/skills/registry.yaml` (**46** tools) is what the chat tool
  router offers and every entry is implemented in
  `api/src/services/tool_executor.py`; `skills/registry.yaml` (**44**) is a
  generated, filtered copy of it (the two extras — `memory.search` and
  `coa.delete_account` — stay chat-only). `scripts/sync_skill_registry.py
  --check` fails if the copy drifts.
- **One execution path.** Every gateway tool except the two statement imports
  runs through `POST /api/v1/tools/execute`, which calls the same
  `ToolExecutor` as the chat. The gateway no longer maps a tool schema onto a
  guessed REST route, so `tools/list` is the real contract. A tool-level
  refusal is `success: false` (MCP `isError: true`), not a transport error.
- `invoice.send` now **requires an approved invoice** — it refuses with 422
  `invoice_not_approved`. There is no `invoice.approve` tool: approval is a
  human action in the UI (or `POST /api/v1/invoices/{id}/approve`).
- `bank.import_csv/ofx` upload a file that must sit inside `IMPORT_DIR`
  (default `/app/imports`); every other path is refused.
- [`SKILL.md`](SKILL.md) and [`MCP_DOCUMENTATION.md`](MCP_DOCUMENTATION.md)
  are generated from the registry by `scripts/gen_mcp_docs.py`; a test fails
  when either is stale. The capability gaps (no tool for entity creation,
  documents, approvals, sales-tax returns, FX, e-invoices or users) are listed
  there.

---

## Testing

```bash
cd api      && .venv/bin/python -m pytest -q   # 2787 passed, 52 skipped
cd chat-ui  && .venv/bin/python -m pytest -q   #  159 passed
python3 -m pytest -q api/tests/unit/test_bugfix_worker.py  # the worker's rules
```

The suite is green, and the review documents what it does **not** cover
(invoice→GL posting, production VAT lines, reversed transactions, gateway
tool contracts, scope-mismatched approvals).

## Security posture

- **Every business router requires a JWT** (RS256, 15-minute tokens). The
  first registration on an empty deployment creates the owner without a
  token; every later registration needs an owner/admin. The single exception
  is `GET /api/v1/entities/setup-options`, public because the Add Company
  form needs its country/legal-type/state list before any other entity call;
  it exposes the profile table and the seeded state codes, not company data.
  `GET /api/v1/entities` and every other entity route still require a JWT —
  the list carries seller identity.
- **Chat UI:** `/api/*` requires an `aa_session` cookie, set by `POST
  /api/login` after the API authenticates the credentials; the cookie is
  HttpOnly and every forward carries the token. The page at `/` is public
  and contains no data.
- **MCP gateway:** `MCP_AUTH_TOKEN` is **required** — the gateway refuses to
  start without it, and `/sse` and `/message` answer 401 without
  `Authorization: Bearer`. `MCP_ALLOW_UNAUTHENTICATED=1` is the explicit,
  warned opt-out for a single-user loopback deployment. CORS is restricted to
  `UI_ORIGIN` (default `http://localhost:3002`); imports are confined to
  `IMPORT_DIR`.
- **Settings endpoints** are behind the session and `api_base_url` must be
  an `http(s)` URL. They still let an authenticated owner point the UI at
  another host — treat that as an admin action.
- The approval gate covers four posting paths: the orchestrator's approve,
  `POST /transactions/{id}/post`, the chat `gl.*` tools and
  `POST /invoices/{id}/approve` all call `ensure_approved` (review findings
  19 and 20). It is **not** on every path: reconciliation
  `create_and_match`, invoice credit notes and the invoice cancel reversal
  call `TransactionService.post_transaction` directly, and recurring
  processing writes its own postings and sets the entry `posted`. This is a
  known, pre-existing gap — recorded against the approval-gate
  finding (19/20) in
  [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md).
- Compose binds Postgres, Redis, MinIO, Formance, the API, the gateway and
  the UI to `127.0.0.1` by default, requires every secret
  (`${VAR:?…}`, see `.env.example`) and defines API/gateway healthchecks.

### Air-gapped operation (`DISABLE_EXTERNAL_EGRESS`)

Set `DISABLE_EXTERNAL_EGRESS=true` for a local-LLM deployment that must make
no third-party calls:

- **JEV is never called.** Bug reports are stored and **held locally** —
  nothing is filed or emailed. The chat gate skips JEV: the free local
  pre-screen still runs, and messages take the transaction/query path (JEV's
  advice/non-accounting routing is unavailable in this mode).
- **No GitHub issue and no notification email** — `file_issue` and
  `send_email` are skipped, and a held report stays in the database.
- **The LLM stays on the host.** The API refuses to start unless
  `LLM_API_URL` is loopback/private/`.local` (for example
  `http://localhost:11434/v1/chat/completions`), and `LLM_VAULT_URL` must be
  unset — the vault is a capability broker. The shared transport re-checks
  every call, so a runtime settings change cannot point it back out.
- **Capability-broker calls are checked too:** any `*_VAULT_URL` or upstream
  target that is not local is refused, so JEV/GitHub cannot leak through a
  broker that happens to be reachable.

```bash
DISABLE_EXTERNAL_EGRESS=true
LLM_API_URL=http://localhost:11434/v1/chat/completions
LLM_MODEL=llama3.1
# LLM_VAULT_URL must be empty
```

If you run the systemd deployment (`start-api.sh` / `start-ui.sh`), those
scripts export `LLM_API_URL` themselves. For air-gapped mode, edit both to
export your local endpoint, remove `LLM_VAULT_URL` from
`/etc/ledger-chat/api.env` and `/etc/ledger-chat/ui.env`, and add
`DISABLE_EXTERNAL_EGRESS=true` to both env files. The scripts also require a
non-empty `LLM_API_KEY` when no vault is set, so give a local server that
ignores auth a placeholder such as `local`.

Scope: this switch covers the app's own JEV, bug-report, LLM and
capability-broker paths. It does not reconfigure integrations you add
yourself (for example an open-banking provider, FX rates or HMRC MTD
submissions) or Katra memory; leave `KATRA_ENABLED=false` for a hard
air-gap. For a network-level guarantee, run the stack with no outbound
route — the switch is the application-level belt to that braces.

## Documentation

- [`FEATURES.md`](FEATURES.md) — the capability table, in plain language,
  with a boundary list of what is deliberately not built.
- [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md) — regional scope, what may and may
  not be claimed, and every network egress.
- [`SKILL.md`](SKILL.md) — agent-facing tool reference (parameter tables are
  being corrected against the gateway registry; see the MCP document).
- [`USER_MANUAL.md`](USER_MANUAL.md) — operator manual. Sections marked
  “unverified/aspirational” describe intended behaviour, not current code.
- [`MCP_DOCUMENTATION.md`](MCP_DOCUMENTATION.md) — protocol detail and the
  original tool reference.
- [`docs/contracts/`](docs/contracts/) — 34 feature contracts (F0–F68),
  including [`F43`](docs/contracts/F43-katra-vault-llm.md) for vault-backed
  LLM keys, [`F62`](docs/contracts/F62-bug-reporting.md) for bug reporting
  and the triage gate, and
  [`F68`](docs/contracts/F68-external-egress.md) for air-gapped operation.
- [`docs/loop/`](docs/loop/) — the plan and boundaries for earlier work:
  attachments F47–F51, invoice generation F52–F54, the invoice approval
  flow F55–F56, and [`docs/loop/f63/`](docs/loop/f63/) for the F63
  multi-jurisdiction contracts (schema, rates, Add Company, tax engine,
  returns, currency, reports).
- [`docs/operations/live-deployment.md`](docs/operations/live-deployment.md) —
  what actually runs on thebrick: units, ports (including the TLS port), the
  credential files, the bug-fix worker and its test venv.
- [`backlog/`](backlog/) — written proposals that are **not implemented**:
  a bespoke journal entry described in chat, and the hosted half of invoicing
  (emailing an invoice, the customer-facing link, payment links). The
  chat→invoice path and invoice entity scoping described there have shipped.
- [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md)
  — this review, with evidence.
- [`docs/reviews/multi-jurisdiction-gap-2026-11-29.md`](docs/reviews/multi-jurisdiction-gap-2026-11-29.md)
  — the gap analysis F63 closed: what company setup was UK/GBP only, and what
  the US/UK/EU-scoped build needed (schema, charts, tax engine, currency,
  accounting basis).

## Contributing

`ruff` (line length 100) and `mypy` (strict) are configured in
`api/pyproject.toml`. A change that touches money must come with a test that
drives the full path (constructor → posting → report), not just the service
method.

## License

This software is **source-available** under the **Business Source License 1.1**
(BSL 1.1) — see [`LICENSE`](LICENSE). Licensor: **Occams-Shaver**.

Businesses and individuals may use it in production for their **own internal
purposes** — including running their own accounting — and may **modify and
extend it** as they need.

You may not sell it or commercialise it. In particular you may not resell it,
offer it (or a wrapper, derivative or modification of it) to third parties as a
hosted, managed or remotely accessible service, or embed it in another
application, product or service that is sold or resold.

On **2030-08-11** (or the fourth anniversary of the first publicly available
distribution of a version, whichever is earlier) the licence converts to
**AGPL-3.0-or-later**.

For a commercial licence, contact the Licensor.
