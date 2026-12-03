#!/usr/bin/env python3
"""Generate MCP_DOCUMENTATION.md and SKILL.md from the tool registry.

The documents used to be written by hand beside a registry that changed under
them: they listed the wrong argument names for `vat.*`, `recon.*` and
`business.set_profile`, and described REST paths the gateway no longer calls.
The registry is the contract; these files are its rendering.

Run:  python3 scripts/gen_mcp_docs.py --check
      python3 scripts/gen_mcp_docs.py --write
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
REGISTRY = REPO / "skills" / "registry.yaml"
MCP_DOC = REPO / "MCP_DOCUMENTATION.md"
SKILL_DOC = REPO / "SKILL.md"

#: The API's surface at the time of writing; a test pins the OpenAPI count.
#: 164/135 after point 6's stock ledger (three new paths, four operations).
API_OPERATIONS = 164
API_PATHS = 135

CATEGORY_ORDER = [
    "Business",
    "COA",
    "Contact",
    "GL",
    "Bank",
    "Reconciliation",
    "Invoice",
    "VAT",
    "Report",
]


def load_tools() -> list[dict]:
    with open(REGISTRY) as fh:
        return yaml.safe_load(fh) or []


def _cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _required(tool: dict) -> str:
    required = (tool.get("inputSchema") or {}).get("required") or []
    if not required:
        return "—"
    return ", ".join(f"`{name}`" for name in required)


def _by_category(tools: list[dict]) -> list[tuple[str, list[dict]]]:
    seen = {tool.get("category") for tool in tools}
    unknown = seen - set(CATEGORY_ORDER)
    if unknown:
        raise SystemExit(f"registry has categories not in CATEGORY_ORDER: {sorted(unknown)}")
    return [
        (category, [t for t in tools if t.get("category") == category])
        for category in CATEGORY_ORDER
        if any(t.get("category") == category for t in tools)
    ]


def render_tables(tools: list[dict], *, include_example: bool) -> str:
    lines: list[str] = []
    for category, rows in _by_category(tools):
        lines += [f"### {category}", "", "| Tool | Use when | Required arguments |" + (" Example |" if include_example else ""), "|---|---|---|" + ("---|" if include_example else "")]
        for tool in rows:
            row = (
                f"| `{tool['id']}` | {_cell(tool.get('description'))} "
                f"| {_required(tool)} |"
            )
            if include_example:
                row += f" {_cell(tool.get('example'))} |"
            lines.append(row)
        lines.append("")
    return "\n".join(lines)


def render_mcp_documentation(tools: list[dict]) -> str:
    categories = len({tool.get("category") for tool in tools})
    return f"""# MCP gateway — protocol, tools and boundaries

> **Generated** from [`skills/registry.yaml`](skills/registry.yaml) by
> `scripts/gen_mcp_docs.py`. Do not edit by hand: change the registry (which is
> a filtered copy of `api/src/skills/registry.yaml`) and regenerate.

## At a glance

- **{len(tools)} tools in {categories} categories.** The API exposes
  {API_OPERATIONS} operations over {API_PATHS} paths, so the gateway is a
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
curl -s http://127.0.0.1:3200/message \\
  -H "authorization: Bearer $MCP_AUTH_TOKEN" \\
  -H "content-type: application/json" \\
  -d '{{"jsonrpc":"2.0","id":1,"method":"tools/list"}}' | head -c 600
```

An MCP client that speaks SSE points at `http://<host>:3200/sse` and sends its
JSON-RPC posts to the `endpoint` event it receives (the same `/message` path).

## Call a tool

The call is `tools/call` with the tool id and its arguments exactly as the
schema names them (`tools/list` is authoritative; the tables below are its
rendering):

```bash
curl -s http://127.0.0.1:3200/message \\
  -H "authorization: Bearer $MCP_AUTH_TOKEN" \\
  -H "content-type: application/json" \\
  -d '{{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{{
        "name":"gl.record_expense",
        "arguments":{{"description":"Office supplies","amount":5000,
                      "vat_rate":"20%","contact":"Tesco"}}}}}}'
```

A **tool-level refusal** is an answer, not a transport failure: the API
returns `200` with `{{"success": false, "error": "..."}}` and the gateway marks
the MCP result `isError: true`. An unknown tool is JSON-RPC `-32601`; a gateway
or upstream outage is `-32000`.

## Execution model

1. `tools/call` → the gateway checks auth and the tool name.
2. Non-file tools → `POST /api/v1/tools/execute` with
   `{{"tool": "<id>", "arguments": {{...}}}}`, authenticated as the gateway's
   API user.
3. The API runs `ToolExecutor` — contact resolution, VAT arithmetic, the
   posting gate and the approval request are the same code the chat runs.
4. `bank.import_csv` / `bank.import_ofx` are multipart uploads: the gateway
   reads `file_path` **only inside `IMPORT_DIR`** (default `/app/imports`),
   then posts the bytes to the import route with `account_id` in the query.

## Tool reference

{render_tables(tools, include_example=False)}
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
"""


def render_skill(tools: list[dict]) -> str:
    return f"""---
name: agentic-accounting
version: "0.3.0"
description: |
  Agentic Accounting — a self-hosted, LLM-native double-entry accounting
  backend for GB, US and EU small businesses ({len(tools)} MCP tools over SSE:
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

{render_tables(tools, include_example=True)}
## What this skill does not cover

Company creation/editing beyond the active profile, document upload,
approvals (an agent cannot approve a request), sales-tax returns, FX
settlement/revaluation, e-invoices, user management and bug reports. Use the
REST API or the UI for those; see `MCP_DOCUMENTATION.md` for the boundary
list.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if not (args.check or args.write):
        parser.error("choose --check or --write")

    tools = load_tools()
    rendered = {
        MCP_DOC: render_mcp_documentation(tools),
        SKILL_DOC: render_skill(tools),
    }
    if args.check:
        stale = [path for path, text in rendered.items() if path.read_text() != text]
        if stale:
            print(
                "stale generated docs: "
                + ", ".join(str(p.relative_to(REPO)) for p in stale)
                + "; run scripts/gen_mcp_docs.py --write",
                file=sys.stderr,
            )
            return 1
        print(f"generated docs in sync ({len(tools)} tools)")
        return 0

    for path, text in rendered.items():
        path.write_text(text)
    print(f"wrote {', '.join(str(p.relative_to(REPO)) for p in rendered)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
