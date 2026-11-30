
# Agentic Accounting — User Manual

**Version 0.3.0**  
**Last reviewed against code: 2026-11-30 (alembic head 046)**

---

> ## Documentation status — read this first
>
> This manual began as the June 2026 MVP text. Where this text disagrees with
> the code, the code and [`README.md`](README.md) win; for any statement about
> a regulator, a tax regime or a filing, [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md)
> is authoritative and this manual defers to it.
>
> **Reviewed and corrected on 2026-11-30:** FX (explicit-rate documents are
> accepted and translated — there is no rate feed), cash-basis P&L (it exists;
> only the balance sheet and aging are refused), MTD (a real HMRC client with
> MVP limits), VAT audit (adjustments only; contributing entries are computed,
> not stored), the `cash` VAT scheme (posting-date approximation, not payment
> date), the network egress list, and role/audit boundaries. The review in
> [`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md)
> carries the evidence.
>
> **Verified and corrected in this revision (2026-11-29):** installation
> (§2b), the optional Katra profile (§2c), the chat UI's Invoices panel and
> document upload (§3a–3b), contacts, near-duplicates and merge (§3d),
> invoicing (§3e), the invoice tool rows and posting payload (§4b–4c), roles
> (§5), approvals (§6), and document/PDF storage (§10).
>
> **Added for F64 (compliance queue):** cash-basis P&L recognition (§F64),
> EN 16931 e-invoices and their official validation, supplier e-invoice
> import, the hybrid Factur-X PDF (§F64), and the foreign-currency ledger —
> explicit rates, settlement differences and period-end revaluation for AR
> and AP (§F64).
>
> **Added for F63 (multi-jurisdiction):** choosing a country at Add Company
> and what each field means (§2d), tax registrations (§2d, §3e), a US invoice
> and why one state is used automatically (§3e), the sales-tax return and its
> remittance draft, the VAT summary and the UK-only MTD gate (§3g), report
> wording and the cash-basis refusal (§3h), and which currency an invoice
> prints (§3e).
>
> **Not implemented — do not rely on these:**
> - The chat itself is not the same surface as the tools. It supports 11
>   transaction skills and 5 query types; it has no conversational
>   bank-import, reconciliation, VAT, recurring, transaction-list or undo
>   command, and it cannot approve an invoice. Invoices are created in the
>   **Invoices panel**, and admin work (COA, contacts, entities, accounts,
>   reports, books) is done through forms. Document upload is the paperclip
>   in the chat.
> - Invoice **email delivery** is not implemented: `send` archives the PDF
>   and marks the invoice sent; nothing leaves the machine.
> - There is no customer-facing invoice link. `viewed_at` is written only by
>   `PATCH /api/v1/invoices/{id}/viewed`, which nothing links to.
> - “Mark as paid” does not post income; `mark_paid` changes status and the
>   contact balance only.
> - Personas (Professional/Friendly/Minimal) do not exist; the prompt is
>   fixed.
>
> The conversation examples below show the intended phrasing. When a
> paragraph says the UI cannot do something, that is the current state, not
> a roadmap.

---

## Table of Contents

1. [Introduction](#1-introduction)
2. [Installation & Setup](#2-installation--setup)
   - [2a. System Requirements](#2a-system-requirements)
   - [2b. Installation](#2b-installation)
   - [2c. Optional: Enable Cognitive Memory (Katra)](#2c-optional-enable-cognitive-memory-katra)
   - [2d. First-Time Setup](#2d-first-time-setup)
3. [Pathway A: User-Directed (Chat UI)](#3-pathway-a-user-directed-chat-ui)
   - [3a. Starting the Chat UI](#3a-starting-the-chat-ui)
   - [3b. Daily Bookkeeping](#3b-daily-bookkeeping)
   - [3c. Chart of Accounts](#3c-chart-of-accounts)
   - [3d. Contacts](#3d-contacts)
   - [3e. Invoicing](#3e-invoicing)
   - [3f. Bank Import & Reconciliation](#3f-bank-import--reconciliation)
   - [3g. VAT & MTD](#3g-vat--mtd)
   - [3h. Reports](#3h-reports)
   - [3i. Reporting a Bug](#3i-reporting-a-bug)
4. [Pathway B: AI Agent-Directed (MCP Tools)](#4-pathway-b-ai-agent-directed-mcp-tools)
   - [4a. Setting Up Your Agent](#4a-setting-up-your-agent)
   - [4b. MCP Tool Reference](#4b-mcp-tool-reference)
   - [4c. Agent Conversation Examples](#4c-agent-conversation-examples)
   - [4d. Cross-Agent Memory with Katra](#4d-cross-agent-memory-with-katra)
5. [Multi-User Setup](#5-multi-user-setup)
6. [Approval Workflows](#6-approval-workflows)
7. [Recurring Transactions](#7-recurring-transactions)
8. [Bank Rules Engine](#8-bank-rules-engine)
9. [Troubleshooting](#9-troubleshooting)
10. [Data Privacy & Backup](#10-data-privacy--backup)
   - [Katra Data Backup & Restore](#katra-data-backup--restore)
11. [Uninstall](#11-uninstall)

---

## 1. Introduction

Agentic Accounting is an **LLM-native double-entry accounting system** for small businesses in the **UK, the US and the EU**. It manages real business finances — chart of accounts, general ledger, contacts, bank imports, reconciliation, invoicing, VAT and sales tax, and financial reports — with the **financial data at rest stored locally** (Postgres, Redis, MinIO on your machine). It is not fully offline: the LLM is a network service by default, and several optional features leave the machine. See §10 and [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md) for the complete egress list — point `LLM_API_URL`/`LLM_VAULT_URL` at a local model to keep the accounting text on your network.

### Who It's For

- **Sole traders**, **limited companies**, and **partnerships** in the UK
- **US LLCs, S-corps, C-corps and sole proprietors**, and **EU limited companies and sole traders**
- Business owners who want conversational bookkeeping without learning accounting software
- Accountants and bookkeepers managing multiple clients
- Developers and power users who want to automate accounting via AI agents

Each company is set up in its own country and keeps its books in **one base
currency** (GBP, USD or EUR). A document can be in a foreign currency when
the caller states the transaction-date rate; its journal is translated into
the base currency, settlement realises the difference, and a period end can
retranslate what is still open. There is no rate feed and no inferred rate —
see §F64.

### Two Operating Modes

Agentic Accounting offers two distinct pathways to the same underlying system:

| Pathway | How You Interact | Best For |
|---|---|---|
| **Pathway A: User-Directed** | Typing natural language in a chat UI (`http://localhost:3002`, `--profile ui`) | Day-to-day bookkeeping by business owners; quick lookups; anyone who prefers typing questions |
| **Pathway B: AI Agent-Directed** | An MCP-compatible AI agent (Claude Code, OpenClaw, Kolega Code) calls tools autonomously on your behalf | Complex multi-step workflows; batch operations; developers integrating accounting into agent pipelines |

Both pathways end at the same accounting API (port 8000), but only Pathway B goes through the MCP gateway (port 3200): the chat UI calls the API directly (its own session token), while an AI agent calls the gateway's 44 tools. They differ in how you issue commands — directly in a chatbox or through an agent that reasons and chains tools together.

> **Key Concept:** You do not need an AI agent to use the system. The Chat UI (Pathway A) gives you the same conversational experience directly. Use Pathway B when you want an AI agent to handle multi-step reasoning, schedule recurring reports, or integrate accounting into your developer workflow.

---

## 2. Installation & Setup

### 2a. System Requirements

| Requirement | Minimum | Recommended |
|---|---|---|
| **Operating System** | macOS, Linux, or Windows (WSL2) | macOS 14+ / Ubuntu 22.04+ |
| **RAM** | 4 GB | 8 GB |
| **Disk Space** | 2 GB free | 10 GB free (for stored documents) |
| **Docker** | Docker 24+ with Docker Compose v2 | Latest stable |
| **Python** | 3.11+ (development only) | 3.12+ |
| **Available Ports** | 3002, 3200, 5432, 6379, 8000, 9000, 9001 | These must not be in use (add 3068 for Formance and 3113/9013 for Katra) |

**Optional (Pathway B only):**
- Claude Code (Claude Desktop or VS Code extension)
- OpenClaw agent
- Kolega Code agent
- Any MCP-compatible SSE client

### 2b. Installation

The stack does not come up from a bare `docker compose up -d`: every secret
is required (`${VAR:?…}`), and the Katra services are behind a profile. The
working sequence is:

```bash
# Step 1: Clone the repository
git clone https://github.com/Occams-Shaver-Group/Ledger.Chat-Self-Hosted.git
cd agentic-accounting-v3

# Step 2: Copy the variable list and fill in the secrets
cp .env.example .env

# Step 3: Provide an LLM key (chat and "books in plain English" need one)
export LLM_API_KEY=...            # DeepSeek by default
# ...or point at a Katra vault secret instead of holding a key:
# export LLM_VAULT_URL=http://127.0.0.1:9012
# export LLM_VAULT_SECRET_ID=team:my-team/DEEPSEEK_API_KEY

# Step 4: JWT keys (one pair per deployment) — BEFORE the first `up`.
# Compose interpolates ${JWT_PRIVATE_KEY:?} and ${JWT_PUBLIC_KEY:?}, so a
# start without them fails before any container is created.
./scripts/gen-jwt-keys.sh    # paste the two printed lines into .env

# Step 5: Start the core services (the four accounting-katra-* services
# are optional and sit behind the `katra` profile)
docker compose up -d postgres redis minio formance-postgres formance-ledger accounting-api

# Step 6: The API container runs `alembic upgrade head` in its entrypoint
# before serving (head 046). Without Docker, the manual step is:
# docker compose run --rm accounting-api alembic upgrade head

# The 14 default tax rates come from a service, not a migration. The API
# seeds them at startup (idempotent, never overwriting a rate you edited),
# so a fresh install needs no separate command; starting accounting-api is
# enough.

# Step 7: Gateway and UI
docker compose up -d mcp-gateway
docker compose --profile ui up -d chat-ui
```

The first registration on an empty database creates the owner without a
token (`POST /api/v1/auth/register`); every later registration needs an
owner/admin token. The UI asks for those credentials once and keeps them in
an HttpOnly session cookie.

**What runs:**
- PostgreSQL 16 (application tables) and Formance Postgres (ledger)
- Redis 7 (chat state)
- MinIO (object store — documents are stored in Postgres, not here)
- Accounting API (FastAPI on port 8000)
- MCP Gateway (port 3200, matching the compose mapping and the image)
- Formance Ledger (v2, cross-check engine, port 3068)
- Chat UI (host port 3002, only with `--profile ui`)

**Verify:**

```bash
docker compose ps                  # nine of the twelve services define
                                   # healthchecks; chat-ui and two Katra
                                   # services (server, minio) do not
curl http://localhost:8000/health  # → {"status":"ok"}
curl http://localhost:3200/health  # → {"status":"ok","auth":"token"} (503 degraded if the API is down)
```

### 2c. Optional: Cognitive Memory (Katra)

Katra-Agentic-Memory provides persistent, searchable memory across sessions.
In `docker-compose.yml` it is **four services behind the `katra` profile** —
`accounting-katra-mongo`, `accounting-katra-redis`,
`accounting-katra-minio` and `accounting-katra-server` (MCP on 3113, HTTP
API on 9013). They are not started by default: `KATRA_ENABLED`
defaults to false, so `docker compose up -d` brings up the bookkeeping stack
with no memory appliance. Start it explicitly with
`docker compose --profile katra up -d`, then set `KATRA_ENABLED=true` and
`KATRA_MCP_URL` in `.env`.

The Katra source is expected at `../Projects/katra` next to this repo
(override with `KATRA_BUILD_CONTEXT`); without that checkout the profile's
build fails. Leaving the profile off needs no Katra checkout.

The API reaches Katra through `KATRA_MCP_URL`
(`http://accounting-katra-server:3113/mcp`) and `KATRA_API_KEY`. If Katra is
unreachable the accounting flows still run; memory features degrade.

> Reality check: the chat UI does **not** send conversations to Katra. Katra
> is used by the agent-directed pathway and by the optional vault-backed LLM
> transport (contract F43). The “four memory types” below describe Katra
> itself, not what this application currently stores.

**Katra provides:**
- Episodic memory (conversation turns), semantic search, a knowledge graph
  and temporal summaries — when a client writes them.

### 2d. First-Time Setup

Before you can record anything, the system needs to know about your business. This setup works identically whether you use the Chat UI (Pathway A) or an AI agent (Pathway B).

#### Adding a company (Add Company)

The form is **country-driven**: the country decides which legal types the
form offers, and the framework, currency, fiscal year and tax registration
follow from it. The Add Company form loads that table from
`GET /api/v1/entities/setup-options` — the one public route in the entities
module, because the form needs it before any other entity call.

| Field | What it means |
|---|---|
| **Company name** | The seller name printed on invoices |
| **Country** | `GB`, `US`, `DE`, `FR`, `IE` or `NL`. Changing it re-fills the legal types, framework, currency and tax-registration block |
| **Legal type** | Only the country's own list (see below). It selects the chart of accounts together with the tax flag |
| **Framework** | The reporting framework the company keeps: `uk-gaap` or `ifrs` for GB, `us-gaap` for the US, `ifrs` for the EU. It changes report **wording**, not the numbers |
| **Currency** | Read-only, the country's own: GBP, USD or EUR. This is the **base** currency; foreign-currency documents are recorded at an explicit rate (§F64) |
| **Fiscal year start** | `MM-DD`, defaulted from the country: `04-06` for GB, `01-01` for the US and EU |
| **Accounting basis** | `accrual` (default) or `cash`. See §3h for what a cash company can and cannot report |
| **Tax registration** | GB: a *VAT registered* tick and a VAT number; US: one or more **states**; EU: a **VAT ID**. The company's stored VAT scheme does **not** drive returns — the scheme is chosen per VAT period (§3g) |

| Country | Legal types | Framework | Currency | Fiscal default | Tax registration |
|---|---|---|---|---|---|
| **GB** | `limited_company`, `sole_trader`, `partnership`, `micro_entity`, `property_landlord`, `other` | `uk-gaap`, `ifrs` | GBP | `04-06` | VAT number + scheme (`standard`, `cash`, `flat_rate`) |
| **US** | `llc`, `s_corp`, `c_corp`, `sole_prop` | `us-gaap` | USD | `01-01` | State registrations (each at a seeded blended rate) |
| **DE / FR / IE / NL** | `eu_limited`, `eu_sole_trader` | `ifrs` | EUR | `01-01` | VAT ID |

**Tax registration.** A GB company ticks *VAT registered*, enters its VAT
number and picks a scheme; the number is what prints on the invoice. A US
company selects the states it holds a permit in — each becomes an active
registration at the seeded rate, and an invoice line is taxed under one of
them. An EU company enters its VAT ID, which is what marks it registered.

**The chart of accounts is resolved on the server**, from country + legal type
+ tax flag, when the request omits `template_name` — the form names no
template, and the old client-side `uk_<type>_<vat>` rule is gone. A caller
that sends `template_name` explicitly gets that chart if the file exists.
There are 11 charts: the 8 UK ones plus `us_llc_accrual`, `us_c_corp_accrual`
and `eu_generic_ifrs`. The chart is preflighted: if the resolved template does
not exist, the API answers **422 before the company row is created**. The
preflight covers the chart only — setup runs after the entity is committed, so
a later setup failure can still leave a company without books.

The **form** fills country, framework, currency and tax system from the
profile and validates them against each other: a USD company cannot be
declared in GBP, and omitting `tax_system` on a US company can no longer put
it under UK VAT. The **raw API** requires `framework` and `legal_type` for
non-GB entities — only currency, tax system and fiscal year default there.

#### The "Set Up My Business" Conversation

> **Current reality.** The chat UI has no setup wizard. Create the entity in
> the UI (“Add company” form) or via `POST /api/v1/entities/`, then initialise
> its books with `POST /api/v1/entities/{entity_id}/setup`, which loads the
> server-resolved COA template and opening balances. The conversational wizard
> described below is the intended flow and is **not implemented** in the
> current orchestrator.

Start a conversation with:

> **"Set up my business"**

The system will guide you through five steps. You answer questions conversationally.

**Step 1: Business Type**

Choose one of:
- **Sole Trader** (with or without VAT registration)
- **Limited Company** (Ltd Co, with or without VAT)
- **Partnership** (with or without VAT)

Also available:
- **Micro-Entity Simplified** — minimal COA for very small businesses
- **Property Landlord** — specialised template for property rental income

This choice determines your default Chart of Accounts template (see below).

**Step 2: VAT Registration Status**

- **VAT-registered**: You charge VAT on sales and reclaim VAT on purchases. Standard, Cash Accounting, or Flat Rate scheme.
- **Not VAT-registered**: Simpler accounting; no VAT tracking needed. (Flat Rate scheme not available.)

> You can change your VAT status later. The system will handle the transition.

**Step 3: Chart of Accounts (COA) Template**

Based on your business type and VAT status, the system selects a COA template.
The UK charts:

| Template | Accounts | Use Case |
|---|---|---|
| `uk_sole_trader_no_vat` | 44 | Sole trader below VAT threshold |
| `uk_sole_trader_vat` | 59 | VAT-registered sole trader |
| `uk_limited_company_no_vat` | 54 | Ltd Co below VAT threshold |
| `uk_limited_company_vat` | 69 | VAT-registered Ltd Co (full range) |
| `uk_partnership_no_vat` | 49 | Partnership below VAT threshold |
| `uk_partnership_vat` | 64 | VAT-registered partnership |
| `micro_entity_simplified` | 34 | Minimal accounts for micro-entities |
| `property_landlord_vat` | 49 | Property income with VAT |

and the F63 charts: `us_llc_accrual` (LLC and S-corp), `us_c_corp_accrual`
(C-corp) and `eu_generic_ifrs` (DE, FR, IE and NL). An unregistered
`property_landlord` takes `uk_sole_trader_no_vat` and `other` takes the
sole-trader chart — a real chart beats a missing one.

All templates follow UK-standard 4-digit numbering:
- **1000–1999**: Assets (bank accounts, debtors, fixed assets)
- **2000–2999**: Liabilities (creditors, loans, VAT payable)
- **3000–3999**: Equity (capital, drawings, retained earnings)
- **4000–4999**: Revenue (sales, other income)
- **5000–6999**: Expenses (cost of sales, overheads)

You can customise the COA at any time (see Section 3c).

**Step 4: Financial Year End**

Set your financial year end date (e.g., "31 March" or "5 April"). The Add
Company form takes the start as `MM-DD` and defaults it from the country
(`04-06` for GB, `01-01` for the US and EU). This determines:
- Default reporting periods
- VAT quarter boundaries (if applicable)
- Year-end closing procedures

**Step 5: Preferred Persona**

Choose how the system talks to you:
- **Professional**: Formal, precise, full sentences. Best for accountants.
- **Friendly**: Warm, conversational, encouraging. Best for business owners new to bookkeeping.
- **Minimal**: Short, terse, results-only. Best for power users and developers.

You can change your persona at any time:
> **"Switch to minimal persona"**

**Step 6: Add Bank Accounts**

Add at least one bank account so you can track balances:

> **"Add my Barclays business current account, sort code 20-00-00, account number 12345678"**

You can add multiple accounts (current, savings, credit card, PayPal, etc.).

---

## 3. Pathway A: User-Directed (Chat UI)

### 3a. Starting the Chat UI

The Chat UI is an optional service (not started by default):

```bash
docker compose --profile ui up -d
```

Open your browser to:

```
http://localhost:3002
```

You will see the ledger.chat interface: an entity switcher, panes for books,
contacts, invoices, entry preview and Financial Reports, admin forms for the
chart of accounts and accounts, and a chat panel.
There is **no automatic “Set Up My Business” wizard** — create the company
with the “Add company” form (or `POST /api/v1/entities/`), then initialise its
books with `POST /api/v1/entities/{id}/setup`.

**How the chat works:**
- Type natural language into the chatbox
- The API asks the LLM to classify the message into one of 11 constructor
  skills (expense, income, transfer, sales/purchase invoice and their
  payments, prepayment, …) or one of 5 query types (`trial_balance`,
  `account_balance`, `accounts`, `contacts`, `pending`)
- It builds a **draft** which you review and approve; nothing posts until you
  approve it
- The chat itself cannot create invoice records, import banks, run
  reconciliation, file VAT, manage recurring templates or undo a posted
  entry — use the forms, the Invoices panel or the API for those
- The paperclip uploads a PDF/JPG/PNG as a bill; the extraction becomes a
  draft in Entry preview (see §3b)

**The right-hand pane.** The **Invoices** panel sits below the chat and above
**Entry preview**; **Financial Reports** follow, and **Books in plain
English** and **Contacts** sit above the chat. The Invoices panel lists
invoices; `+ New` opens an expandable card that creates a draft with lines in
the company's currency and a tax rate per line (the four UK VAT rates on a GB
company, or a state picker on a US one); clicking an invoice shows its card. The
draft's DR/CR is rendered into the shared Entry preview, where Approve and
Reject sit. Once the journal is posted, the card offers Download PDF and
Send. The seller's address on the printed invoice comes from 🏢 Company →
Edit.

