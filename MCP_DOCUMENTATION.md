# MCP gateway — protocol, tools and boundaries

> **Generated** from [`skills/registry.yaml`](skills/registry.yaml) by
> `scripts/gen_mcp_docs.py`. Do not edit by hand: change the registry (which is
> a filtered copy of `api/src/skills/registry.yaml`) and regenerate.

## At a glance

- **52 tools in 9 categories.** The API exposes
  164 operations over 135 paths, so the gateway is a
  curated subset — not a wrapper around the whole API. The gaps are listed
  below, deliberately.
- **Transport:** MCP over HTTP + SSE. `GET /sse` opens the event stream;
  `POST /message` carries JSON-RPC 2.0 (`initialize`, `tools/list`,
  `tools/call`, `resources/list`, `resources/read`). The SSE stream emits
  `endpoint`, `message` and a 30-second `heartbeat` event.
- **One execution path.** Every tool runs through the API's own
  `ToolExecutor` at `POST /api/v1/tools/execute` — the same implementation the
  chat uses. The gateway does not re-describe a REST endpoint per tool; the
  two statement imports are the exception (the file lives on the gateway host,
  so the bytes are uploaded there).
- **Auth is fail-closed.** The gateway refuses to start without
  `MCP_AUTH_TOKEN`, unless `MCP_ALLOW_UNAUTHENTICATED=1` is set explicitly
  (then `/health` reports `local-trust` and the exposure is named in a
  warning). Clients send `Authorization: Bearer <MCP_AUTH_TOKEN>`.
- **Upstream identity.** Prefer a pre-minted service token in `API_TOKEN`
  (a JWT for the owner's user id, signed by the API's key); otherwise the
  gateway logs in with `API_AUTH_EMAIL` / `API_AUTH_PASSWORD` and caches the
  result. Money-moving tools run as that user and pass the same
  posting/approval gate as chat: no identity, no draft.

## Connect

```bash
# 1. A token is mandatory (the process exits 3 without it or the opt-in).
export MCP_AUTH_TOKEN=$(openssl rand -hex 32)

# 2. The gateway (compose profile or a host process)
docker compose up -d mcp-gateway          # http://127.0.0.1:3200

# 3. List the tools
curl -s http://127.0.0.1:3200/message \
  -H "authorization: Bearer $MCP_AUTH_TOKEN" \
  -H "content-type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 600
```

An MCP client that speaks SSE points at `http://<host>:3200/sse` and sends its
JSON-RPC posts to the `endpoint` event it receives (the same `/message` path).

## Call a tool

The call is `tools/call` with the tool id and its arguments exactly as the
schema names them (`tools/list` is authoritative; the tables below are its
rendering):

```bash
curl -s http://127.0.0.1:3200/message \
  -H "authorization: Bearer $MCP_AUTH_TOKEN" \
  -H "content-type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{
        "name":"gl.record_expense",
        "arguments":{"description":"Office supplies","amount":5000,
                      "vat_rate":"20%","contact":"Tesco"}}}'
```

A **tool-level refusal** is an answer, not a transport failure: the API
returns `200` with `{"success": false, "error": "..."}` and the gateway marks
the MCP result `isError: true`. An unknown tool is JSON-RPC `-32601`; a gateway
or upstream outage is `-32000`.

## Execution model

1. `tools/call` → the gateway checks auth and the tool name.
2. Non-file tools → `POST /api/v1/tools/execute` with
   `{"tool": "<id>", "arguments": {...}}`, authenticated as the gateway's
   API user.
3. The API runs `ToolExecutor` — contact resolution, VAT arithmetic, the
   posting gate and the approval request are the same code the chat runs.
4. `bank.import_csv` / `bank.import_ofx` are multipart uploads: the gateway
   reads `file_path` **only inside `IMPORT_DIR`** (default `/app/imports`),
   then posts the bytes to the import route with `account_id` in the query.

## Tool reference

### Business

| Tool | Use when | Required arguments |
|---|---|---|
| `business.set_profile` | Store or update the company's own business details — name, registered address, VAT status. Use this when the user provides their business address or company name. NOT for customer/supplier contacts. | `company_name` |

### COA

| Tool | Use when | Required arguments |
|---|---|---|
| `coa.list` | Use when the user wants to see all accounts in their chart of accounts, or asks 'what accounts do I have'. | — |
| `coa.add_account` | Use when the user wants to create a new account in the chart of accounts. | `code`, `name`, `category`, `type` |
| `coa.edit_account` | Use when the user wants to rename an account, change its type or category, or update any field. Provide the account code and the new values. This preserves immutable transaction provenance. | `code` |
| `coa.set_vat_rate` | Use when the user wants to change the default VAT rate on an account. | `account_id`, `vat_rate` |
| `coa.load_template` | Load a pre-built chart of accounts template. Use when setting up a new company — DO NOT create accounts individually. The 11 shipped templates are: eu_generic_ifrs, micro_entity_simplified, property_landlord_vat, uk_limited_company_no_vat, uk_limited_company_vat, uk_partnership_no_vat, uk_partnership_vat, uk_sole_trader_no_vat, uk_sole_trader_vat, us_c_corp_accrual, us_llc_accrual. Each includes 1150 Clearing Account and 3200 Conversion Clearing for a Mode A cutover. | `template_name` |
| `coa.detail` | Show details and transactions for a specific account by its code. Use when the user asks about a specific account or its transactions. | `code` |

