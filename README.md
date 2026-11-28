# Agentic Accounting — LLM-native double-entry accounting for UK small businesses

A self-hosted accounting backend for UK sole traders and limited companies.
Every operation is an HTTP endpoint and (most of them) an MCP tool, so an LLM
agent can run the books; a small chat UI covers the same ground for a human.

Money is **integer pence** everywhere. Double-entry is enforced by validators
and by the posting service before insert — see
[What is actually enforced](#what-is-actually-enforced) for the limits.

---

## Project status (2026-11-28)

This repository is **functional but not production-ready**. A full review is
in [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md).
The short version:

| Area | State |
|---|---|
| Double-entry engine, COA, contacts, transactions, invoices, bank import, reconciliation, VAT records, MTD payloads, reports, multi-entity scoping | Implemented; unit- and integration-tested |
| Formance mirror + parity checker | Implemented; live suite passes against Formance v2.3.21 |
| Chat UI (`chat-ui/`) | Implemented: entity switcher, COA/contacts/accounts admin, chat, plain-English books |
| MCP gateway (`gateway/`) | 44 tools, all mapped; several schemas omit fields the API requires, so the call works only when those are sent |
| Authentication | **Enforced everywhere.** Every business router requires a JWT; the chat UI has a session login; the MCP gateway requires `MCP_AUTH_TOKEN` and refuses to start without it; the chat socket authenticates its handshake |
| Posting gate | **Enforced on every posting path** — REST post, orchestrator approve and the chat tools. At or above £500 a draft needs an approved request |
| VAT to the ledger | Wired: return boxes derive from the 2210/2220 and Revenue/Expense movements, so a filing reflects the ledger |
| Reports | Reversed originals are included, so a reversal nets to zero; the Postgres balance sheet carries current-period profit and balances |
| Document storage | Stored in Postgres with a SHA-256 content address (25 MiB cap); downloads return the bytes |
| Schedules, email | A runner ticks every 60 s, runs due report schedules and recurring templates, and mails reports through SMTP **or AgentMail via the capability broker** (the inbox key stays in the vault) — recording `sent` / `generated` / `no_mailer` / `failed` |
| `docker compose up` | **Does not work as-is** — see [Running with Docker](#running-with-docker) |

Do not put real books in this without reading the review first.

---

## Architecture

```
                    ┌──────────────┐        ┌──────────────┐
   MCP agent ──────►│ mcp-gateway  │───────►│              │
   (SSE :3200)      │ 45 tools     │        │ accounting-  │      ┌──────────────┐
                    └──────────────┘        │ api          │─────►│ Formance     │
                    ┌──────────────┐        │ FastAPI      │      │ ledger :3068 │
   Browser ────────►│ chat-ui      │───────►│ 121 ops      │      └──────────────┘
   (:3002)          │ :3000        │        │ :8000        │      ┌──────────────┐
                    └──────────────┘        └──────┬───────┘─────►│ Postgres     │
                                                   │              └──────────────┘
                                                   └─────────────►│ Redis, MinIO │
                                                                  └──────────────┘
```

| Service | Container port | Host default | Notes |
|---|---|---|---|
| `accounting-api` | 8000 | `${API_PORT:-8000}` | FastAPI, 121 operations |
| `mcp-gateway` | 3200 | `${MCP_PORT:-3200}` | SSE transport, 45 tools |
| `chat-ui` | 3000 | `${UI_PORT:-3002}` | only with `--profile ui` |
| `postgres` | 5432 | 5432 | app database |
| `redis` | 6379 | 6379 | chat state |
| `minio` | 9000 / 9001 | 9000 / 9001 | object store (not used by documents yet) |
| `formance-ledger` | 3068 | `${FORNANCE_PORT:-3068}` | double-entry engine + reports |
| `formance-postgres` | — | — | Formance storage |
| `accounting-katra-server` | 3113 / 9013 | same | MCP + HTTP API |
| `accounting-katra-{mongo,redis,minio}` | — | — | Katra backing services |

Twelve services in total in `docker-compose.yml`.

---

## What is actually enforced

- **Integer pence.** No float is accepted in transaction, invoice or VAT
  models. (Some invoice/VAT *calculations* still round through floats — see the
  review, findings 22–23.)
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

- Chart of accounts: 8 UK templates (sole trader, limited company,
  partnership, micro-entity, property landlord, …), 4-digit categories, VAT
  rate metadata, per-account CRUD and drill-down.
- Transactions: constructors for the common UK patterns (expense, income,
  transfer, sales/purchase invoice, payments, prepayments), preview → approve
  → post, reversal with a compensating entry, JE numbering, audit trail.
- Contacts: customers/suppliers/both, find-or-create from a transaction,
  AR/AP balances, archive.
- Invoices: draft → sent → paid/overdue → cancelled, PDF generation,
  credit notes, contact balances.
- Bank: CSV (8 UK banks + generic) and OFX import, dedup, 96 merchant rules,
  reconciliation sessions (1:1, 1:many, partial), open-banking provider
  abstraction.
- VAT: periods, 9-box returns, three schemes, adjustments, audit trail, MTD
  connection/submission scaffolding.
- Reports: Postgres P&L / balance sheet / trial balance / AR / AP aging, plus
  Formance report types with a cross-check. Formats: JSON, CSV, HTML, PDF.
- Multi-entity: entities, per-entity COA/ledger, scoping on most read paths.
- Documents: PDF/JPG upload → OCR/text extraction → draft transaction →
  review and confirm.
- Approvals: threshold tiers and a multi-level service (see limits).
- Recurring templates: CRUD, pause/resume, process.
- Chat UI: 25 routes — health, entity switcher, COA/contact/account CRUD,
  chat (11 constructor skills + 5 query types), plain-English books, reports.
- MCP gateway: 45 tool definitions over SSE.
- Katra memory integration (optional) and vault-backed LLM calls
  (`LLM_VAULT_URL`, contract F43).

**Not implemented, despite older docs**

- Emailing *invoices* (status changes only; the mailer exists for scheduled reports).
- Object-store documents (bytes live in Postgres; an object store is the scale path).
- RBAC on business routes; approval thresholds on the posting path.
- Background mirroring/outbox for Formance.

---

## Running with Docker

`docker compose up -d` does **not** work from a clean checkout today. The real
preconditions are:

1. **Memory is opt-in.** The default stack has no Katra: the five
   `accounting-katra-*` services sit behind the `katra` profile and
   `KATRA_ENABLED` defaults to false, so `docker compose up -d` builds
   nothing from outside this repository. To run the bundled appliance:
   ```bash
   docker compose --profile katra up -d      # builds ${KATRA_BUILD_CONTEXT:-../Projects/katra}
   ```
   and set `KATRA_ENABLED=true` plus `KATRA_MCP_URL` in `.env`. Pointing at
   an external Katra (or another memory service) needs only `KATRA_MCP_URL`.
2. **Migrations.** The API container runs `alembic upgrade head` in its
   entrypoint before serving (head `023`). Without Docker,
   `alembic upgrade head` from `api/` is still the manual step.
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
has a 350 MB floor and costs ~8 KB of RAM per stored turn, which is why raw
transcripts stay in Postgres and AGMT is for distilled memory.

---

## API surface

121 operations over 19 routers, described by the live OpenAPI schema at
`/docs` and `/openapi.json`. Groups: auth, entities, coa, contacts,
transactions, orchestrator, chat, invoices, bank, bank rules, reconciliation,
vat, mtd, reports, formance reports, documents, approvals, recurring,
open banking.

The chat UI and MCP gateway sit on top of these; they do not have privileged
access to anything the API does not expose.

## MCP surface (honest count)

- `skills/registry.yaml` defines **44** tools and **all 44 have an endpoint
  mapping** (v2 of the gateway, 2026-11-28). The former "Unknown tool" five
  are resolved: `coa.load_template`, `coa.detail`, `report.trial_balance`
  and `business.set_profile` now map; `memory.search` was removed (Katra is
  a separate MCP server).
- Six tools still need arguments the advertised schema does not list
  (`gl.*` require `postings` + `idempotency_key`; `recon.start` its five
  fields; `invoice.create` dates; `report.run` a template name + dates;
  `report.schedule` all three fields). Extra arguments pass through, so the
  call works when they are sent.
- `bank.import_csv/ofx` read inside `IMPORT_DIR` (default `/app/imports`) and
  refuse any other path.
- [`SKILL.md`](SKILL.md) records the API-verified required parameters for
  every tool, and the review lists each failure with its cause.

---

## Testing

```bash
cd api      && .venv/bin/python -m pytest -q   # 1507 passed, 11 skipped
cd chat-ui  && .venv/bin/python -m pytest -q   #   67 passed
```

The suite is green, and the review documents what it does **not** cover
(invoice→GL posting, production VAT lines, reversed transactions, gateway
tool contracts, scope-mismatched approvals).

## Security posture

- **Every business router requires a JWT** (RS256, 15-minute tokens). The
  first registration on an empty deployment creates the owner without a
  token; every later registration needs an owner/admin.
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
- The approval gate is mounted on **every** posting path: the orchestrator's
  approve, `POST /transactions/{id}/post` and the chat tools all call
  `ensure_approved` (review findings 19 and 20).
- Compose binds Postgres, Redis, MinIO, Formance, the API, the gateway and
  the UI to `127.0.0.1` by default, requires every secret
  (`${VAR:?…}`, see `.env.example`) and defines API/gateway healthchecks.

## Documentation

- [`SKILL.md`](SKILL.md) — agent-facing tool reference with **verified**
  parameter contracts and per-tool status.
- [`USER_MANUAL.md`](USER_MANUAL.md) — operator manual. Sections marked
  “unverified/aspirational” describe intended behaviour, not current code.
- [`MCP_DOCUMENTATION.md`](MCP_DOCUMENTATION.md) — protocol detail and the
  original tool reference.
- [`docs/contracts/`](docs/contracts/) — 30 feature contracts (F1–F43),
  including [`F43`](docs/contracts/F43-katra-vault-llm.md) for vault-backed
  LLM keys.
- [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md)
  — this review, with evidence.

## Contributing

`ruff` (line length 100) and `mypy` (strict) are configured in
`api/pyproject.toml`. A change that touches money must come with a test that
drives the full path (constructor → posting → report), not just the service
method.

## License

No `LICENSE` file is currently included in this repository. The README
previously linked to one and to an MIT badge; treat the terms as undecided
until the owner adds a license.