**Reading the screen.** Every pane has a chevron (▾) in its header: click it
and the pane collapses to its header, hiding the detail but keeping the title —
useful when the screen is visible to other people. The collapsed state is
remembered per pane across reloads. The Invoices list is filtered by **issue
date** (`Issued` → *This month*, *Last 30 days*, *Last 90 days*, *This year*,
*All time*, or a custom range); the number beside the title is how many
invoices matched, and `showing 50 of N` appears when more matched than fit.
A draft opens **already in edit mode**, because a draft with no journal is
meant to be corrected; a draft that has an approval pending opens read-only
and says why.

**Keyboard shortcuts:**
- `Enter` — send message
- `Shift+Enter` — new line (multi-line messages)
- `Up Arrow` — recall last message (edit & resend)

### 3b. Daily Bookkeeping

Everyday bookkeeping is conversational. Here are the patterns. The worked
examples in this manual are in pounds because the sample company is a UK
one; a US or EU company's chat shows `$` or `€`, and the amounts are always
in that company's own currency — nothing is converted.

#### Recording an Expense

> **You:** Paid £50 for office supplies at Tesco  
> **System:** Got it. Recording an expense of £50.00 to Office Supplies. Is that with standard 20% VAT?  
> **You:** Yes  
> **System:** Recorded. Expense £50.00 + £10.00 VAT = £60.00 total from your current account.

**What happens:** A double-entry transaction is created:
- Debit: Office Supplies (Expense) £50.00
- Debit: VAT Input (Asset) £10.00
- Credit: Bank Current Account (Asset) £60.00

#### Uploading a Bill

Use the paperclip in the chat to attach a supplier invoice or receipt
(PDF, JPG or PNG). The chat path caps the file at 10 MB; the standalone
`POST /api/v1/documents/upload` endpoint accepts up to 25 MiB.

The bytes are kept — stored in Postgres under their SHA-256 content address,
not discarded — and linked to the draft they justify. Extraction turns the
document into a draft in Entry preview; confirming it posts through the same
approval gate as any other entry.

Two checks apply to bills:

- **The supplier's own number is kept.** If extraction reads an invoice
  number, it is stored with the entry and a second entry for the same
  supplier and number is refused with **409 `duplicate_document`**.
- **A near-duplicate supplier is asked about.** If the name resembles an
  existing contact, the preview asks which card to use instead of silently
  creating “RYMAN STATIONERY” beside “Ryman”.

The ledger description is composed from the facts — contact, document noun,
reference and date (`Jersey Telecom invoice JT-2026-8841, 12 Nov 2026`), one
line and at most 120 characters, never the raw OCR blob. With no contact
known, the fallback is the first non-empty extracted line, capped at 80
characters.

#### Recording Income

> **You:** Received £1,200 from Acme Ltd for consulting  
> **System:** Recording income of £1,200.00 from Acme Ltd. VAT rate?  
> **You:** 20%  
> **System:** Recorded. Income £1,200.00 (£1,000.00 net + £200.00 VAT) to Consulting Revenue.

#### Recording a Bank Transfer

> **You:** Transferred £1,000 from current to savings  
> **System:** Recorded. £1,000.00 transferred from Current Account to Savings Account.

