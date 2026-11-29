---
name: agentic-accounting
version: "0.2.0"
description: |
  Agentic Accounting — a self-hosted, LLM-native double-entry accounting
  backend for UK small businesses. Defines 44 MCP tools, all mapped to API
  endpoints, over SSE for chart of accounts, general ledger, contacts, bank
  statement import, reconciliation, invoicing, VAT, and reports. Some
  schemas omit fields the API requires — see "Tool catalogue".
server:
  url: http://localhost:3200/sse
  transport: sse
  headers:
    Content-Type: application/json
    Authorization: Bearer ${MCP_AUTH_TOKEN}
---

# Agentic Accounting — MCP SKILL.md

## Overview

Agentic Accounting is a double-entry accounting backend for UK small
businesses. The API is FastAPI (131 operations); `mcp-gateway` defines 44
tools over the Model Context Protocol (SSE transport) and maps all of them to
API endpoints. All money is **integer pence**.

**Read this before relying on a tool.** The gateway forwards arguments to the
API unvalidated: a tool's advertised schema is not the API contract.
Where this document says "also send", the call fails with 422 unless you do.
Unknown arguments are passed through, so sending the API fields is enough —
you do not need the schema to list them.

The full review of what works and why is in
[`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md).

## Quick start (true preconditions)

```bash
git clone <repo-url> && cd agentic-accounting-v3
cp .env.example .env      # every secret is required (`${VAR:?…}`)

# The Katra services are optional, behind the `katra` profile. They build
# from ../Projects/katra; leave the profile off if you do not want memory.

docker compose up -d postgres redis minio formance-postgres formance-ledger accounting-api
# The API entrypoint runs `alembic upgrade head` (head 032) before serving.
docker compose up -d mcp-gateway

curl http://localhost:3200/health        # → {"status":"ok","auth":"token"}
curl -X POST http://localhost:3200/message \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

`MCP_AUTH_TOKEN` is required — the gateway refuses to start without it.
The LLM-backed features (chat, `/api/books`) need `LLM_API_URL` +
`LLM_API_KEY`, or `LLM_VAULT_URL` for a Katra-vault key (contract F43); the
compose default is DeepSeek with an empty key.

## Connection

```
URL:       http://localhost:3200/sse
Transport: SSE
```

```json
{
  "mcpServers": {
    "agentic-accounting": {
      "url": "http://localhost:3200/sse",
      "transport": "sse"
    }
  }
}
```

Port 3200 is what `docker-compose.yml` publishes and what
`gateway/Dockerfile` starts uvicorn on. (Images built before 2026-11-28
listened on 3112; rebuild if port 3200 refuses.)

## Tool catalogue (verified 2026-11-29)

Legend:
**✓** works as described ·
**⚠** works only if you also send the API fields listed ·
**✗** broken (reason given) — do not promise the user it will work.

The gateway loads `./skills/registry.yaml` (**44** tools, path overridable
with `SKILL_REGISTRY_PATH`) and all 44 map to an endpoint, so `tools/list`
returns 44. The longer catalogue at `api/src/skills/registry.yaml` (**46**)
belongs to the chat/API path, not the gateway: its two extras are
`memory.search` (a separate Katra MCP server) and `coa.delete_account` (the
API does expose `DELETE /api/v1/coa/{id}`, but the gateway has no mapping for
that tool).

### Chart of accounts — 4 tools

| Tool | Status | Required arguments |
|---|---|---|
| `coa.list` | ✓ | — |
| `coa.add_account` | ✓ | `code`, `name`, `category`, `type` |
| `coa.edit_account` | ✓ | `account_id` (path) + any of name/category/type (a `code` is a lookup key, not an editable field) |
| `coa.set_vat_rate` | ✓ | `account_id`, `vat_rate` |

Categories: `Asset`, `Liability`, `Equity`, `Revenue`, `Expense`.
VAT rates: `20%`, `5%`, `0%`, `exempt`.

### General ledger — 7 tools

| Tool | Status | Required arguments |
|---|---|---|
| `gl.record_expense` | ⚠ | also `postings`, `idempotency_key` |
| `gl.record_income` | ⚠ | also `postings`, `idempotency_key` |
| `gl.record_transfer` | ⚠ | also `postings`, `idempotency_key` |
| `gl.journal_entry` | ⚠ | also `postings`, `idempotency_key` |
| `gl.list_transactions` | ✓ | date filters work; `account_id` is not a filter on this route (use `coa.detail`) |
| `gl.transaction_detail` | ✓ | `transaction_id` |
| `gl.undo_transaction` | ✓ | `transaction_id` (posts a reversal) |

**Posting shape** (the only shape the API accepts; amounts are pence):

```json
{
  "effective_date": "2025-06-15",
  "description": "Office supplies",
  "postings": [
    {"account_id": "uuid", "debit_amount": 5000},
    {"account_id": "uuid", "credit_amount": 5000}
  ],
  "idempotency_key": "a-uuid-you-generate"
}
```

Each leg carries **exactly one** of `debit_amount` / `credit_amount`, and the
legs must balance. `idempotency_key` must be a UUID. `date` and the tool's
own `amount` / `vat_rate` / `from_account` fields are not API fields — they
are ignored; build the legs. A retried call with the same `idempotency_key`
returns **409** and the existing transaction id (not a second posting).

### Contacts — 5 tools

| Tool | Status | Required arguments |
|---|---|---|
| `contact.create` | ✓ | `name`, `type` (`customer`/`supplier`/`both`/`other`) |
| `contact.edit` | ✓ | `contact_id` + fields |
| `contact.list` | ✓ | — |
| `contact.detail` | ✓ | `contact_id` |
| `contact.archive` | ✓ | `contact_id` |

There is **no `contact.merge` tool**. The endpoint
`POST /api/v1/contacts/{id}/merge` exists (owner/admin, body `source_id`);
an agent must call it over HTTP.

### Bank import and reconciliation — 11 tools

| Tool | Status | Required arguments |
|---|---|---|
| `bank.import_csv` | ⚠ | `file_path` (inside `IMPORT_DIR`), `account_id` |
| `bank.import_ofx` | ⚠ | same |
| `bank.list_accounts` | ✓ | — |
| `bank.add_account` | ✓ | `name` |
| `bank.transactions` | ✓ | `account_id` (query) |
| `bank.categorize` | ⚠ | only `category`/`contact_id` take effect; `account_id`/`vat_rate` are ignored by the API |
| `recon.start` | ⚠ | also `start_date`, `end_date`, `opening_balance`, `closing_balance` |
| `recon.match` | ⚠ | also `bank_transaction_id`, `transaction_ids` |
| `recon.create_and_match` | ⚠ | also `bank_transaction_id`, `description`, `debit_account_id`, `credit_account_id`, `amount` |
| `recon.status` | ✓ | `session_id` |
| `recon.report` | ✓ | `session_id` |

CSV import recognises Monzo, Revolut, Starling, HSBC, Barclays, Lloyds,
NatWest and a generic layout; OFX 1.02/2.1/2.2.

### Invoices — 6 tools

| Tool | Status | Required arguments |
|---|---|---|
| `invoice.create` | ⚠ | also `issue_date`, `due_date`; creates a **draft**, reference `null` |
| `invoice.send` | ✓ | `invoice_id`; refuses with 422 `invoice_not_approved` unless the journal is posted; archives the PDF and marks `sent` — it does **not** post |
| `invoice.list` | ✓ | — |
| `invoice.mark_paid` | ✓ | `invoice_id` (status + contact balance; **no GL posting**) |
| `invoice.credit_note` | ⚠ | `invoice_id`; `reason` is an optional **query** param; `amount` is not accepted — full-value credit only |
| `invoice.overdue` | ✓ | — |

```json
{
  "contact_id": "uuid",
  "issue_date": "2025-06-15",
  "due_date": "2025-07-15",
  "lines": [
    {"description": "Website design", "quantity": 1, "unit_price": 250000, "vat_rate": "20%"}
  ]
}
```

Invoice statuses: `draft`, `sent`, `viewed`, `paid`, `overdue`, `cancelled`.

**There is no `invoice.approve` tool.** Approval is a human action:
`POST /api/v1/invoices/{id}/approve` or the UI's Approve button. It assigns
`INV-YYYY-NNNN`, creates the journal (AR 1100 Dr gross, Revenue 4000 Cr net,
Output VAT 2210 Cr VAT) and runs the same approval gate as every entry:
below £500 it posts at once; at/above, when a decision is still needed, it
returns **200** `status: "pending_approval"` with an `approval_id`, and
calling approve again after the grant posts it. On a single-user book with no
independent approver the request is decided at creation and recorded as
`self-authorised` (`solo_approver`). `GET /api/v1/invoices/{id}/preview`
shows the legs first.

The PDF prints the seller's real identity from the entity; a missing `name`,
`address_line1`, `city` or `postcode` (or `vat_number` when VAT-registered)
is **422 `seller_identity_incomplete`**. The sent copy is archived
(`documents.invoice_id`); `GET /{id}/pdf` serves it with
`X-Invoice-PDF-Source: archived`, renders only a never-sent draft
(`rendered`), and returns **409 `invoice_pdf_not_archived`** for a sent
invoice with no archive.

### VAT — 4 tools

| Tool | Status | Required arguments |
|---|---|---|
| `vat.preview_return` | ⚠ | creates a period for the dates you pass, then calculates it |
| `vat.transaction_detail` | ✓ | `vat_period_id` |
| `vat.adjustment` | ✓ | `vat_period_id`, `box_number`, `amount`, `reason` |
| `vat.audit_trail` | ✓ | `vat_period_id` |

The boxes derive from **ledger movements**, not from `VATLine` rows: box 1 is
the net credit on Output VAT **2210**, box 4 the net debit on Input VAT
**2220**, box 6 Revenue and box 7 Expense postings. A posted invoice with VAT
therefore shows in the return; reversed originals are included so their
compensating entry nets them to zero. The `vat.*` gateway path substitution
is fixed — no literal `{vat_period_id}` remains.

### Reports — 3 tools

| Tool | Status | Required arguments |
|---|---|---|
| `report.run` | ⚠ | also `template_name`, `start_date`, `end_date` |
| `report.list` | ✓ | — |
| `report.schedule` | ⚠ | also `template_id`, `schedule`, `next_run`; `recipient_email` optional |

Report template names come from `report.list` (e.g. `profit_and_loss`,
`balance_sheet`, `trial_balance`, `aged_ar`, `aged_ap`). Formats: `json`,
`csv`, `html`, `pdf`.

The scheduler ticks every 60 seconds and runs due schedules and recurring
templates. A scheduled report is mailed through SMTP or AgentMail when one is
configured, and the run records `sent` / `generated` / `no_mailer` /
`failed`.

### Mapped but uncounted in the old list

`coa.load_template` (POST template load), `coa.detail` (ledger-derived account
detail), `report.trial_balance` (Formance trial balance) and
`business.set_profile` (entity patch) complete the 44, alongside the 40 in
the tables above.

`memory.search` and `coa.delete_account` are not gateway tools at all: they
exist only in the 46-tool chat catalogue (`api/src/skills/registry.yaml`).
`coa.delete_account` takes an account `code` for the chat handler, but the
API's soft delete is `DELETE /api/v1/coa/{id}` by UUID; Katra's memory search
is a separate MCP server, not this gateway.

## Environment variables

| Variable | Read by | Notes |
|---|---|---|
| `API_BASE_URL` | gateway | upstream API, default `http://accounting-api:8000` |
| `SKILL_REGISTRY_PATH` | gateway | default `/app/skills/registry.yaml` |
| `LLM_API_URL` / `LLM_API_KEY` / `LLM_MODEL` | API + chat-ui | provider config |
| `LLM_VAULT_URL` (+ `LLM_VAULT_KEY_FILE`, `LLM_VAULT_SECRET_ID`, `LLM_VAULT_SERVICE`) | API + chat-ui | vault mode; the process never holds the key (F43) |

`MCP_PORT` is set in compose but the server does not read it; the port comes
from the uvicorn CMD.

## Health verification

```bash
curl http://localhost:3200/health          # {"status":"ok"} — reports the gateway, not the API
curl http://localhost:3200/                 # service info + tool count
curl -N http://localhost:3200/sse \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN"   # SSE stream (heartbeat every 30 s)

curl -X POST http://localhost:3200/message \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
```

`/sse` and `/message` answer **401** without the bearer token; `/health`
does not require it.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `422` on `gl.*` | missing `postings` / `idempotency_key` |
| `422` on `recon.start` | missing dates or opening/closing balances |
| `422` on `report.run` | `report_type` is not a field; send `template_name` + dates |
| `Unknown tool` | `memory.search` or `coa.delete_account` — not in this gateway's 44-tool catalogue (they are chat/API extras) |
| `422 invoice_not_approved` on `invoice.send` | approve the invoice first; send does not post |
| Connection refused on 3200 | image predates the 2026-11-28 port fix (was 3112) — rebuild |
| `401` from the LLM | no `LLM_API_KEY` and no `LLM_VAULT_URL` |

## Security

The accounting API requires a JWT on every business router, so the gateway
needs both a client credential and an upstream one:

- `MCP_AUTH_TOKEN` is **required**. The gateway refuses to start without it,
  and `/sse` and `/message` answer 401 without
  `Authorization: Bearer <token>`. `MCP_ALLOW_UNAUTHENTICATED=1` is the
  explicit, warned opt-out for a single-user loopback deployment.
- `API_AUTH_EMAIL` / `API_AUTH_PASSWORD` give the gateway its own login for
  upstream calls (`OWNER_EMAIL` / `OWNER_PASSWORD` in compose). Without them
  its calls get 401 from the API.

CORS is restricted to `UI_ORIGIN` (default `http://localhost:3002`).
`bank.import_csv/ofx` read only inside `IMPORT_DIR` (default `/app/imports`).
