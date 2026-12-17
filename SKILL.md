---
name: agentic-accounting
version: "0.3.0"
description: |
  Agentic Accounting — a self-hosted, LLM-native double-entry accounting
  backend for GB, US and EU small businesses (52 MCP tools over SSE:
  chart of accounts, general ledger, contacts, bank import, reconciliation,
  invoicing, VAT, reports). Every tool runs the same implementation the chat
  uses; `tools/list` is the authoritative schema.
server:
  url: http://localhost:3200/sse
  transport: sse
---

# Agentic Accounting — agent skill

> Generated from [`skills/registry.yaml`](skills/registry.yaml) by
> `scripts/gen_mcp_docs.py`. Do not edit by hand.

## Before you call anything

1. **Read `tools/list`.** It is the contract this file renders; if an argument
   is not in the schema, the tool will not accept it.
2. **Authenticate:** every request carries
   `Authorization: Bearer <MCP_AUTH_TOKEN>`.
3. **Money tools need a counterparty.** `gl.record_expense` and
   `gl.record_income` refuse without `contact` — ask the user who was paid
   (use `"cash"` for a private seller or a cash purchase) rather than inventing
   one.
4. **Money moves through the gate.** A draft at or above 500 minor units needs
   an approved request; on a single-user book the approval is recorded as
   self-authorised. The tool result tells you which happened.
5. **A refusal is data.** `success: false` with an `error` is the book saying
   no; do not retry the same call with the same arguments.

## Common sequences

- **Expense:** `gl.record_expense` (description, amount in minor units,
  vat_rate, contact) → the result carries the draft; `gl.transaction_detail`
  to show it.
- **Invoice:** `contact.list` (find the customer) → `invoice.create` (lines,
  `contact_id`) → `invoice.send` → the PDF via the UI or REST (no MCP tool
  for the PDF bytes).
- **VAT preview:** `vat.preview_return` with the period `start_date` and
  `end_date`; adjustments with `vat.adjustment`; the stored audit with
  `vat.audit_trail` (manual adjustments only — contributing postings are
  computed at calculation time, not stored).
- **Bank:** `bank.import_csv` (file inside `IMPORT_DIR`, `account_id`) →
  `bank.transactions` → `recon.start` → `recon.match` /
  `recon.create_and_match` → `recon.status`.
- **Reports:** `report.run` with `report_type` and dates; `report.trial_balance`
  for the trial balance from the mirror.

## Tool catalogue

### Business

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `business.set_profile` | Store or update the company's own business details — name, registered address, VAT status. Use this when the user provides their business address or company name. NOT for customer/supplier contacts. | `company_name` | Set my business address to Villa Camellia, La Rue Des Murs, St Lawrence, Jersey JE3 1EB |

### COA

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `coa.list` | Use when the user wants to see all accounts in their chart of accounts, or asks 'what accounts do I have'. | — | Show me my chart of accounts |
| `coa.add_account` | Use when the user wants to create a new account in the chart of accounts. | `code`, `name`, `category`, `type` | Add a new expense account 5210 for Marketing |
| `coa.edit_account` | Use when the user wants to rename an account, change its type or category, or update any field. Provide the account code and the new values. This preserves immutable transaction provenance. | `code` | Rename account 1010 to 'Revolut EUR' and change type to Bank |
| `coa.set_vat_rate` | Use when the user wants to change the default VAT rate on an account. | `account_id`, `vat_rate` | Set VAT rate to 20% on the marketing account |
| `coa.load_template` | Load a pre-built chart of accounts template. Use when setting up a new company — DO NOT create accounts individually. The 11 shipped templates are: eu_generic_ifrs, micro_entity_simplified, property_landlord_vat, uk_limited_company_no_vat, uk_limited_company_vat, uk_partnership_no_vat, uk_partnership_vat, uk_sole_trader_no_vat, uk_sole_trader_vat, us_c_corp_accrual, us_llc_accrual. Each includes 1150 Clearing Account and 3200 Conversion Clearing for a Mode A cutover. | `template_name` | Load the UK limited company chart of accounts template |
| `coa.detail` | Show details and transactions for a specific account by its code. Use when the user asks about a specific account or its transactions. | `code` | Show me details for account 1000 |

### Contact

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `contact.create` | Use when the user wants to add a new customer, supplier, or other contact. | `name`, `type` | Add a new supplier called 'Office Supplies Ltd' |
| `contact.edit` | Use when the user wants to update an existing contact's details. | `contact_id` | Update Acme Ltd's phone number to 020 7946 0000 |
| `contact.list` | Use when the user wants to see all contacts or filter by type. | — |  |
| `contact.detail` | Use when the user wants full details about a specific contact. | `contact_id` | Tell me about Acme Ltd |
| `contact.archive` | Use when the user wants to archive (soft-delete) a contact. | `contact_id` | Archive the old supplier XYZ Corp |