#### Listing Transactions

> **You:** Show me last month's transactions  
> **System:** *[Displays a table of all transactions from the previous calendar month]*

Filtering options:
- `"Show transactions for June 2026"`
- `"Show all expenses with Acme"`
- `"Show transactions in Marketing account"`
- `"Last 20 transactions"`

#### Viewing Transaction Details

> **You:** Show me transaction JE-2026-0042  
> **System:** *[Displays the full journal entry with all postings, VAT lines, contact, and status]*

#### Undoing a Mistake

> **You:** Undo that last entry  
> **System:** You want to reverse "Office Supplies at Tesco — £50.00"? This cannot be deleted; I'll create a reversing entry. Confirm?  
> **You:** Yes  
> **System:** Reversed. New entry JE-2026-0043 cancels JE-2026-0042. Both remain in your audit trail.

> **Important:** Transactions are never deleted. Undo creates a compensating reversing entry, and both entries remain. That is the record-keeping part — but the audit trail is a three-event timeline (created / posted / reversed) with **no per-user attribution** and no immutable event log, so do not present it to an auditor as a full change history.

If you know the transaction ID:
> **You:** Undo transaction JE-2026-0042

### 3c. Chart of Accounts

#### Listing Your COA

> **You:** Show my chart of accounts  
> **System:** *[Displays all active accounts grouped by category with codes, names, types, and VAT rates]*

To see inactive accounts:
> **You:** Show all accounts including inactive ones

#### Adding an Account

> **You:** Add a new account called Marketing Expenses under 5210  
> **System:** Got it. Category: Expense, Type: Expense. What VAT rate?  
> **You:** 20% standard  
> **System:** Created. Account 5210 — Marketing Expenses (Expense, Standard VAT 20%).

You can specify everything at once:
> **You:** Add account 5210 Marketing, Expense category, 20% standard VAT

#### Editing an Account

> **You:** Rename account 6100 to Software Subscriptions  
> **System:** Updated. Account 6100 renamed to Software Subscriptions.

#### Setting VAT Rates

> **You:** Set VAT rate on account 4000 to zero-rated  
> **System:** Updated. Account 4000 (Sales) VAT rate set to 0% (zero-rated).

Valid VAT rates: `20%`, `5%`, `0%`, `exempt`

### 3d. Contacts

Contacts are customers, suppliers, or both. The system tracks balances and transaction history per contact.

#### Creating a Contact

> **You:** Add ABC Ltd as a customer, email john@abcltd.com, phone 020 7946 0000  
> **System:** Created. ABC Ltd (customer). Email: john@abcltd.com, Phone: 020 7946 0000.

> **You:** Add Office Supplies Ltd as a supplier, email orders@officesupplies.co.uk  
> **System:** Created. Office Supplies Ltd (supplier). Email: orders@officesupplies.co.uk.

Contact types: `customer`, `supplier`, `both`, `other`.

#### When a Name Looks Familiar

Capturing a bill runs a similarity check over the active contacts. A name
close to an existing card (`RYMAN STATIONERY` beside `Ryman`) does not create
a second contact: the draft asks which card the bill belongs to, with the
closest suggestion. Answering that question is what stamps the counterparty;
the entry cannot post until a counterparty is named.

#### Merging Duplicate Contacts

If two cards already exist, fold one into the other with
`POST /api/v1/contacts/{id}/merge` and `{"source_id": "<the duplicate>"}`
(owner or admin). The target keeps its id; every contact reference moves to
it, the three balance counters are summed, and the source is **archived**.
Nothing is deleted — the retired card keeps its name and archived status for
the audit trail, but releases its `email` and `vat_number` to the target
(both are UNIQUE across live and archived cards). A self-merge, an
already-archived card or a cross-type merge (customer into supplier) is
refused with 422.

Merge is an API and UI action; **no MCP tool wraps it**.

#### Listing Contacts

> **You:** Who are my suppliers?  
> **System:** *[Lists all active supplier contacts]*

> **You:** Show all contacts  
> **System:** *[Lists all active contacts of all types]*

#### Viewing Contact Details & Balance

> **You:** Show ABC Ltd's balance  
> **System:** ABC Ltd — Total Invoiced: £12,500.00 | Total Paid: £8,200.00 | Owing: £4,300.00. Status: Active.

#### Editing a Contact

> **You:** Update Acme Ltd's phone to 020 7946 1111  
> **System:** Updated. Acme Ltd phone number changed.

#### Archiving a Contact

> **You:** Archive old supplier XYZ Corp  
> **System:** Archived. XYZ Corp moved to archive. Historical transactions preserved.

Archived contacts are hidden from lists but preserved in the database.
There is no unarchive endpoint; merge also uses archive to retire the
duplicate while keeping its row.

### 3e. Invoicing

#### Creating an Invoice

> **You:** Create invoice for ABC Ltd: 10 hours consulting at £80/hr plus VAT  
> **System:** Draft created for ABC Ltd. 10 hours × £80.00 = £800.00 + £160.00 VAT (20%) = £960.00. Issue date today, due in 30 days. The DR/CR is in Entry preview; approve it when you are ready.

In the chat UI, `+ New` in the **Invoices** panel opens a card with the
customer, issue date and due date (defaulted from the customer's
`payment_terms`: “Net 30” → 30 days, “Due on Receipt” → 0, anything else →
30), plus lines in the company's currency with a tax rate per line (`20%`,
`5%`, `0%`, `exempt` on a VAT company; a state on a US one). Via the API the
draft is
`POST /api/v1/invoices` with `contact_id`, `issue_date`, `due_date` and at
least one line; `unit_price` is in **minor units** — pence for a GBP company,
cents for a USD one.

Creating a draft assigns no invoice number and posts nothing. The number is
assigned on approval, so `INV-YYYY-NNNN` appears only once the invoice has
been approved. The card shows the number it *would* receive —
“Will be issued as INV-2026-0007 on approval” — and says plainly that the
number is taken at approval, so another draft approved first would take it. Numbering is `MAX(suffix)+1`: rejecting the highest draft
reuses its number, while rejecting a lower draft leaves a permanent gap;
cancelling keeps the number on the cancelled row.

Invoice statuses: **Draft** — editable in place with `PATCH /api/v1/invoices/{id}`
(customer, dates, lines and notes; totals are recomputed) **until a journal
exists** for it. Once an approval has been started the draft refuses the edit
(422 `invoice_not_editable`) and must be rejected and recreated, because the
journal is append-only. “Approved but unsent” is still a draft with a posted
journal, so it is read-only too. **Sent** (immutable; corrections by credit
note), **Viewed** (set only by `PATCH /api/v1/invoices/{id}/viewed`, which
nothing links to), **Paid**, **Overdue**, **Cancelled**.

#### A US company's invoice: which state?

A line's rate is any parseable label (`8.25%`, `19%`, `20%`), stored as
integer **basis points**. On a **VAT** company the label *is* the tax and must
be stated (`20%`, `5%`, `0%`, `exempt`).