### Contact

| Tool | Use when | Required arguments |
|---|---|---|
| `contact.create` | Use when the user wants to add a new customer, supplier, or other contact. | `name`, `type` |
| `contact.edit` | Use when the user wants to update an existing contact's details. | `contact_id` |
| `contact.list` | Use when the user wants to see all contacts or filter by type. | — |
| `contact.detail` | Use when the user wants full details about a specific contact. | `contact_id` |
| `contact.archive` | Use when the user wants to archive (soft-delete) a contact. | `contact_id` |

### GL

| Tool | Use when | Required arguments |
|---|---|---|
| `gl.record_expense` | Use when the user has paid for something and wants to record it as a business expense. | `description`, `amount`, `contact` |
| `gl.record_income` | Use when the user received payment from a client or recorded revenue. | `description`, `amount`, `contact` |
| `gl.record_transfer` | Use when the user wants to record a transfer between bank accounts. | `from_account`, `to_account`, `amount` |
| `gl.journal_entry` | Use when the user wants to record a manual journal entry with debits and credits. | `date`, `postings` |
| `gl.list_transactions` | Use when the user wants to browse or search recent transactions. | — |
| `gl.transaction_detail` | Use when the user asks to see a specific GL transaction, journal entry, or double-entry postings. Shows debits and credits per account. IMPORTANT: This is for GENERAL LEDGER transactions ONLY — NOT for invoices. If the user asks about 'invoices', use invoice.list instead. Invoices and GL transactions are DIFFERENT things. | `transaction_id` |
| `gl.undo_transaction` | Use when the user wants to reverse or delete a previously recorded transaction. | `transaction_id` |
| `migration.capabilities` | Report what this build's Mode A cutover supports — the tool/CMIF versions, atomic commit, schedules and opening items — and, just as importantly, that dimensions and inventory are not supported. Use before planning a migration so the skill does not promise a capability the product lacks. | — |
| `migration.stage_bundle` | Open a staged Mode A cutover batch for one entity and return its job id, which migration.validate, migration.commit, migration.verify and migration.rollback take. entity_id may be omitted only when exactly one active entity exists. Always supply a fresh idempotency_key: retrying the same key is refused, never a second batch. | `source_platform`, `cutover_date`, `currency`, `idempotency_key` |
| `migration.validate` | Dry-run the financial checks on a staged cutover: the opening TB must balance and must not post to 1100/2000, the TB date must equal the cutover, schedules must be dated after it, every account must resolve, and opening items must satisfy their kind's rules. Nothing posts and no approval is required; the answer is {valid, errors, counts}. | `job_id`, `opening_tb` |
| `migration.approve` | Record an authenticated second user's approval of a staged Mode A cutover so migration.commit can pass its four-eyes gate. The caller's own identity is the approver — a name typed into the commit payload is not an approval. Commit refuses an approver who is also the committer, and a second approval does not overwrite the first. | `job_id`, `scope`, `payload_hash` |
| `migration.commit` | Commit a staged Mode A cutover in one atomic transaction: the opening TB, every open AR/AP/bank item's clearing journal and every future-dated schedule are posted together, the clearing account is locked inactive, and the batch is verified. The payload's named approval and freeze proof are required; an authenticated user is required to call it. This posts to the ledger. | `job_id`, `opening_tb`, `approval`, `freeze_proof_hash` |
| `migration.verify` | Prove a cutover from the journals it posted: AR and AP control balances against the open items, a zero clearing balance, and — when statement_balances is supplied — the bank identity. Returns the variance and ok; a non-zero residual is reported, never rounded away. | `job_id` |
| `migration.rollback` | Reverse a posted Mode A cutover in one atomic transaction: every batch-stamped journal is reversed, the opening items are voided and the clearing account is reactivated. Requires an authenticated user and a reason; an approval of the rollback is optional. Repeating it on a reversed batch is safe. | `job_id`, `reason` |
| `migration.settle_opening_item` | Post a receipt or payment clearing part or all of a migrated opening AR/AP item. The amount is base-currency pence (the item's outstanding balance is base — no FX rate is accepted). A receipt is AR invoice (Dr bank / Cr AR) or AP credit refund (Dr bank / Cr AP); a payment is AP bill (Dr AP / Cr bank) or AR credit refund (Dr AR / Cr bank). The item settles at zero and leaves the ageing report; a partial leaves it open at the reduced balance. Bank opening items are refused — reconciliation clears those. Replaying the same idempotency_key returns the existing settlement and never posts twice. | `item_id`, `bank_account_id`, `amount_minor`, `settled_on`, `idempotency_key` |

### Bank

| Tool | Use when | Required arguments |
|---|---|---|
| `bank.import_csv` | Use when the user wants to import a CSV bank statement. | `bank_account_id` |
| `bank.import_ofx` | Use when the user wants to import an OFX/QFX bank statement. | `bank_account_id` |
| `bank.list_accounts` | Use when the user wants to see their connected bank accounts. | — |
| `bank.add_account` | Use when the user wants to add a new bank account to track. | `name` |
| `bank.transactions` | Use when the user wants to list imported bank transactions. | `bank_account_id` |
| `bank.categorize` | Use when the user wants to assign a bank transaction to an account/category. | `bank_transaction_id`, `account_id` |

### Reconciliation

| Tool | Use when | Required arguments |
|---|---|---|
| `recon.start` | Use when the user wants to start a new bank reconciliation session. | `bank_account_id` |
| `recon.match` | Use when the user wants to match a bank transaction to a GL transaction. | `reconciliation_id`, `bank_transaction_id`, `transaction_id` |
| `recon.create_and_match` | Use when the user wants to create a new GL transaction AND match it to a bank transaction in one step. | `reconciliation_id`, `bank_transaction_id` |
| `recon.status` | Use when the user wants to check the status of an ongoing reconciliation. | `reconciliation_id` |
| `recon.report` | Use when the user wants a summary report of a completed reconciliation. | `reconciliation_id` |

### Invoice

| Tool | Use when | Required arguments |
|---|---|---|
| `invoice.create` | Use when the user wants to create a new sales invoice for a customer. Provide the contact name and line items. | `lines` |
| `invoice.send` | Use when the user wants to issue a draft invoice whose journal is ALREADY POSTED (approve first: POST /api/v1/invoices/{id}/approve). This archives the PDF and marks the invoice Sent; it does NOT post the journal and refuses with 422 invoice_not_approved until the journal is posted. | `invoice_id` |
| `invoice.list` | Use when the user asks about INVOICES specifically — 'show me invoices', 'do I have any invoices', 'list unpaid invoices'. This returns SALES INVOICES (customer billing documents), NOT general ledger transactions. If the user asks about 'transactions', 'entries', or 'all activity', use gl.list_transactions instead. These are DIFFERENT domains. DO NOT call gl.transaction_detail when the user says 'invoices'. | — |
| `invoice.mark_paid` | Use when the user has received payment for an invoice. | `invoice_id` |
| `invoice.credit_note` | Use when the user wants to issue a credit note against an invoice. | `invoice_id` |
| `invoice.overdue` | Use when the user asks about overdue or late payments. | — |

### VAT

| Tool | Use when | Required arguments |
|---|---|---|
| `vat.preview_return` | Use when the user wants to see their VAT return before filing. | `start_date`, `end_date` |
| `vat.transaction_detail` | Use when the user wants to see which transactions are included in a VAT return. | `vat_period_id` |
| `vat.adjustment` | Use when the user needs to make a manual adjustment to their VAT return. | `vat_period_id`, `amount`, `reason` |
| `vat.audit_trail` | Use when the user wants to see the audit trail or history of VAT changes. | `vat_period_id` |

### Report

| Tool | Use when | Required arguments |
|---|---|---|
| `report.run` | Use when the user wants to generate a financial report (P&L, balance sheet, trial balance, aged receivables/payables). | `report_type` |
| `report.list` | Use when the user wants to see what reports are available. | — |
| `report.schedule` | Use when the user wants to schedule a recurring report. | `report_type`, `frequency` |
| `report.trial_balance` | Generate a trial balance showing all accounts with their debit and credit balances. Use this when the user asks for account balances, trial balance, or a summary of all accounts with their current values. | — |

## Coverage and deliberate gaps

The gateway exposes the bookkeeping surface an agent needs to run a small
company's books; it is not the full API. These API areas have **no MCP tool**
today:

- company/entity setup and editing (the one `business.set_profile` tool edits
  the active company's profile; it cannot create a company or switch entity);
- document upload and the document archive;
- approvals (list/decide) — money tools *create* approval requests, but an
  agent cannot approve one;
- sales-tax returns and the remittance draft;
- FX settlement and revaluation;
- e-invoice generation, validation, Factur-X and supplier e-invoice import;
- user management, bug reports, the chat socket, and the reports catalogue
  beyond the four tools above.

Those operations remain available to a human in the UI and to a client of the
REST API. Adding tools is a product decision, not a code accident: add the id
to `api/src/skills/registry.yaml`, then run
`scripts/sync_skill_registry.py --write` and `scripts/gen_mcp_docs.py --write`.

## Boundaries worth stating to a user

- The gateway is a **curated tool surface**, not a sandbox: the tools can post
  to the ledger. Auth is the only gate at the gateway; the API's role checks
  are not module-wide (a `viewer` can call write routes — see README).
- Tool calls are synchronous with a 60-second timeout; a slow report is a
  timeout, not a background job.
- `resources/list` and `resources/read` are **stubs**: they return a fixed
  description, not document bytes.
- Multi-entity: the tools operate on the active entity unless the tool takes
  an `entity_id`; VAT periods/returns are account-global (see
  `docs/COMPLIANCE.md` §3).
