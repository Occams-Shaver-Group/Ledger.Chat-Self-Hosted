---
name: agentic-accounting
version: "0.2.0"
description: |
  Agentic Accounting — a self-hosted, LLM-native double-entry accounting
  backend for UK small businesses. Exposes 44 MCP tools over SSE for chart
  of accounts, general ledger, contacts, bank statement import,
  reconciliation, invoicing, VAT, and reports. Every listed tool has an
  endpoint mapping; some schemas omit fields the API requires — see
  "Tool catalogue".
server:
  url: http://localhost:3200/sse
  transport: sse
  headers:
    Content-Type: application/json
---

# Agentic Accounting — MCP SKILL.md

## Overview

Agentic Accounting is a double-entry accounting backend for UK small
businesses. The API is FastAPI (121 operations); `mcp-gateway` exposes 45
tools over the Model Context Protocol (SSE transport) and proxies them to the
API. All money is **integer pence**.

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

# The Katra services build from ../Projects/katra — clone Katra there first,
# or remove the five accounting-katra-* services if you do not want memory.

docker compose up -d postgres redis minio formance-postgres formance-ledger accounting-api
docker compose run --rm accounting-api alembic upgrade head   # schema is NOT created on boot
docker compose up -d mcp-gateway

curl http://localhost:3200/health        # → {"status":"ok"}
curl -X POST http://localhost:3200/message \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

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

## Tool catalogue (verified 2026-11-28)

Legend:
**✓** works as described ·
**⚠** works only if you also send the API fields listed ·
**✗** broken (reason given) — do not promise the user it will work.

### Chart of accounts — 4 tools

| Tool | Status | Required arguments |
|---|---|---|
| `coa.list` | ✓ | — |
| `coa.add_account` | ✓ | `code`, `name`, `category`, `type` |
| `coa.edit_account` | ✓ | `account_id` (path) + any of code/name/category/type |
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
| `gl.list_transactions` | ⚠ | works; **date filters are silently dropped** |
| `gl.transaction_detail` | ✓ | `transaction_id` |
| `gl.undo_transaction` | ✓ | `transaction_id` (posts a reversal) |

**Posting shape** (the only shape the API accepts; `amount` is pence):

```json
{
  "date": "2025-06-15",
  "description": "Office supplies",
  "postings": [
    {"account_id": "uuid", "amount": 5000, "side": "debit"},
    {"account_id": "uuid", "amount": 5000, "side": "credit"}
  ],
  "idempotency_key": "caller-generated-unique-string"
}
```

A retried call with the same `idempotency_key` returns **409** and the
existing transaction id (not a second posting).

### Contacts — 5 tools

| Tool | Status | Required arguments |
|---|---|---|
| `contact.create` | ✓ | `name`, `type` (`customer`/`supplier`/`both`/`other`) |
| `contact.edit` | ✓ | `contact_id` + fields |
| `contact.list` | ✓ | — |
| `contact.detail` | ✓ | `contact_id` |
| `contact.archive` | ✓ | `contact_id` |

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
| `invoice.create` | ⚠ | also `issue_date`, `due_date` |
| `invoice.send` | ✓ | `invoice_id` (flips status and posts the GL entry) |
| `invoice.list` | ✓ | — |
| `invoice.mark_paid` | ✓ | `invoice_id` (status + contact balance; **no GL posting**) |
| `invoice.credit_note` | ⚠ | `invoice_id`, `reason`; full-value credit only |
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

### VAT — 4 tools

| Tool | Status | Required arguments |
|---|---|---|
| `vat.preview_return` | ⚠ | creates a period for the dates you pass, then calculates it |
| `vat.transaction_detail` | ✓ | `vat_period_id` |
| `vat.adjustment` | ✓ | `vat_period_id`, `box_number`, `amount`, `reason` |
| `vat.audit_trail` | ✓ | `vat_period_id` |

The underlying API works (`POST /api/v1/vat/periods`,
`POST /api/v1/vat/periods/{id}/calculate`,
`GET /api/v1/vat/returns/{return_id}/audit`); call it over HTTP directly until
the gateway is fixed. **VAT returns currently compute from `VATLine` rows that
no production code writes** — expect zeros (review finding 1).

### Reports — 3 tools

| Tool | Status | Required arguments |
|---|---|---|
| `report.run` | ⚠ | also `template_name`, `start_date`, `end_date` |
| `report.list` | ✓ | — |
| `report.schedule` | ⚠ | also `template_id`, `schedule`, `next_run` (stored only; no scheduler runs it) |

Report template names come from `report.list` (e.g. `profit_and_loss`,
`balance_sheet`, `trial_balance`, `aged_ar`, `aged_ap`). Formats: `json`,
`csv`, `html`, `pdf`.

### Formerly uncallable, now mapped

`coa.load_template` (POST template load), `coa.detail` (ledger-derived account
detail), `report.trial_balance` (Formance trial balance) and
`business.set_profile` (entity patch) now have endpoint mappings.
`memory.search` was removed from the registry — Katra is a separate MCP
server.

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
curl -N http://localhost:3200/sse           # SSE stream (heartbeat every 30 s)

curl -X POST http://localhost:3200/message -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
```

## Troubleshooting

| Symptom | Cause |
|---|---|
| `422` on `gl.*` | missing `postings` / `idempotency_key` |
| `422` on `recon.start` | missing dates or opening/closing balances |
| `422` on `report.run` | `report_type` is not a field; send `template_name` + dates |
| `Unknown tool` | one of the five unmapped tools |
| Literal `{vat_period_id}` in an error | VAT param-map bug; call the API directly |
| Connection refused on 3200 | image predates the 2026-11-28 port fix (was 3112) — rebuild |
| `401` from the LLM | no `LLM_API_KEY` and no `LLM_VAULT_URL` |

## Security

The accounting API requires a JWT on every business router, so gateway calls
now need a token: set `MCP_AUTH_TOKEN` to require `Authorization: Bearer
<token>` on `/sse` and `/message`, and configure the gateway→API credential
for its own upstream calls. With no token the gateway is local-trust only. CORS is restricted
to `UI_ORIGIN` (default `http://localhost:3002`). `bank.import_csv/ofx` read
only inside `IMPORT_DIR` (default `/app/imports`).