On a **US (sales-tax)** company the line names the **state** instead —
`tax_state: "OH"` (or the registration's `tax_jurisdiction_id`) — and the
registration's rate is used; the label is a human note, not the arithmetic.
When the company is registered in exactly one state you can leave it out:
one possible answer is a fact, not a guess. When it is registered in several
and you name none, the API **refuses and lists the states the company is
registered in**; an unregistered state is refused the same way. In the UI the
invoice card offers the state; in chat the assistant **asks which state**
rather than picking one.

A stated `0%` or `exempt` is honoured as an exempt sale and recorded with no
jurisdiction — but naming a state **and** stating zero is refused.

#### Where the tax posts

The tax leg credits **2200 Sales Tax Payable** for a US company and **2210
Output VAT** for a VAT one. US sales tax is **never recoverable**: the US
charts have no input-tax account. `reverse_charge` is a VAT-only flag, legal
only at a zero rate; a reverse-charged invoice prints “Reverse charge: VAT to
be accounted for by the recipient.”

#### Which currency the invoice prints

The invoice's **document currency**, which is the company's base currency
unless the invoice was created with a foreign currency and an explicit
exchange rate. The PDF prints its **symbol** (`$1,200.00`, `€1,200.00`) and
keeps the currency code row; an unknown code prints the code itself
(`JPY 1,234.56`) rather than a guessed symbol. The journal is always in the
base currency at the transaction-date rate; reporting never converts one
company's books into another's. If the symbol on a base-currency invoice is
wrong the company's currency is wrong: it defaults from the country at Add
Company, and changing it on an existing company means moving the country,
framework and tax system with it — a half-move is refused.

#### Approving an Invoice

Approval is the step that creates and posts the journal:

1. `GET /api/v1/invoices/{id}/preview` shows the legs that would post:
   Accounts Receivable **1100** debited with the gross, Revenue **4000**
   credited with the net, and the tax liability credited with the tax —
   **2210 Output VAT** on a VAT company, **2200 Sales Tax Payable** on a US
   one (no tax leg when the invoice has no tax).
2. `POST /api/v1/invoices/{id}/approve` assigns `INV-YYYY-NNNN`, creates the
   journal and runs the approval gate (`ensure_approved`). Below 500 (in the
   company's currency) the journal posts at once. At or above 500, when a
   decision is still needed, the reply is **200** with
   `status: "pending_approval"` and an `approval_id`; the journal stays a
   draft, and calling approve again after the request is granted posts it.
   Approval is idempotent: a posted journal is returned as `posted` and is
   not posted twice.

There is **no `invoice.approve` MCP tool**. Approval is the UI's Approve
button or the API call above. `send` cannot substitute for it: see below.

> **Single-user books.** At or above the threshold with no independent
> approver, the request is decided at creation and recorded as
> **self-authorised** (`solo_approver`, the requester as approver, a comment
> saying it is not a second signature), rather than being left pending for a
> person who does not exist. That shortcut is role-gated: a requester whose
> role is not owner/admin/accountant/bookkeeper is not auto-decided. See §6.

#### Sending an Invoice

> **You:** Send invoice INV-2026-0012  
> **System:** INV-2026-0012 marked as sent. The PDF that was issued is archived.

Sending **does not touch the ledger**. It requires the journal to be
**posted** first; otherwise the call fails with **422
`invoice_not_approved`**. On success it renders the PDF, stores it
(content-addressed, linked to the invoice) and marks the invoice `sent` in
the same commit.

> **Important:** there is **no email delivery and no customer-facing link**.
> “Send” archives the document and changes the status; nothing leaves the
> machine. `viewed_at` is written only by `PATCH /api/v1/invoices/{id}/viewed`,
> which nothing links to.

#### Seller Identity on the PDF

The invoice prints the seller's real identity, taken from the active entity:
`name`, `address_line1`, `address_line2`, `city`, `postcode`, `country`,
`company_number`, `email`, `phone`, and the VAT number when the entity is
VAT-registered. There is no fallback address: if `name`, `address_line1`,
`city` or `postcode` is missing (or `vat_number` when VAT-registered),
rendering is refused with **422 `seller_identity_incomplete`** and a
`missing_fields` list. A refused invoice is better than a false document.

The two registration lines are labelled by jurisdiction: **Company No** /
**VAT** (GB), **EIN** / **Sales tax permit** (US), **Registration No** /
**VAT ID** (EU). Each prints only when the value exists, and the tax line
also requires the company to be marked tax-registered. The fields do not
change with the label — `company_number` carries the registration number and
`vat_number` the tax number.

Fill these in 🏢 Company → Edit (the Company modal), or via
`PATCH /api/v1/entities/{id}`. An invoice stores the entity it books to
(`invoices.entity_id`, migration 034), so the seller block and the ledger
posting read the same scope and cannot disagree. Only a legacy row with no
stored entity falls back to "the single active entity" — and that fallback
refuses with 409 `ambiguous_invoice_entity` when several are active, rather
than guessing.

#### Downloading the Archived Copy

`GET /api/v1/invoices/{id}/pdf`:

- a **sent** invoice serves the **archived bytes** it issued
  (`X-Invoice-PDF-Source: archived`), so later edits cannot change the copy
  the customer received;
- a **draft that has never been sent** is rendered on demand
  (`X-Invoice-PDF-Source: rendered`);
- a sent invoice with no archive is **409 `invoice_pdf_not_archived`** — a
  deliberate dead end, because a re-render is not the document that went
  out.

#### Cancelling or Rejecting a Draft

- `POST /api/v1/invoices/{id}/reject` discards a **draft**. If its journal is
  also still a draft, that is deleted with it; nothing posted, so nothing is
  reversed. An approved draft whose journal already posted cannot be
  rejected (**422 `invoice_already_posted`**) — cancel it instead.
- `POST /api/v1/invoices/{id}/cancel` is for a **draft** invoice, including
  an approved-but-unsent one whose journal is posted. For a posted journal it
  posts a **reversing journal** (append-only). Cancel is guarded by status,
  so a second call is **422** (`InvoiceLifecycleError`): it cannot reverse
  twice, but it is not idempotent either. A **sent** invoice cannot be
  cancelled — issue a credit note instead.

#### Marking an Invoice as Paid

> **You:** Mark invoice INV-2026-0012 as paid  
> **System:** INV-2026-0012 marked as Paid. Contact AR balance updated.

`mark_paid` changes the invoice status (from `sent`, `viewed` or `overdue`)
and the contact's balance. It does **not** create a bank receipt or post an
income transaction — record the receipt separately.

#### Credit Notes

> **You:** Create a credit note against invoice INV-2026-0012 — overcharge on hosting  
> **System:** Credit Note CN-2026-0005 created for the full invoice value. The original is marked cancelled.

Credit notes take `CN-YYYY-NNNN` references and are linked to the original
invoice. The route exposes `reason` only: the credit is the **full value** of
the invoice (there is no partial-amount parameter), and the original is
marked cancelled.

#### Overdue Check

> **You:** Which invoices are overdue?  
> **System:** *[Lists the `sent`/`viewed` invoices past their due date — the ones this call has just moved to `overdue` — with days overdue and amounts]*

`GET /api/v1/invoices/overdue` selects only invoices with `status in
("sent", "viewed")` and a past due date, transitions them to `overdue`, and
returns just those newly transitioned rows. Invoices already `overdue` from
an earlier call are **not** returned.

> **You:** Send reminders for all overdue invoices  
> **System:** Not implemented — no reminder email is sent.

### 3f. Bank Import & Reconciliation

#### Importing Bank Statements

**CSV Import:**
> **You:** Import my Barclays CSV statement  
> **System:** Which bank account?  
> **You:** Barclays current  
> **System:** Where is the file? I need the path on your machine.  
> **You:** /Users/john/Downloads/barclays_june2026.csv  
> **System:** Imported. 47 transactions from Barclays Current Account. 3 duplicates skipped. 44 new lines ready for categorization.

**OFX Import:**
> **You:** Import my HSBC OFX statement for account HSBC current  
> **System:** Same flow — provide file path. OFX v1.02, v2.1, and v2.2 supported.

**Supported bank formats (CSV auto-detection):**

| Bank | Auto-Detected? | Notes |
|---|---|---|
| Barclays | ✅ | Date, Description, Amount columns |
| HSBC | ✅ | Date, Description, Debit, Credit columns |
| Lloyds | ✅ | Standard CSV export |
| NatWest | ✅ | Standard CSV export |
| Monzo | ✅ | Monzo export format |
| Starling | ✅ | Starling export format |
| Revolut | ✅ | Revolut export format |
| Generic | ⚠️ | Manual column mapping required |

#### Reconciliation

Reconciliation matches your imported bank statement lines against your ledger entries.

**Starting a Reconciliation:**
> **You:** Start reconciliation for Barclays current account  
> **System:** Reconciliation session opened for Barclays Current Account. 44 imported lines, 156 ledger entries in period. Let's begin matching.

**Matching Transactions:**
> **You:** Match this £240.00 bank line to invoice payment INV-2026-0012  
> **System:** Matched. £240.00 bank transaction matched to INV-2026-0012 payment in ledger.

**One-to-Many Matching:**
> **You:** Match this £5,000 bank deposit to invoices INV-0010 (£3,000) and INV-0011 (£2,000)  
> **System:** Matched. £5,000.00 split across 2 ledger transactions. £3,000.00 to INV-0010, £2,000.00 to INV-0011.

**Create & Match (New Entry):**
> **You:** This £45 bank fee isn't in my ledger — create it as Bank Charges and match it  
> **System:** Created. Bank Charges £45.00 recorded and matched to bank line.

**Reconciliation Status:**
> **You:** How's my reconciliation going?  
> **System:** Reconciliation #42 — Barclays Current. Matched: 41/44 (93%). Unmatched: 3. Status: Open.

**Reconciliation Report:**
> **You:** Generate reconciliation report for June  
> **System:** *[Displays: Opening Balance → Matched Items → Unmatched Items → Closing Balance — with verified balance equality]*

### 3g. VAT & MTD

This section is the **UK** VAT return and its HMRC path. A US company reads
its collected tax from the sales-tax return below instead; any VAT company
(GB or EU) can read the VAT summary.

Agentic Accounting supports three UK VAT schemes:

| Scheme | How VAT Is Calculated | Best For |
|---|---|---|
| **Standard Accrual** | VAT recognised on the invoice/effective date | Most businesses |
| **Cash** | VAT recognised on the transaction's **posting** date — an approximation: HMRC's Cash Accounting uses the payment date, which this implementation does not yet do | Not a substitute for HMRC Cash Accounting |
| **Flat Rate** | Simplified % of gross turnover (the period carries its flat-rate percentage) | Small businesses with low expenses |

The scheme is chosen **per VAT period** (`scheme` on the period), not taken
from the company record: the entity's stored VAT scheme is not read by the
return.

#### VAT Return Preview

> **You:** Show my VAT return for Q2 2026  
> **System:** *[Displays 9-box UK VAT return]*

**The 9-box UK VAT return:**

| Box | Description | What It Contains |
|---|---|---|
| Box 1 | VAT due on sales | Output VAT from invoices and income |
| Box 2 | VAT due on EU acquisitions | always 0 in this implementation |
| Box 3 | Total output VAT | Box 1 + Box 2 |
| Box 4 | VAT reclaimed on purchases | Input VAT from expenses (account 2220) |
| Box 5 | Net VAT | Box 3 − Box 4 |
| Box 6 | Total sales (excl. VAT) | Net value of all sales |
| Box 7 | Total purchases (excl. VAT) | Net value of all purchases |
| Box 8 | EU sales | always 0 in this implementation |
| Box 9 | EU acquisitions | always 0 in this implementation |

#### Viewing VAT Transactions

> **You:** What transactions are in my Q2 VAT return?  
> **System:** *[Lists the postings that contribute to Box 1 (account 2210) and Box 4 (account 2220). Boxes 6 and 7 are aggregated Revenue/Expense movements and are not broken down per transaction.]*

The per-box contributing entries are computed in the calculation response.
They are **not persisted**: the stored audit endpoint returns the manual
adjustments and the current box values.

#### VAT Adjustments

> **You:** Add a £50 adjustment for fuel scale charge on my Q2 VAT return  
> **System:** Recorded. £50.00 fuel scale charge adjustment added to Box 1. Reason logged in audit trail.

> **You:** Adjust Box 4 by -£25 — corrected input VAT on phone bill  
> **System:** Recorded. £25.00 reduction applied to Box 4. Reason logged.

#### VAT Audit Trail

> **You:** Show VAT audit trail for Q2 2026  
> **System:** *[Displays the manual adjustments and the current box values]*

The stored audit is **adjustments only**. The ledger entries behind Box 1
and Box 4 appear transiently in the calculate response and are not stored as
an audit table, so a later reader cannot reconstruct them from the return.
The system does not attach the original source document to the return.

#### US sales tax: the return

A US company reads what it collected per state for a period:

```
GET /api/v1/tax/sales-tax-return?period_start=2026-10-01&period_end=2026-12-31
```

- It counts **posted** invoices only. A draft does not count, and a cancelled
  invoice does not either — unless it carries a credit note (a credit note
  cancels its invoice in this system, so excluding both would lose tax that
  was collected and never refunded).
- Credit notes net against the period by their own `created_at`.
- Every **registered** state appears, even with no sales (a zero row): that is
  a nil return, not a missing one.
- Exempt sales — a stated `0%`/`exempt` line — share one row with no
  jurisdiction.
- The rows carry `rate_bp`, `taxable_net`, `tax_collected`, `invoice_count`
  and `credit_note_count`; the totals are the sum of the rows.

A VAT company gets **409** from this route; it is not an empty return.

#### The remittance draft

```
POST /api/v1/tax/sales-tax-return/remit
{"period_start": "2026-10-01", "period_end": "2026-12-31"}
```

It recomputes the return server-side (a client total is never trusted) and
**drafts** the settlement: **DR 2200 Sales Tax Payable / CR bank (1000)**,
dated the period end. It **never posts**. Approving that draft is the normal
transaction flow — and the normal approval gate applies.

`bank_account_id` can be omitted only when the company has exactly one bank
account; with several the call refuses and asks which. Nothing to remit (the
period's collected tax is zero or negative) is a **422**. There is **no US
state e-filing**: this is a calculation plus a draft entry.

#### VAT summary (any VAT company)

```
GET /api/v1/tax/vat-summary?period_start=…&period_end=…
```

Output VAT by rate (net and tax, net of credits), input VAT read from the
company's **2220** account, and `net_payable` = output − input. A negative
`net_payable` is a **repayment position**, stated rather than clamped to zero.
A sales-tax company gets **409**. This is a summary, not a filing: the UK
9-box return is still the one above.

#### MTD Submission to HMRC

The submission routes exist: `POST /api/v1/mtd/submit/{vat_return_id}`,
`GET /api/v1/mtd/obligations`, `GET /api/v1/mtd/submissions/{id}` and
`GET /api/v1/mtd/test-connection`. They call HMRC's test API
(`https://test-api.service.hmrc.gov.uk` by default) when `HMRC_CLIENT_ID`,
`HMRC_CLIENT_SECRET` and `HMRC_VRN` are set; with none configured they fail
at authentication. A live filing is **not configured or proven** in this
deployment. MTD is **UK-only**: the gate checks the **active** entity (the
router takes no `entity_id`), and a non-GB active entity gets **409** before
any HMRC call is made.

There is **no chat or MCP tool for MTD** — the four routes are the whole
surface:

```bash
# Pre-flight: is this the HMRC sandbox and are the credentials accepted?
curl "$API/api/v1/mtd/test-connection" -H "authorization: Bearer $TOKEN"

# Submit a saved, calculated return
curl -X POST "$API/api/v1/mtd/submit/$VAT_RETURN_ID" -H "authorization: Bearer $TOKEN"
```

MVP limits to know before filing: the period key sent to HMRC is hardcoded
`#001`; the "digital links" validation is arithmetic (Box 3 = Box 1 + Box 2;
Box 5 = Box 3 − Box 4) rather than a per-posting check; and the receipt
(`submitted_at`, `hmrc_receipt`) is stored on the return — there is no
separate filing-history table. Test the sandbox end to end with your own
credentials before pointing it at production.

### 3h. Reports

**What the labels say.** Report wording follows the company's framework:
`uk-gaap` prints Turnover / Cost of Sales / Net Profit, `us-gaap` prints
Revenue / Cost of Revenue / Net Income, and `ifrs` prints Revenue / Cost of
Sales / Profit for the Period. The **numbers are identical** across
frameworks — a framework changes words, not arithmetic.

**If the company is on a cash basis.** The **P&L is computed from settled
cash** (the accrual column and the realisation trail are shown beside it).
The **balance sheet and the aging reports** answer
**409 `cash_basis_reports_unavailable`**: their cash semantics are not
designed, so nothing is restated or approximated. The **trial balance remains
available** on both bases, and a report states the basis it is on.

#### Profit & Loss (P&L)

> **You:** Profit & Loss for last quarter  
> **System:** *[Displays: Revenue − Cost of Sales = Gross Profit − Expenses = Net Profit]*

> **You:** P&L for June 2026 compared to June 2025  
> **System:** *[Side-by-side comparison with variance]*

#### Balance Sheet

> **You:** Show balance sheet as of 31 March 2026  
> **System:** *[Displays: Current Assets + Fixed Assets = Current Liabilities + Long-Term Liabilities + Equity]*

#### Trial Balance

> **You:** Trial balance for June  
> **System:** *[Displays every account with debit/credit totals — sum must equal zero]*

#### Aged Receivables

> **You:** Aged receivables report  
> **System:** *[Displays outstanding invoices grouped by age: 0–30 days, 31–60, 61–90, 90+]*

#### Aged Payables

> **You:** Aged payables report  
> **System:** *[Displays outstanding bills grouped by age: 0–30 days, 31–60, 61–90, 90+]*

#### Output Formats

`POST /api/v1/reports/run` returns **JSON**. The `format` field on a
**scheduled** report chooses the attachment a mailer renders — `csv`, `html`
or `pdf` (PDF is rendered as text through WeasyPrint) — but there is no
manual "download as CSV/PDF" endpoint in the UI or API today. A report shown
in the UI is JSON rendered by the page.

> **You:** P&L for last month as PDF  
> **System:** *[There is no on-demand PDF export; this returns the JSON report. Schedule the report with `format: "pdf"` to receive one by mail.]*

#### Scheduling Reports

> **You:** Send me a P&L report every month  
> **System:** Scheduled. Profit & Loss report will run on the 1st of each month.

Frequencies: `daily`, `weekly`, `monthly`, `quarterly`.

The in-process scheduler runs due schedules every 60 seconds and mails the
report through SMTP or AgentMail when a mailer is configured. With no mailer
the run is still recorded, with `no_mailer`; it is not silently dropped.

---

### 3i. Reporting a Bug

The 🐞 button in the topbar files a bug report without leaving the app.

1. Click 🐞, describe what you did, what you expected and what happened.
2. Leave “Include console errors and a screenshot” ticked unless the screen
   contains something you would rather not send — the screenshot is of the
   view *behind* the dialog, and console lines are included.
3. Send.

What happens next is deliberate:

- **The report is checked before publication, not before it leaves the
  machine.** The check is a deterministic pre-screen plus a JEV model call.
  That call sends the notes and up to 4,000 characters of console text to
  **OpenRouter** (`api/src/services/triage_service.py`) — the one egress that
  happens before the verdict. A report that fails the check is **held**
  (`Your report was held for a human to review`) and is published nowhere; a
  report that cannot be checked is held too. Only a report that passes becomes
  a GitHub issue, labelled `auto-fix`, with a copy emailed to support.
- **Credentials are redacted at two boundaries, with different scope.** The
  browser redacts the notes and the console/request capture before sending;
  the server redacts `notes` again before storage, and redacts the console,
  failed requests and metadata when it builds the **public issue and email**.
  The stored `context` (console, requests, error detail) and the screenshot
  are kept as the private record — treat the database as sensitive. There is
  no screenshot-metadata redaction because no screenshot metadata is stored.
- **A fixing agent may pick it up.** A worker checks every 30 minutes, and for
  one issue at a time it reproduces the defect, fixes it, runs both test suites
  and opens a **pull request**. It never merges and it never pushes to `main` —
  a person reviews the PR.

Repeat reports of the same failure point at the existing issue instead of
opening another, and an account may file ten reports an hour.

---

## 4. Pathway B: AI Agent-Directed (MCP Tools)

Pathway B lets an MCP-compatible AI agent invoke accounting tools directly. The agent reads `SKILL.md` from the repository root, discovers the 44 gateway tools (all mapped), and calls them via the MCP gateway on port 3200. The 46-tool catalogue in `api/src/skills/registry.yaml` belongs to the chat/API path, not this gateway.

### 4a. Setting Up Your Agent

The repository root contains a `SKILL.md` file that agents read for auto-discovery. Copy it to the appropriate location for your agent.

#### Claude Code (Claude Desktop)

```bash
mkdir -p ~/.claude-code/skills/accounting
cp SKILL.md ~/.claude-code/skills/accounting/
```

Then add to Claude's MCP server configuration:

```json
{
  "mcpServers": {
    "agentic-accounting": {
      "url": "http://localhost:3200/sse",
      "transport": "sse",
      "headers": {
        "Authorization": "Bearer ${MCP_AUTH_TOKEN}"
      }
    }
  }
}
```

The gateway requires the token: it refuses to start without `MCP_AUTH_TOKEN`
and answers 401 without the header (review finding 11). Only a single-user
deployment on loopback should set `MCP_ALLOW_UNAUTHENTICATED=1`, which
accepts every client and prints a warning at startup.

#### OpenClaw

```bash
mkdir -p ~/.config/openclaw/skills/accounting
cp SKILL.md ~/.config/openclaw/skills/accounting/
```

OpenClaw auto-discovers the MCP server from the SKILL.md YAML frontmatter.

#### Kolega Code

```bash
mkdir -p ~/.kolega/skills/accounting
cp SKILL.md ~/.kolega/skills/accounting/
```

Kolega Code reads the SKILL.md frontmatter and connects automatically.

#### Verify Connection

```bash
# List all available tools (your agent will see these)
curl -X POST http://localhost:3200/message \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

### 4d. Cross-Agent Memory with Katra

Katra is one of four chat-memory backends, chosen by `MEMORY_BACKEND`:

| Value | Store |
|---|---|
| `postgres` (default) | `chat_memory_turns`, scoped by `user_id` |
| `agmt` | an AGMT store (`AGMT_URL`), turns private to `user_id` unless `AGMT_SHARED_ID` is set |
| `katra` | the Katra MCP client (`KATRA_MCP_URL`, `KATRA_API_KEY`) |
| `none` | Redis only (1 h TTL) |

The seam is two operations (`store_conversation_event`, `get_recent_events`),
so switching backend is a deployment decision. With Katra, conversation
turns are written to the Katra store the deployment points at; they are not
automatically shared between different agents unless they use the same
account and store.

**Disabling cross-agent memory:** set `KATRA_ENABLED=false` and choose
another backend (the default `postgres` needs no appliance). Turn history is
scoped by user id, not by agent.

### 4b. MCP Tool Reference

All tools use **SSE transport** on `http://localhost:3200/sse`, authenticated
with `Authorization: Bearer $MCP_AUTH_TOKEN`. Amounts are in **minor units**
(integer pence/cents). IDs are **UUIDs**.

> **These tables are the advertised tool schemas, not the API contract.**
> The gateway forwards arguments unvalidated. It loads `./skills/registry.yaml`
> (**44** tools) and every one maps to an endpoint, so `tools/list` returns
> 44. The **46**-tool catalogue at `api/src/skills/registry.yaml` belongs to
> the chat/API path: its extras are `memory.search` and `coa.delete_account`
> (the API does have `DELETE /api/v1/coa/{id}`, but the gateway has no
> mapping for that tool).
>
> Several tool schemas omit fields the API requires, so the call works only
> when they are sent: `gl.*` need `idempotency_key` (the `gl.record_*` tools
> also `postings`); `recon.start` needs four more date/balance fields;
> `report.run` advertises `report_type`, which is not an API field, and
> needs `template_name`; `report.schedule` needs `template_id`, `schedule`
> and `next_run`. `invoice.create` advertises `issue_date`/`due_date` but
> does not mark them required. The `vat.*` path bug is fixed, and
> `bank.import_*` map the required `account_id`. [`SKILL.md`](SKILL.md)
> carries the verified per-tool contract.

---

#### Chart of Accounts (4 tools)

| Tool ID | Description | Required Parameters | Optional |
|---|---|---|---|
| `coa.list` | List all accounts in the chart of accounts | _(none)_ | `include_inactive` (bool) |
| `coa.add_account` | Create a new account | `code`, `name`, `category`, `type` | `vat_rate`, `parent_id` |
| `coa.edit_account` | Update an existing account | `account_id` | `name`, `category`, `type`, `is_active`; `code` is only a lookup key, not an editable field |
| `coa.set_vat_rate` | Set/update the default VAT rate | `account_id`, `vat_rate` | — |

**Categories:** `Asset`, `Liability`, `Equity`, `Revenue`, `Expense`  
**VAT Rates:** `20%`, `5%`, `0%`, `exempt`

```
# Example: coa.add_account
{
  "name": "coa.add_account",
  "arguments": {
    "code": "5210",
    "name": "Marketing Expenses",
    "category": "Expense",
    "type": "Expense",
    "vat_rate": "20%"
  }
}
```

---

#### General Ledger (7 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `gl.record_expense` | Record a business expense with VAT | `description`, `postings`, `idempotency_key` | `effective_date`, `contact_id`, `vat_rate` (tool only) |
| `gl.record_income` | Record revenue/income received | `description`, `postings`, `idempotency_key` | `effective_date`, `contact_id`, `vat_rate` (tool only) |
| `gl.record_transfer` | Transfer between bank accounts | `description`, `postings`, `idempotency_key` | `effective_date` |
| `gl.journal_entry` | Create a manual journal entry | `description`, `postings`, `idempotency_key` | `effective_date`, `contact_id` |
| `gl.list_transactions` | Browse/search recent transactions | _(none)_ | `start_date`, `end_date`, `contact_id`, `limit`; `account_id` is passed but is not a filter on this route |
| `gl.transaction_detail` | Get full detail of a transaction | `transaction_id` | — |
| `gl.undo_transaction` | Reverse a previously recorded transaction | `transaction_id` | — |

The tool's own `amount` / `vat_rate` / `from_account` fields are **not** the
API contract: the API creates a transaction from explicit posting legs and
ignores the rest. Build the legs yourself.

**Postings format (all `gl.*` writes):**

```json
{
  "effective_date": "2026-06-15",
  "description": "Correct depreciation for Q2",
  "postings": [
    {"account_id": "5500-uuid", "debit_amount": 50000},
    {"account_id": "1600-uuid", "credit_amount": 50000}
  ],
  "idempotency_key": "a-uuid-you-generate"
}
```

Each leg has **exactly one** of `debit_amount` or `credit_amount`, both in
pence, and the legs must balance. `idempotency_key` is a UUID; a retry with
the same key returns **409** and the existing transaction id, not a second
posting. `date` is not a field — use `effective_date`.

---

#### Contacts (5 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `contact.create` | Add a new contact | `name`, `type` | `email`, `phone`, `address_line1`, `city`, `postcode`, `notes` |
| `contact.edit` | Update an existing contact | `contact_id` | `name`, `type`, `email`, `phone` |
| `contact.list` | List all contacts | _(none)_ | `type`, `search` |
| `contact.detail` | Get full details of a contact | `contact_id` | — |
| `contact.archive` | Archive (soft-delete) a contact | `contact_id` | — |

There is **no `contact.merge` tool**. The endpoint
`POST /api/v1/contacts/{id}/merge` exists (owner/admin) and is what §3d uses;
an agent must call it over HTTP.

**Contact Types:** `customer`, `supplier`, `both`, `other`

---

#### Bank (6 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `bank.import_csv` | Import a CSV bank statement | `bank_account_id` | `file_path`, `format` |
| `bank.import_ofx` | Import an OFX/QFX bank statement | `bank_account_id` | `file_path` |
| `bank.list_accounts` | List connected bank accounts | _(none)_ | — |
| `bank.add_account` | Add a new bank account | `name` | `account_number`, `sort_code`, `currency`, `opening_balance` |
| `bank.transactions` | List imported bank transactions | `bank_account_id` | `start_date`, `end_date`, `status` |
| `bank.categorize` | Assign bank transaction to account | `bank_transaction_id`, `account_id` | `contact_id`, `vat_rate` |

**CSV Formats:** `auto`, `monzo`, `revolut`, `starling`, `hsbc`, `generic`  
**Transaction Statuses:** `unmatched`, `matched`, `all`

---

#### Reconciliation (5 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `recon.start` | Start a new reconciliation session | `bank_account_id` | `statement_date`, `statement_balance` |
| `recon.match` | Match bank line to GL transaction | `reconciliation_id`, `bank_transaction_id`, `transaction_id` | — |
| `recon.create_and_match` | Create GL entry AND match to bank line | `reconciliation_id`, `bank_transaction_id` | `description`, `amount`, `vat_rate`, `account_id`, `contact_id` |
| `recon.status` | Check reconciliation session progress | `reconciliation_id` | — |
| `recon.report` | Generate reconciliation summary report | `reconciliation_id` | — |

---

#### Invoices (6 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `invoice.create` | Create a new sales invoice **draft** | `contact_id`, `issue_date`, `due_date`, `lines` | `notes`, `currency` |
| `invoice.send` | Issue an **approved** draft: archive the PDF, mark `sent` | `invoice_id` | — |
| `invoice.list` | List invoices | _(none)_ | `status`, `contact_id` |
| `invoice.mark_paid` | Mark an invoice as paid (no GL posting) | `invoice_id` | — |
| `invoice.credit_note` | Issue a **full-value** credit note | `invoice_id` | `reason` (query); `amount` is not accepted |
| `invoice.overdue` | List all overdue invoices | _(none)_ | — |

**Invoice Statuses:** `draft`, `sent`, `viewed`, `paid`, `overdue`, `all`
(the stored statuses also include `cancelled`)

`invoice.send` refuses with **422 `invoice_not_approved`** unless the
invoice's journal is already posted. There is **no `invoice.approve` tool**:
approval is `POST /api/v1/invoices/{id}/approve` or the UI's Approve button.
The PDF prints the entity's real seller identity and is archived at send; a
missing address is 422 `seller_identity_incomplete`, not a fallback company.

`invoice.create` assigns **no reference** — `INV-YYYY-NNNN` is assigned at
approval. A response with `"reference": null, "status": "draft"` is normal.
Its optional `currency` may differ from the company's base currency only when
`exchange_rate_e8` is supplied; without a rate a foreign document is **422**
(the rate is never defaulted or fetched).

**Line items format:**

```json
{
  "contact_id": "abc-ltd-uuid",
  "issue_date": "2026-06-15",
  "due_date": "2026-07-15",
  "lines": [
    {"description": "Website design", "quantity": 1, "unit_price": 250000, "vat_rate": "20%"},
    {"description": "Hosting setup", "quantity": 1, "unit_price": 25000, "vat_rate": "20%"}
  ],
  "notes": "Payment due within 30 days"
}
```

> £2,500.00 = `250000` minor units (pence for GBP, cents for USD).

On a **US (sales-tax)** company a line carries `tax_state` (e.g. `"OH"`) — or
`tax_jurisdiction_id` — instead of `vat_rate`; with exactly one registration
the state may be omitted. `reverse_charge: true` is VAT-only and requires a
zero rate.

---

#### VAT (4 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `vat.preview_return` | Preview 9-box VAT return | `start_date`, `end_date` | — |
| `vat.transaction_detail` | See transactions in a VAT return | `vat_period_id` | — |
| `vat.adjustment` | Add manual adjustment to a box | `vat_period_id`, `amount`, `reason` | — |
| `vat.audit_trail` | View MTD digital-link audit trail | `vat_period_id` | `limit` |

---

#### Reports (3 tools)

| Tool ID | Description | Required | Optional |
|---|---|---|---|
| `report.run` | Generate a financial report | `template_name`, `start_date`, `end_date` | `format`, `comparison`, `entity_id` |
| `report.list` | List available report types | _(none)_ | — |
| `report.schedule` | Schedule a recurring report | `template_id`, `schedule`, `next_run` | `recipient_email`, `format` |

**Report templates:** returned by `report.list` (e.g. `profit_and_loss`,
`balance_sheet`, `trial_balance`, `aged_ar`, `aged_ap`)
**Frequencies:** `daily`, `weekly`, `monthly`, `quarterly`

The scheduler ticks every 60 seconds and runs due schedules and recurring
templates. A report is mailed through SMTP or AgentMail when one is
configured; otherwise the run is recorded with `no_mailer`. The `email_to`
field in the tool's advertised schema is not an API field — use
`recipient_email`.

---

### 4c. Agent Conversation Examples

Here is what an agent does under the hood when you give it natural language commands. Compare with Pathway A — same outcomes, different mechanism.

#### Recording an Expense (Agent)

> **You (to agent):** Paid £50 for office supplies at Tesco

Agent tool calls:
```
tool: gl.record_expense
args: {"description": "Office supplies at Tesco", "amount": 5000,
       "vat_rate": "20%", "contact": "Tesco"}

tool: gl.transaction_detail
args: {"transaction_id": "new-txn-uuid"}
```

Agent response: "Recorded. £50.00 office supplies + £10.00 VAT = £60.00 from current account. Reference JE-2026-0042."

#### Creating an Invoice (Agent)

> **You (to agent):** Create invoice for ABC Ltd for 10 hours at £80/hr plus VAT

Agent tool calls:
```
tool: contact.list
args: {"type": "customer", "search": "ABC"}
→ returns contact_id: "abc-uuid"

tool: invoice.create
args: {
  "contact_id": "abc-uuid",
  "issue_date": "2026-11-29",
  "due_date": "2026-12-29",
  "lines": [
    {"description": "Consulting services", "quantity": 10, "unit_price": 8000, "vat_rate": "20%"}
  ]
}
→ returns invoice_id, status "draft", reference null
```

Agent response: "Created a draft for ABC Ltd — £800.00 + £160.00 VAT =
£960.00. No number is assigned yet and nothing has posted. Approve it in the
Invoices panel (the DR/CR is in Entry preview) or with
`POST /api/v1/invoices/{id}/approve`; there is no invoice-approval tool."

#### Bank Reconciliation (Agent)

> **You (to agent):** Reconcile my Barclays current account for June

Agent tool calls:
```
tool: bank.list_accounts
→ finds Barclays Current account_id

tool: bank.transactions
args: {"bank_account_id": "barclays-uuid", "start_date": "2026-06-01", "end_date": "2026-06-30", "status": "unmatched"}
→ returns 44 unmatched bank lines

tool: recon.start
args: {"bank_account_id": "barclays-uuid"}

# For each bank line, the agent tries to find matching GL transactions:
tool: recon.match (for clear 1:1 matches)
tool: recon.create_and_match (for new entries like bank fees)

tool: recon.status
→ "Matched: 41/44 (93%). Unmatched: 3."

tool: recon.report
```

Agent response: "Reconciliation complete. 41 of 44 bank lines matched. 3 unmatched items flagged for review. Report generated."

#### Complex Multi-Step (Agent)

> **You (to agent):** Get my Q2 VAT return, check for any overdue invoices, and send me a P&L for the quarter.

Agent chains multiple tools: `vat.preview_return` → `invoice.overdue` → `report.run` (P&L). All three results in a single response.

---

## 5. Multi-User Setup

Agentic Accounting supports multi-user access with five role levels. Only Owners and Admins can manage users.

### Creating Users

**Via Chat UI (Pathway A):** not available — the UI only lists users
(`GET /api/users`); it has no create-user form.

**Via API/Agent (Pathway B):**
```
POST /api/v1/auth/register
{
  "email": "sarah@example.com",
  "password": "secure-password-123",
  "display_name": "Sarah Jones",
  "role": "bookkeeper"
}
```

### Role Descriptions

The role is recorded on the user and governs the few actions listed under
“Permission Matrix”. It does **not** restrict the books: every authenticated
user can call the transaction, invoice, bank, VAT and report routes.

| Role | Intended responsibility | Can manage users? |
|---|---|---|
| **Owner** | Business owner, sole practitioner; the only role that can deactivate a user | ✅ Yes — create, edit, deactivate |
| **Admin** | Practice manager, senior accountant | ✅ Partial — create & edit; cannot deactivate |
| **Accountant** | Qualified accountant managing books | ❌ No |
| **Bookkeeper** | Day-to-day bookkeeping staff | ❌ No |
| **Viewer** | Auditor, investor, external advisor | ❌ No |

### Permission Matrix

This is what the code checks. Everything else is behind authentication only,
whatever the role.

| Action | Who may do it |
|---|---|
| Any business API call (COA, transactions, invoices, bank, VAT, reports, documents) | Any authenticated user |
| Create/edit a user, list users | Owner or admin |
| Deactivate a user | Owner only |
| Merge contacts (`POST /contacts/{id}/merge`) | Owner or admin |
| Read/change approval settings | Owner or admin |
| Create an entity | Any authenticated user |
| Update an entity (`PATCH /entities/{id}`), run setup (`POST /entities/{id}/setup`) | Owner or admin |

> **Not enforced:** the older per-module matrix (viewer read-only, bookkeeper
> cannot undo, accountant-only VAT, and so on) described an intention that
> is not in the routes. A viewer token can post a transaction today. Do not
> give a role you would not give the books to.

> **Tip for Practitioners:** create an Owner account for yourself and Admin
> accounts for senior staff. Until per-module RBAC exists, treat every user
> you create as having write access to the books.

### Managing Users

- **Edit a user:** `"Change Sarah's role to Accountant"`
- **Deactivate a user:** `"Deactivate sarah@example.com"` (Owner only)
- **List all users:** `"Who has access to the system?"`

Deactivated users cannot log in. Their historical **actions are not attributed**: bookkeeping rows carry no `created_by`, so the system cannot show who entered a transaction. Only entities and approval decisions record an actor. Do not rely on the audit trail for per-user accountability.

---

## 6. Approval Workflows

For businesses that need internal controls, approval workflows add a review step before sensitive actions.

### How Approvals Work

The gate covers four posting paths (`ensure_approved`): the orchestrator's
approve, `POST /api/v1/transactions/{id}/post`, the chat `gl.*` tools and an
invoice's approval. It is **not** on every path: reconciliation
`create_and_match`, invoice credit notes and the invoice cancel reversal call
`TransactionService.post_transaction` directly, and recurring processing
writes its own postings and sets the entry `posted`. That is a known,
pre-existing gap, recorded against the approval-gate finding (19/20) in
[`docs/reviews/2026-11-28-code-review.md`](docs/reviews/2026-11-28-code-review.md).

1. **Below 500** the gate returns before creating anything. There is no
   approval request for a small entry.
2. **At or above 500** it creates one request. Its level count is
   `min(tier, max(independent_approvers, 1))` — the policy never asks for
   more distinct decisions than the account can produce.
3. A real second approver decides the open level. When the grant is in,
   retrying the post succeeds.
4. A rejection cancels the request; the entry stays unposted.

**A request nobody can decide is not left waiting.** When there is no
independent approver (a single-user book), the request is decided at
creation and recorded as **self-authorised**: `solo_approver` is true, the
requester is the approver, and the step comment says it is not a second
signature. Migration 032 corrected the rows the old code had stranded. The
shortcut is **role-gated** — a requester whose role is not
owner/admin/accountant/bookkeeper is not auto-decided; the request stays
pending, because that role could not approve a level anyway.

### Threshold Levels

The amounts are in the **company's currency**: the stored default is 50000
minor units (500 major units), and the UI labels it with the active
company's symbol — a USD book reads `$500`.

| Transaction Amount | Tier the policy asks for | What happens in practice |
|---|---|---|
| **< 500** | 1 (auto) | No request is created; the entry posts |
| **500 – 2,000** | 2 levels | Capped by approvers: with one independent approver the request is 1 level; with two it is 2 |
| **> 2,000** | 3 levels | Capped the same way; three levels need three independent approvers |

With **dual approval off** — the default — the tier is 1 at every amount.
At or above 500 that still means one decision, and on a single-user book it
is the self-authorised decision above. The threshold is a **single
account-wide value in minor units** (50000 = £500), not a per-company
setting, and the Settings control does not currently move the hard-coded gate
in the orchestrator — treat 500 as fixed in this build.

There is no 10,000 tier.

### Approving or Rejecting

**Via Chat UI:** the draft's Approve button posts through the gate. If the
API answers `409` with an `approval_id`, the UI approves that request as the
signed-in user and retries once; the API refuses when an independent
approver exists, and the UI then reports “Needs another approver”. There is
no approvals inbox — the Settings dialog carries the dual-approval switch
and threshold, not a list of requests.

**Via API/Agent:**

```
POST /api/v1/approvals/{approval_id}/approve
{"comment": "Reviewed — correct amount"}

POST /api/v1/approvals/{approval_id}/reject
{"comment": "Duplicate request — already paid"}
```

A requester cannot approve their own request while another approver exists
(403). On a single-user book their own decision is the only one available,
and it is recorded rather than refused.

### Viewing Pending Approvals

> **You:** What's waiting for my approval?  
> **System:** *[Lists all pending approval requests where you are the current approver]*

> **You:** Show all approval requests  
> **System:** *[Admin/Owner only — lists all requests with statuses]*

### Approval Statuses

- **pending** — awaiting a decision at the current level (including a
  role-gated requester who cannot be auto-decided)
- **approved** — all required levels approved; a `solo_approver` request is
  approved at creation
- **rejected** — rejected at some level, action cancelled

Two flags matter on a request: `solo_approver` (the only possible decision
was the requester's own) and `total_levels` (what it actually requires after
the approver cap).

---

## 7. Recurring Transactions

Set up templates for transactions or invoices that repeat on a schedule. The
scheduler ticks every 60 seconds and processes due templates; the manual
trigger `POST /api/v1/recurring/process` does the same pass on demand.

### Setting Up a Recurring Template

**Via Chat UI:** not available — the orchestrator has no recurring skill and
the UI has no recurring screen. Use the API.

**Via API:**

```
POST /api/v1/recurring/templates
{
  "name": "Adobe Creative Cloud",
  "template_type": "transaction",
  "frequency": "monthly",
  "next_run_date": "2026-07-01",
  "transaction_detail": {
    "description": "Adobe Creative Cloud",
    "debit_account_id": "subscriptions-uuid",
    "credit_account_id": "bank-uuid",
    "amount_pence": 2999,
    "vat_rate": "20%"
  }
}
```

### Frequencies & End Conditions

**Frequencies:**
- `daily` — every day
- `weekly` — every 7 days
- `bi_weekly` — every 14 days
- `monthly` — same day each month
- `quarterly` — every 3 months
- `annual` — once per year

**End Conditions (optional):**
- **End date:** "until 31 December 2026"
- **Occurrences:** "12 times"
- **No end:** runs indefinitely until paused or deleted

### Processing Due Templates

Templates are processed when `next_run_date <= today`.

**Manual Trigger:**
> **You:** Process all due recurring items  
> **System:** Processed 3 due templates. 2 transactions and 1 invoice created.

**Automated:** the API's in-process scheduler runs this pass every 60 seconds
(`SCHEDULER_INTERVAL_SECONDS`, default 60). An external cron is not needed;
`POST /api/v1/recurring/process` remains for an on-demand run.

### Managing Templates

- **List templates:** `"Show my recurring transactions"`
- **View a template:** `"Show recurring template details for Adobe CC"`
- **Edit a template:** `"Change Adobe CC recurring amount to £34.99"`
- **Skip next occurrence:** `"Skip next Adobe CC payment"`
- **Pause:** `"Pause the Adobe CC recurring"`
- **Resume:** `"Resume Adobe CC recurring — it's active again"`
- **Delete:** `"Delete the ABC Ltd retainer invoice template"`

When you pause, the template stays saved but won't process. Resume sets `next_run_date` to today if it has fallen behind.

---

## 8. Bank Rules Engine

The Bank Rules Engine auto-categorises imported bank transactions based on patterns you define. Think of it as "if the transaction description contains X, categorise it as Y."

### How Auto-Categorisation Works

1. You import a bank statement (CSV or OFX)
2. Each imported line starts as **Uncategorised**
3. The rules engine checks each line against active rules (highest priority first)
4. When a rule matches (by description, amount, or reference), the transaction is auto-categorised
5. Remaining lines need manual categorisation

### Loading Default Rules

The system ships with 96 pre-built rules covering common UK business expenses:

> **You:** Load default bank rules  
> **System:** Loaded 96 default rules. Categories include: Tesco → Groceries, Amazon → Office Supplies, Adobe → Subscriptions, Trainline → Travel, etc. These rules set a **category label** on the imported line; they do not choose a ledger account, and they are loaded by hand (`POST /api/v1/bank/rules/load-defaults`), not at startup.

### Viewing Rules

> **You:** Show my bank rules  
> **System:** *[Displays all rules ordered by priority, showing match pattern, target account, and whether active]*

### Creating Custom Rules

> **You:** Create a rule: if description contains "Dropbox", categorise as Software Subscriptions at 20% VAT  
> **System:** Created. Rule #55: description contains "Dropbox" → Software Subscriptions (20% VAT). Priority: last.

> **You:** Create a rule: if amount is exactly £12.99 and description contains "Spotify", categorise as Entertainment  
> **System:** Created. Rule #56: £12.99 + "Spotify" → Entertainment.

**Available match conditions** — one condition per rule (`condition_field` +
`condition_operator` + `condition_value`; there is no AND combination):

- fields: `description`, `amount`, `reference`
- operators: `contains`, `equals`, `starts_with`, `regex`, `greater_than`,
  `less_than`

### Applying Rules

**Apply to all pending:**
> **You:** Apply rules to all uncategorised Barclays transactions  
> **System:** Applied rules. 23 of 44 transactions categorised automatically. 21 still need manual review.

**Apply to a single transaction:**
> **You:** Apply rules to this specific Barclays transaction  
> **System:** Rule matched: "Tesco Stores 2378" → Groceries. Categorised.

### Rule Priority

Rules are evaluated top-to-bottom by priority. The first matching rule wins. You can reorder rules by editing their priority field.

> **Tip:** Put specific rules (e.g., "Spotify £12.99") at higher priority than broad rules (e.g., "anything containing 'Ltd'").

---

## 9. Troubleshooting

### Common Issues & Solutions

#### A report answers 409 `cash_basis_reports_unavailable`

The company's accounting basis is **cash**. The P&L, balance sheet and aging
need accrual recognition this ledger does not do; nothing is restated. The
**trial balance still works**. Change the basis in 🏢 Company → Edit only if
accrual is what the books actually keep.

#### An invoice is refused because the currency does not match

A request named a currency the company does not keep books in. Every money
record inherits the company's currency (GBP, USD or EUR) and there is no
conversion — send the request without `currency`, or with the company's own.

#### The sales-tax return answers 409

The active company is a **VAT** company. Sales-tax returns are for US
companies; a GB company reads its 9-box return, any VAT company can read
`GET /api/v1/tax/vat-summary` (and that summary answers 409 for a sales-tax
company — the mirror image).

#### An invoice line names a state the company is not registered in

The refusal lists the states the company *is* registered in. Register the
state (Add Company / company settings) or name one of the listed states.
With exactly one registration you can omit the state and it is used.

#### MTD answers 409

MTD is **UK-only**: a company whose jurisdiction is not `GB` is refused
before any HMRC call.

#### Docker Compose Won't Start

```bash
# Check Docker is running
docker info

# Check for port conflicts
lsof -i :5432  # PostgreSQL
lsof -i :6379  # Redis
lsof -i :8000  # API
lsof -i :3200  # MCP Gateway
lsof -i :3002  # Chat UI

# If ports are in use, edit .env to remap:
#   DB_PORT=5433
#   API_PORT=8001
#   MCP_PORT=3201
#   UI_PORT=3001
```

#### Containers Start but Show "unhealthy"

```bash
# View logs for a specific service
docker compose logs postgres
docker compose logs accounting-api

# Wait longer and re-check — some services take 30-60 seconds
docker compose ps

# Restart a specific service
docker compose restart accounting-api
```

#### Chat UI Shows "Connecting..." Forever

```bash
# Verify the API is running
curl http://localhost:8000/health

# Verify the WebSocket endpoint
curl http://localhost:8000/ws/chat/test-session

# Check Chat UI logs
docker compose logs chat-ui
```

#### MCP Gateway Returns 404

```bash
# Verify gateway health
curl http://localhost:3200/health

# Check MCP tools list
curl -X POST http://localhost:3200/message \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# If empty tools list, check skills registry is mounted
docker compose exec mcp-gateway ls -la /app/skills/
```

#### MCP Agent Can't Connect (Pathway B)

```bash
# Verify SSE endpoint is reachable
curl -N http://localhost:3200/sse \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN"

# Check agent config points to correct URL
# The URL must be http://localhost:3200/sse (not just http://localhost:3200)

# For Docker-based agents: use host.docker.internal instead of localhost
#   url: http://host.docker.internal:3200/sse
```

#### File Imports Fail (CSV/OFX)

```bash
# File must be accessible inside the container
# Mount your downloads folder:
# Add to docker-compose.yml volumes:
#   - ~/Downloads:/app/imports:ro

# Then use path: /app/imports/statement.csv
```

#### Database Migrations Missing

```bash
# Run migrations manually
docker compose exec accounting-api alembic upgrade head

# Check migration status
docker compose exec accounting-api alembic current
```

#### "Cannot Connect to PostgreSQL"

```bash
# Reset database (DESTRUCTIVE — loses all data)
docker compose down -v
docker compose up -d postgres
# Wait 10 seconds, then restart API
docker compose restart accounting-api
```

### Docker Health Checks

Nine of the twelve services define health checks; `chat-ui`,
`accounting-katra-server` and `accounting-katra-minio` do not:

| Service | Health Check |
|---|---|
| PostgreSQL | `pg_isready` every 5s |
| Redis | `redis-cli ping` every 5s |
| MinIO | HTTP health endpoint every 10s |
| Formance Ledger | `/_info` endpoint every 10s |
| Accounting API | `/health` endpoint |
| MCP Gateway | `/health` endpoint (503 `degraded` when the API is down) |
| Katra MongoDB / Redis | service probes |

```bash
# Check all service health statuses
docker compose ps

# Continuous health monitoring
watch -n 5 'docker compose ps'
```

---

## 10. Data Privacy & Backup

### Data Storage — Local at Rest, With Named Egress

- **Financial data at rest** is stored in PostgreSQL/Redis/MinIO, running
  locally. That is where the ledger lives.
- **LLM traffic leaves the machine by default**: the compose default is
  `https://api.deepseek.com`, and the chat/plain-English features send
  accounting context to it. Set `LLM_VAULT_URL` (F43) or a local provider if
  that is not acceptable.
- **Bug-report triage** sends the report notes and up to 4,000 characters of
  console to OpenRouter before any verdict; a passing report then creates a
  GitHub issue and an email.
- **HMRC MTD** calls HMRC when you submit and credentials are configured;
  **scheduled reports** call SMTP or the AgentMail broker when a mailer is
  configured; optional Katra/AGMT memory services may be remote.
- **The browser UI loads Google Fonts** from `fonts.googleapis.com`; with no
  internet the page falls back to system fonts but the request is still made.
  Treat that as a third-party request in any privacy review.
- Nothing else uses the network. [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md)
  lists the full set for a data-protection review.
- **Documents are stored in PostgreSQL**: an uploaded bill's bytes are kept
  in `documents.content` under a SHA-256 content address (25 MiB cap; the
  chat upload path caps at 10 MB), linked to the draft it justifies.
  Download returns those bytes.
- **Invoice PDFs are stored too**: sending archives the exact copy that was
  issued (`documents.invoice_id`), and a later download serves the archive,
  not a re-render.
- **Session data and caches** are stored in Redis
- The system runs offline only if you also point the LLM at a local model.

### What Data Is Stored Where

| Data | Location | Format |
|---|---|---|
| Chart of Accounts | PostgreSQL (`accounts` table) | SQL |
| General Ledger | PostgreSQL (`transactions`, `postings` tables) | SQL |
| Contacts | PostgreSQL (`contacts` table) | SQL |
| Bank Accounts & Transactions | PostgreSQL (`bank_accounts`, `bank_transactions` tables) | SQL |
| Invoices & Credit Notes | PostgreSQL (`invoices`, `invoice_lines`, `credit_notes` tables) | SQL |
| VAT Returns & Audit Trail | PostgreSQL (`vat_periods`, `vat_returns` tables) | SQL |
| Users & Permissions | PostgreSQL (`users` table) | SQL |
| Uploaded bills (PDF/JPG/PNG) | PostgreSQL (`documents.content`), content-addressed | Binary |
| Invoice PDFs | PostgreSQL (`documents`), linked by `invoice_id`; the sent copy is archived | Binary |
| Conversation History | Redis session (1 h TTL), plus `chat_memory_turns` / AGMT / Katra according to `MEMORY_BACKEND` | Key-Value / SQL |

### Backup Procedure

```bash
# 1. Backup PostgreSQL database
docker compose exec postgres pg_dump -U accounting accounting > backup_$(date +%Y%m%d).sql

# 2. MinIO (optional — Katra memory assets only; application documents
#    and invoice PDFs are in the Postgres dump above)
docker compose exec minio mc mirror local/data /backup/minio/

# 3. Backup the entire docker-compose and your .env
cp docker-compose.yml backup_$(date +%Y%m%d)/
cp .env backup_$(date +%Y%m%d)/

# Recommended: Schedule this daily via cron
# 0 2 * * * cd /path/to/agentic-accounting && ./backup.sh
```

### Restore Procedure

```bash
# 1. Start fresh (if needed)
docker compose down -v
docker compose up -d postgres

# 2. Restore database
docker compose exec -T postgres psql -U accounting accounting < backup_20260627.sql

# 3. Restart all services
docker compose up -d

# 4. Verify
curl http://localhost:3200/health
```

### UK VAT Data Retention

HMRC requires VAT records to be kept for **6 years**. The system stores the
ledger, the VAT periods/returns and their manual adjustments. It does **not**
store the per-box contributing entries (they are computed when the return is
calculated) and it enforces **no retention period or legal hold of its own** —
keeping the data for six years is the operator's obligation. Back the database
up, and do not delete or reverse records you may need to produce.

### Katra Data Backup & Restore

Katra stores conversation data in:
- **MongoDB** — episodic events and semantic facts
- **Redis** — working memory caches
- **MinIO** — knowledge graph snapshots and assets

**Backup Katra data:**
```bash
# MongoDB dump
docker exec accounting-katra-mongo mongodump -u katra_admin \
  -p "$KATRA_MONGO_PASS" --authenticationDatabase admin --out /data/backup
docker cp accounting-katra-mongo:/data/backup ./katra-backup

# Or just back up the Docker volume
docker run --rm -v accounting_katra_data:/data -v $(pwd):/backup alpine tar czf /backup/katra-data.tar.gz -C /data .
```

**Restore Katra data:**
```bash
docker run --rm -v accounting_katra_data:/data -v $(pwd):/backup alpine tar xzf /backup/katra-data.tar.gz -C /data
docker compose --profile katra restart accounting-katra-server
```

---

## 11. Uninstall

To completely remove Agentic Accounting from your system:

```bash
# Step 1: Stop all containers
cd agentic-accounting
docker compose down

# Step 2: Remove all data volumes (DESTRUCTIVE — all data lost)
docker compose down -v

# Step 3: Remove Docker images (optional — frees disk space)
docker rmi agentic-accounting-mcp-gateway agentic-accounting-api
docker rmi ghcr.io/formancehq/ledger:v2
docker rmi postgres:16-alpine redis:7-alpine minio/minio:latest

# Step 4: Delete the repository
cd .. && rm -rf agentic-accounting
```

> **⚠️ Warning:** `docker compose down -v` permanently deletes all PostgreSQL data, MinIO files, and Redis data. Ensure you have backed up anything you need before running this command.

---

## Appendix: Quick Reference

### Port Map

| Port | Service | Pathway |
|---|---|---|
| 3002 | Chat UI (`--profile ui`) | Pathway A |
| 3200 | MCP Gateway | Both A & B |
| 3113 / 9013 | Katra MCP / HTTP | Cognitive Memory |
| 5432 | PostgreSQL | Internal |
| 6379 | Redis | Internal |
| 8000 | Accounting API | Internal (proxy) |
| 9000 | MinIO S3 | Internal |
| 9001 | MinIO Console | Optional admin |

### Useful Commands

```bash
# Health check
curl http://localhost:3200/health

# List all MCP tools
curl -X POST http://localhost:3200/message \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# API documentation (Swagger)
open http://localhost:8000/docs

# Gateway documentation
open http://localhost:3200/docs

# View service logs
docker compose logs -f accounting-api
docker compose logs -f mcp-gateway

# Restart everything
docker compose restart

# Reset everything (WARNING: destroys all data)
docker compose down -v && docker compose up -d
```

### UK VAT Rates Quick Reference

| Rate | When to Use |
|---|---|
| **20%** | Standard rate — most goods and services |
| **5%** | Reduced rate — domestic fuel, mobility aids, children's car seats |
| **0%** | Zero-rated — most food, children's clothing, books, new houses |
| **Exempt** | Exempt — insurance, finance, education, health services |

### Seeded tax rates by country

Seeded **defaults, not tax advice**. Rates are integer **basis points**
(8.25% = 825); the US figures are a blended state + local rate, so a real
permit's rate will differ. The seed never overwrites a rate you edited, and
the US charts have no input-tax account — **US sales tax is never
recoverable**.

| Country | Seeded rates |
|---|---|
| **GB** (VAT) | 20% (2000), 5% (500), 0% (0), exempt (0) |
| **US** (sales tax) | OH 7.25% (725), CA 8.75% (875), NY 8.5% (850), TX 8.25% (825), FL 7% (700), WA 8.9% (890) |
| **DE** (VAT) | 19% (1900) |
| **FR** (VAT) | 20% (2000) |
| **IE** (VAT) | 23% (2300) |
| **NL** (VAT) | 21% (2100) |

### Journal Entry Numbering

- Format: `JE-YYYY-NNNN` (e.g., `JE-2026-0042`)
- Sequential per year; resets each January
- Invoice references: `INV-YYYY-NNNN`
- Credit notes: `CN-YYYY-NNNN`


---

## F64 — cash basis, EU e-invoices and foreign currency

This chapter covers the compliance features added after F63. The API
contracts are in `docs/loop/f64/` (`CONTRACT-F64-1.md`, `CONTRACT-F64-2*.md`,
`CONTRACT-F64-3*.md`).

### F64.1 Cash-basis P&L

A company whose **Accounting basis** is `cash` gets a Profit & Loss built
from **settled cash**, not from accrual entries:

- Revenue is recognised when a receipt settles the invoice; expenses when a
  bill is paid. The report shows the accrual column and the settlement trail
  beside the cash figures, so the difference is auditable, and it names its
  own limits.
- An invoice marked paid with no recorded receipt is a **provisional
  declaration**: when the cash is later recorded, recognition moves to the
  receipt date.
- A foreign invoice settled through the settlement endpoint is complete even
  when the base cash differs from the document amount; the realised
  exchange gain/loss is recognised on the settlement date as
  `fx_realised`.
- The **balance sheet and aging are still refused with 409** on a cash
  company: their cash semantics (no debtors/creditors) are a later
  iteration. The trial balance is basis-independent and still runs.

### F64.2 EN 16931 e-invoices (UBL and CII)

`GET /api/v1/invoices/{id}/e-invoice` returns the invoice as an EN 16931
document:

| Parameter | Values | Meaning |
|---|---|---|
| `format` | `ubl` (default) or `cii` | UBL 2.1, or the CII syntax Factur-X uses |
| `profile` | `en16931` (default) or `facturx` | the Factur-X profile requires **BT-10**, the buyer reference |
| `pretty` | `true` | human-readable XML; **never archived** |
| `dry_run` | `true` | JSON report instead of the document: the Python rules **and** the official layers |

The document is archived content-addressed when it is produced (a second
download reuses the stored copy). The invoice must be **sent** — status
`sent`, `viewed`, `paid` or `overdue` — and numbered; approval alone leaves it
`draft`, and a draft is refused.

### F64.3 Official validation

`?dry_run=true` answers the Python rule report plus `official`:

- **XSD** validation against the vendored official UBL 2.1 / CII D16B
  schemas.
- **Schematron** validation with the official EN 16931 rules (run with
  SaxonC). Each failed assertion names its rule (`BR-CL-14`, `BR-Z-05`, …)
  and location.
- `official.status` is `pass`, `fail` or `unverified`. `unverified` means the
  Schematron engine is unavailable in this install — it is **not** a pass.
  The top-level `valid` is the Python-rule boolean and is never null: it can
  be `true` while `official.status` is `unverified`, so read both. The
  artefacts are pinned by SHA-256; a missing or modified one is a deploy
  defect, never a silent pass.

Every party's country is normalised to an ISO 3166-1 code (for example
`United Kingdom` → `GB`); a value that is neither a code nor a known name is
refused with `country_not_iso` instead of producing an invalid document.

### F64.4 Hybrid Factur-X PDF

`GET /api/v1/invoices/{id}/factur-x` returns the invoice PDF with the CII
e-invoice embedded as `factur-x.xml`, the `/AF` and `/UF` entries, and the
Factur-X XMP metadata. The source is the **archived sent PDF** (F53); a sent
invoice with no archived copy is refused rather than re-rendered. The
hybrid is archived content-addressed and linked to the invoice; two builds
of the same invoice are byte-identical.

`?dry_run=true` returns the CII official report **and** a structural PDF
audit (`structure-pass` / `structure-fail` with each check). The audit's
`conformance` stays `unverified` unless `VERAPDF_BIN` points at a veraPDF
CLI, because a WeasyPrint source has no ICC output intent. Be precise when
describing this: the produced hybrid's **XMP metadata declares PDF/A-3B**
(`factur_x.py` writes `pdfaid:part=3`, `pdfaid:conformance=B`) while the audit
withholds the conformance verdict. It is a Factur-X declaration with
unverified PDF/A conformance, not a certified PDF/A-3 file.

### F64.5 Supplier e-invoice import

`POST /api/v1/invoices/import-e-invoice` turns a supplier's UBL or CII
document into a **draft bill**:

- the expense account and, for a foreign bill, the exchange rate are the
  caller's facts — the importer never guesses an account or a rate;
- a document that does not add up, a duplicate supplier invoice, an unknown
  supplier, or an invoice addressed to another company is refused by name;
- allowances and credit notes are refused rather than silently dropped.

### F64.6 Foreign currency — rates, settlement, revaluation

**Recording.** A transaction or invoice in a foreign currency requires
`exchange_rate` (a decimal string; base minor per document minor). It is
never defaulted or fetched. Postings are stored in the **base** currency at
that rate; `total_amount` stays the document total. A same-currency request
must not carry a rate other than 1.

**Settlement (realised difference).**

```
POST /api/v1/invoices/{invoice_id}/settle
{"settled_on": "2026-02-10", "amount_base": 105000, "bank_account_code": "1010"}
```

The caller supplies the **base cash the bank actually moved**. For an
invoice: DR bank / CR AR / gain to 4900 or loss to 5900. For a supplier bill:

```
POST /api/v1/bills/{bill_id}/settle
{"settled_on": "2026-02-10", "amount_base": 82000, "bank_account_code": "1010"}
```

the sign is the mirror of the receivable: DR AP / CR bank, the difference to
4900 (gain) or 5900 (loss). A retry reuses the same payment only when amount
and date match; a different request is a named 409. One full settlement per
document — partial allocations are not built.

A bill is a **posted transaction** that credits AP `2000` with expense legs;
there is no separate bill document. `GET …/bills/{id}/settlement` reads the
stored allocation.

**Revaluation (unrealised difference).**

```
POST /api/v1/fx/revaluations
{"period_end": "2026-03-31", "rates": {"EUR": "0.90"}, "entity_id": "…"}

POST /api/v1/fx/bill-revaluations
{"period_end": "2026-03-31", "rates": {"EUR": "0.90"}, "entity_id": "…"}
```

Each run selects the entity's **open** foreign items (an invoice by its
status and settlements; a bill by the settlement view showing it fully
outstanding), posts the difference to the unrealised pair and reverses it on
the first day of the next period. For receivables a rise is a gain (DR AR /
CR 4910); for payables a rise is a **loss** (DR 5910 / CR AP). A zero
difference posts nothing, a re-run creates nothing, and settling on or
before a revaluation's period end is refused (409) — settle on the reversal
day or later to realise against the original carrying amount.

**Ledger effect.** Realised differences (4900/5900) and unrealised ones
(4910/5910) are separate accounts. Existing companies do not get the four
accounts silently; a run that needs one refuses with a named 422 until it is
added to the chart. Cash-basis reports ignore the unrealised pair entirely.

### Agent Compatibility

| Agent | Compatible | Notes |
|---|---|---|
| OpenClaw | ✅ | Native MCP SSE client |
| Claude Code | ✅ | Add to `mcpServers` config |
| Kolega Code | ✅ | Auto-discovers SKILL.md |
| Continue.dev | ✅ | Add to `config.json` |
| Cursor | ✅ | MCP server settings |
| Zed | ⚠️ | Partial — stdio not yet supported |

---

*Agentic Accounting v0.2.0*  
*For issues, feature requests, or contributions, visit the repository.*  
*License: no LICENSE file is included in this repository; terms are undecided.*