### GL

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `gl.record_expense` | Use when the user has paid for something and wants to record it as a business expense. | `description`, `amount`, `contact` | Paid £50 for office supplies at Tesco |
| `gl.record_income` | Use when the user received payment from a client or recorded revenue. | `description`, `amount`, `contact` | Received £1,200 from Acme Ltd for consulting |
| `gl.record_transfer` | Use when the user wants to record a transfer between bank accounts. | `from_account`, `to_account`, `amount` | Transfer £500 from current account to savings |
| `gl.journal_entry` | Use when the user wants to record a manual journal entry with debits and credits. | `date`, `postings` | Create a journal entry to correct depreciation |
| `gl.list_transactions` | Use when the user wants to browse or search recent transactions. | — |  |
| `gl.transaction_detail` | Use when the user asks to see a specific GL transaction, journal entry, or double-entry postings. Shows debits and credits per account. IMPORTANT: This is for GENERAL LEDGER transactions ONLY — NOT for invoices. If the user asks about 'invoices', use invoice.list instead. Invoices and GL transactions are DIFFERENT things. | `transaction_id` | Show me the details of transaction TXN-001 |
| `gl.undo_transaction` | Use when the user wants to reverse or delete a previously recorded transaction. | `transaction_id` | Undo the last expense I recorded |
| `migration.capabilities` | Report what this build's Mode A cutover supports — the tool/CMIF versions, atomic commit, schedules and opening items — and, just as importantly, that dimensions and inventory are not supported. Use before planning a migration so the skill does not promise a capability the product lacks. | — | What migration capabilities does this build support? |
| `migration.stage_bundle` | Open a staged Mode A cutover batch for one entity and return its job id, which migration.validate, migration.commit, migration.verify and migration.rollback take. entity_id may be omitted only when exactly one active entity exists. Always supply a fresh idempotency_key: retrying the same key is refused, never a second batch. | `source_platform`, `cutover_date`, `currency`, `idempotency_key` | Stage the Sage cutover for the single active company at 2026-06-30 in GBP |
| `migration.validate` | Dry-run the financial checks on a staged cutover: the opening TB must balance and must not post to 1100/2000, the TB date must equal the cutover, schedules must be dated after it, every account must resolve, and opening items must satisfy their kind's rules. Nothing posts and no approval is required; the answer is {valid, errors, counts}. | `job_id`, `opening_tb` | Validate the opening TB and open items for the staged cutover job |
| `migration.approve` | Record an authenticated second user's approval of a staged Mode A cutover so migration.commit can pass its four-eyes gate. The caller's own identity is the approver — a name typed into the commit payload is not an approval. Commit refuses an approver who is also the committer, and a second approval does not overwrite the first. | `job_id`, `scope`, `payload_hash` | Approve the staged Sage cutover job after reviewing the opening TB |
| `migration.commit` | Commit a staged Mode A cutover in one atomic transaction: the opening TB, every open AR/AP/bank item's clearing journal and every future-dated schedule are posted together, the clearing account is locked inactive, and the batch is verified. The payload's named approval and freeze proof are required; an authenticated user is required to call it. This posts to the ledger. | `job_id`, `opening_tb`, `approval`, `freeze_proof_hash` | Commit the validated cutover with the accountant's approval and the freeze proof |
| `migration.verify` | Prove a cutover from the journals it posted: AR and AP control balances against the open items, a zero clearing balance, and — when statement_balances is supplied — the bank identity. Returns the variance and ok; a non-zero residual is reported, never rounded away. | `job_id` | Verify the cutover, including the bank statement balance on 1200 |
| `migration.rollback` | Reverse a posted Mode A cutover in one atomic transaction: every batch-stamped journal is reversed, the opening items are voided and the clearing account is reactivated. Requires an authenticated user and a reason; an approval of the rollback is optional. Repeating it on a reversed batch is safe. | `job_id`, `reason` | Roll back the cutover — the read-back did not match the source |
| `migration.settle_opening_item` | Post a receipt or payment clearing part or all of a migrated opening AR/AP item. The amount is base-currency pence (the item's outstanding balance is base — no FX rate is accepted). A receipt is AR invoice (Dr bank / Cr AR) or AP credit refund (Dr bank / Cr AP); a payment is AP bill (Dr AP / Cr bank) or AR credit refund (Dr AR / Cr bank). The item settles at zero and leaves the ageing report; a partial leaves it open at the reduced balance. Bank opening items are refused — reconciliation clears those. Replaying the same idempotency_key returns the existing settlement and never posts twice. | `item_id`, `bank_account_id`, `amount_minor`, `settled_on`, `idempotency_key` | Settle the migrated AR invoice INV-MIG-0001 in full from bank account 1200 |

### Bank

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `bank.import_csv` | Use when the user wants to import a CSV bank statement. | `bank_account_id` | Import my Monzo bank statement CSV |
| `bank.import_ofx` | Use when the user wants to import an OFX/QFX bank statement. | `bank_account_id` | Import my HSBC OFX statement |
| `bank.list_accounts` | Use when the user wants to see their connected bank accounts. | — | Show me my bank accounts |
| `bank.add_account` | Use when the user wants to add a new bank account to track. | `name` | Add a new bank account for my savings |
| `bank.transactions` | Use when the user wants to list imported bank transactions. | `bank_account_id` | Show unmatched transactions from my current account |
| `bank.categorize` | Use when the user wants to assign a bank transaction to an account/category. | `bank_transaction_id`, `account_id` | Categorize this transaction as marketing expense |

### Reconciliation

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `recon.start` | Use when the user wants to start a new bank reconciliation session. | `bank_account_id` | Start a bank reconciliation for my current account |
| `recon.match` | Use when the user wants to match a bank transaction to a GL transaction. | `reconciliation_id`, `bank_transaction_id`, `transaction_id` | Match this bank transaction to the recorded expense |
| `recon.create_and_match` | Use when the user wants to create a new GL transaction AND match it to a bank transaction in one step. | `reconciliation_id`, `bank_transaction_id` | Create an expense for this bank transaction and match it |
| `recon.status` | Use when the user wants to check the status of an ongoing reconciliation. | `reconciliation_id` | How's my reconciliation going? |
| `recon.report` | Use when the user wants a summary report of a completed reconciliation. | `reconciliation_id` | Show me the reconciliation report |

### Invoice

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `invoice.create` | Use when the user wants to create a new sales invoice for a customer. Provide the contact name and line items. | `lines` | Create an invoice for CSFI Inc for £550 for consulting |
| `invoice.send` | Use when the user wants to issue a draft invoice whose journal is ALREADY POSTED (approve first: POST /api/v1/invoices/{id}/approve). This archives the PDF and marks the invoice Sent; it does NOT post the journal and refuses with 422 invoice_not_approved until the journal is posted. | `invoice_id` | Send invoice INV-001 to the customer |
| `invoice.list` | Use when the user asks about INVOICES specifically — 'show me invoices', 'do I have any invoices', 'list unpaid invoices'. This returns SALES INVOICES (customer billing documents), NOT general ledger transactions. If the user asks about 'transactions', 'entries', or 'all activity', use gl.list_transactions instead. These are DIFFERENT domains. DO NOT call gl.transaction_detail when the user says 'invoices'. | — |  |
| `invoice.mark_paid` | Use when the user has received payment for an invoice. | `invoice_id` | Mark invoice INV-001 as paid |
| `invoice.credit_note` | Use when the user wants to issue a credit note against an invoice. | `invoice_id` | Issue a credit note for £100 on INV-001 due to overcharge |
| `invoice.overdue` | Use when the user asks about overdue or late payments. | — | Which invoices are overdue? |

### VAT

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `vat.preview_return` | Use when the user wants to see their VAT return before filing. | `start_date`, `end_date` | Show me my VAT return for Q2 2025 |
| `vat.transaction_detail` | Use when the user wants to see which transactions are included in a VAT return. | `vat_period_id` | What transactions are in my Q2 VAT return? |
| `vat.adjustment` | Use when the user needs to make a manual adjustment to their VAT return. | `vat_period_id`, `amount`, `reason` | Add a £50 adjustment for fuel scale charge on my VAT return |
| `vat.audit_trail` | Use when the user wants to see the audit trail or history of VAT changes. | `vat_period_id` | Show me the audit trail for my VAT return |

### Report

| Tool | Use when | Required arguments | Example |
|---|---|---|---|
| `report.run` | Use when the user wants to generate a financial report (P&L, balance sheet, trial balance, aged receivables/payables). | `report_type` | Run a Profit & Loss for last month |
| `report.list` | Use when the user wants to see what reports are available. | — | What reports can I run? |
| `report.schedule` | Use when the user wants to schedule a recurring report. | `report_type`, `frequency` | Send me a P&L report every month |
| `report.trial_balance` | Generate a trial balance showing all accounts with their debit and credit balances. Use this when the user asks for account balances, trial balance, or a summary of all accounts with their current values. | — | Show me the trial balance |

## What this skill does not cover

Company creation/editing beyond the active profile, document upload,
approvals (an agent cannot approve a request), sales-tax returns, FX
settlement/revaluation, e-invoices, user management and bug reports. Use the
REST API or the UI for those; see `MCP_DOCUMENTATION.md` for the boundary
list.
