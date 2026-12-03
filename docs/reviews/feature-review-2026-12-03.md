# Feature review — 2026-12-03

Scope: `Ledger.Chat` (`agentic-accounting-v3`) at self-hosted `sandbox/live-sandbox`
`aa6abcc` (cloud equivalent `871fec7`), plus the local CAM clone.
Method: four read-only review agents, code/doc inspection, gateway tests, live-lab
read-only checks. No production data or provider credentials were used.

## 1. Executive summary

- **Credential vault: shipped and deployed.** F1–F6 are on cloud `main`/`cloud-main`
  (`871fec7`) and self-hosted `sandbox/live-sandbox` (`aa6abcc`); API 4149 passed /
  27 pre-existing failed / 50 skipped, chat-ui 290 / 1 pre-existing, gateway 23 passed.
  The lab runs API 18000, chat-ui 13002, migration 065, systemd boot unit enabled.
- **MCP is real but narrow.** 44 tools in 9 accounting categories; zero eCommerce or
  payment tools. The vault stores Stripe/Paddle/Lemon Squeezy/Whop/Gumroad/Kajabi
  credentials, but **nothing consumes them** — only LLM keys are resolved.
- **Data migration is design-only.** `MIGRATION-CAM.md` is a strong 487-line contract,
  but there is no `api/src/migration/`, CMIF staging, `migration_mode`,
  `scheduled_postings`, `inventory_unmanaged`, cutover self-check, AI Audit Vault, or
  certificate viewer. The e-invoice and bank importers are not data migration.
- **CAM repo review is blocked.** The local clone is `kolegadev/certified-agentic-
  migration` at `aab154d` (v0.2, 3 commits), not `jwpellew/...@75da653` (v0.3) named in
  the contract. GitHub is private/anonymous-404 from both machines; authenticated read
  access is required to review the claimed substantial update.
- **Code is ahead of several docs.** Inventory/COGS, e-invoice generation/validation,
  cash-basis P&L and partial credit notes have landed; `README`/market-gap docs still
  describe older states.

## 2. Capability inventory

| Capability | Status | Evidence | Next |
|---|---|---|---|
| Double-entry ledger | implemented | `transaction_service.py`, `build_formance_postings`, per-asset balance tests | DB sum-to-zero trigger; declare mirror hub on AR/receivable paths (G9) |
| Multi-entity / tenancy | partial | 176 routes, 143 entity:required, migrations 053/054, 281-case matrix | Run V1/V2/V3/V10 on Postgres; tenant-scope scheduler/outbox (G1); per-company membership (G3) |
| Reports | partial | P&L/BS/TB/AR/AP aging in `report_service.py` | Stream CSV/HTML/PDF from `/reports/run`; cash-basis BS/aging |
| Invoices / credit notes | implemented | draft→approve→PDF/send, settlements 058, credit lines 061 | Email/portal/Pay Now; gate credit-note/cancel reversals |
| Bank import / reconciliation | partial | CSV/OFX with SHA-256/FITID dedupe; 1:1/1:many matching | One real aggregator; rules seeding; bank pane |
| VAT / tax | partial | 9-box VAT, per-state sales tax, HMRC client | periodKey from obligations; boxes 2/8/9; VIES/ITSA/1099/state e-file |
| Chat / orchestrator / LLM | implemented | classify→construct→preview→approve, SHA-256 audit chain, per-entity transcript | Bespoke journal skill; five query types; socket attribution (G2) |
| MCP gateway | implemented | SSE/JSON-RPC, 44 tools, fail-closed token, 23 tests | Expose approvals, sales-tax, FX, e-invoice, inventory, credentials, commerce |
| Credential vault | implemented | AES-256-GCM, 11 API routes, 9 chat-ui proxies, modal, audit, rate limit, Origin guard | Wire payment/eCom keys into consumers; key rotation/KMS |
| Data migration | missing | design-only MIGRATION-CAM; no source importer | A1 staging, A2 atomic commit, A3 self-check |
| eCommerce / payments | partial | credential storage + manual `payout()` constructor | Stripe client, webhook, sync, payout posting, MCP tools |
| Hosted vs self-hosted | partial | tenant registry/resolver; V1 CREATE DATABASE unrun; scheduler uses control DB | Provision/deprovision on Postgres; tenant background jobs; JWT refresh |
| Compliance / jurisdiction | partial | GB/US/DE/FR/IE/NL COAs; UBL/CII/Factur-X + XSD/Schematron | Peppol/national transmission, e-signature, VIES/ITSA/1099, GDPR, i18n |
| Inventory / stock | partial | API stock ledger, weighted-average COGS, migrations 060/062 | UI, chat skill, MCP tools, PO/receipt flow |
| Approval / posting gate | partial | `ensure_approved` on transactions/invoices/tool executor | Gate credit notes, cancel reversals, reconciliation and recurring paths, or document exceptions with tests |

### Top 10 gaps

1. No data-migration importer (A1–A6 missing).
2. Hosted tenancy unproven: `CREATE DATABASE` unrun, background jobs use the control DB,
   roles are tenant-wide, no JWT refresh.
3. Live bank feeds are mock-only (`MockOpenBankingProvider`).
4. Invoice email / customer portal / Pay Now links absent.
5. Payment/eCommerce provider integrations absent.
6. Tax-filing breadth: MTD VAT only; `periodKey '#001'`; boxes 2/8/9 zero; no
   VIES/ITSA/1099/state e-filing.
7. Peppol/national e-invoice transmission and qualified e-signature absent.
8. Cash-basis balance sheet/aging refused (`409`).
9. Approval gate bypassed by credit notes, cancel reversals, reconciliation
   `create_and_match`, and recurring processing.
10. GDPR export/erasure, retention/legal hold, and i18n absent.

Pre-existing failures: 27 API tests return 503 before their assertions (V4 — masked
assertions, not wrong results), plus 1 chat-ui inline-script parse test. They predate the
credential work and are unchanged.

## 3. MCP / eCommerce review

**Tested:** `cd gateway && ../api/.venv/bin/python -m pytest -q` → **23 passed**.
Live lab gateway at `127.0.0.1:13200` (host port `MCP_PORT=13200`): `/health` 200,
root reports **tools_count 44**, authenticated `tools/list` returns 44 names.

**Categories:** Bank 6, Business 1, COA 6, Contact 5, GL 7, Invoice 6,
Reconciliation 5, Report 4, VAT 4. **No commerce/payment prefix exists.** The API-side
registry has 46 tools; the gateway deliberately filters `memory.search` and
`coa.delete_account`.

**What the vault actually does today:** the catalog has 8 providers (2 LLM, 3 payments,
3 eCommerce), but the only caller of `resolve_credential` is
`resolve_llm_credential`/`use_llm_credential` from chat/orchestrator. Payment/eCommerce
keys are stored, never used; there are no provider HTTP clients, webhook routes,
signature verification, OAuth/Connect, order/payout tables, sync cursors, or
idempotency store. The manual `payout()` journal constructor exists but nothing feeds it.

**Minimum eCom integration (recommended first: Stripe):**

- Add provider client + `POST /api/v1/webhooks/{provider}` (public, signature-verified,
  idempotent) + `POST /api/v1/integrations/{provider}/verify` and `/sync`, plus status/
  orders/payouts reads.
- Map settlements to `PayoutFacts` and the existing payout constructor; approval-gate
  any money-writing tool.
- Add MCP ids in `api/src/skills/registry.yaml` and `ToolExecutor.SUPPORTED_TOOLS`:
  `commerce.list_providers`, `commerce.verify`, `commerce.sync`, `commerce.orders`,
  `commerce.order_detail`, `commerce.payouts`, `commerce.payout_detail`,
  `commerce.record_payout` (write, approval-gated).
- Run `scripts/sync_skill_registry.py` and `scripts/gen_mcp_docs.py`; extend gateway
  `tools/list`/mapping/executor tests; add API tests for webhook accept/reject/replay,
  duplicate-event idempotency, fee/refund/net journal balance, entity isolation, and no
  secret in any response.
- Add Shopify/WooCommerce catalog entries only if the product scope includes stores, not
  just payment gateways.

## 4. Data migration review

**Status:** design only. `api/src/migration/` does not exist; repo-wide searches return
only `docs/contracts/MIGRATION-CAM.md` and `cmif-example-contract.yaml`.

| Stream | Status |
|---|---|
| A1 CMIF staging + importer + migration_mode | missing |
| A2 atomic commit (opening TB + open items + clearing) | missing |
| A2b `scheduled_postings` | missing |
| A2c dimension on postings | missing |
| A2d `inventory_unmanaged` + P&L caveat | missing |
| A3 cutover self-check | missing |
| A4 AI Audit Vault | partial — content-addressed document store only |
| A5 migration record + certificate viewer | missing |
| A6 shadow mode + continuity seal | missing |
| C0 accounting contract schema + linter | partial — prose + valid YAML example; no linter |
| C1 port deterministic CAM engine | blocked — external repo |
| C2 accounting invariant set | missing |
| C3 Xero/QBO/MYOB/Sage adapters | missing |
| C4 adversarial mutation suite | missing |
| C5 certificate + umbrella seal + offline verify.py | missing |
| C6 one real client migration | blocked — no design partner |

**Distinguish imports:** `POST /invoices/import-e-invoice` parses one UBL/CII supplier
document into one draft bill; bank CSV/OFX importers stage statement lines with dedupe.
Neither touches opening balances, control totals, clearing or the GL.

**Smallest honest slice:** A1 (staging only) is the technical unit; A1+A2+A3 is the
smallest user-visible Tier A cutover, explicitly *not for sale*. D7 requires A2b/A2c
before v1; A2d must be re-decided because the stock ledger/COGS engine landed on
2026-12-03, invalidating D8's "no inventory engine" premise.

**Unresolved design conflicts:**

- Open-item target: posting journals to clearing makes AR invisible to the app's
  invoice-derived aging; importing invoices posts revenue. Choose journal vs invoice vs
  new sub-ledger before A2.
- Hardcoded control/VAT codes 1100/2000/2210/2220 vs CMIF example 9998/2200/1500/1510;
  `Account` lacks `is_control`/normal balance/tax basis; `Contact` lacks `external_id`.
- `migration_mode` has no semantics, authorization or lifecycle.
- Multi-entity `aged_ar` refuses, so A3's AR tie cannot run for a group client.
- No Postgres/CI on the build machine: the migration chain and any new staging migration
  are unverified (V2/V4/V10).

## 5. CAM repository review

**Access:** GitHub is private/anonymous-404; no token or SSH key on iMac/thebrick. The
local clone is `kolegadev/certified-agentic-migration` at `aab154d` (**v0.2, 3 commits,
July 2026**). It is **not** the `jwpellew@75da653` v0.3 history named in the contract;
`git cat-file -t 75da653` fails. The claimed substantial update was **not reviewed**.

**Local EBA prototype is real:** `python3 run_demo.py` → 12/12 seeded defects across nine
classes, 17 quarantined exceptions with lineage, certificate correctly withheld,
55-record chain verified, portfolio root `1eca4cc7…`, head `1dbf174d…`, ~3.2–3.4s.

**Present locally:** v0.2 paper and architecture diagram, EBA contract schema,
AST-whitelisted deterministic verifier, Merkle commitments, hash-linked evidence, native
certificate, quarantine lineage.

**Missing locally:** LLM contract synthesis, CEGIS repair, behavioral oracles, rehearsal/
drift/monitoring, SOC 2 / ISAE 3402 / examiner-workpaper renderings, accounting CMIF and
source adapters, umbrella seal, signatures/external anchoring, offline `verify.py`,
tests/CI.

**Quality caveats found:** constant-memory claim is false (43 MB → 160 MB for 5× rows);
timestamp edits and tail truncation are not detected; partition additivity is a
tautology; certificate is not itself anchored in the chain; there is no automated test
suite. The local engine cannot load `cmif-example-contract.yaml` (`KeyError
'cutoff_date'`; schema/types/functions differ).

**What the updated repo must be checked for once accessible:** commit `75da653` exists
and is v0.3; claimed 13-commit delta vs `aab154d`; v0.1.1 auto-check extension and
reference library; whether synthesis/CEGIS/oracles/renderings/CMIF/adapters/umbrella/
offline verifier are code or prose; contract-linter and accounting schema compatibility;
signatures/anchoring/timestamp hashing; EBA 12/12 unmodified; tests/CI; the two open
issues; license; and whether any certificate/evidence is static or fabricated.

**Access needed:** authenticated read (repo-scoped GitHub token or SSH deploy key) for
the CAM repository and commit `75da653`.

## 6. Prioritized backlog

### P0 — next

1. **Get CAM access and review the real v0.3 tree** against the checklist in §5.
2. **Stripe eCom integration end-to-end** (credential → verify → webhook → sync →
   payout posting) with MCP tools and tests; then Paddle/Lemon Squeezy, then
   Whop/Gumroad/Kajabi.
3. **Migration A1 + A2 + A3** for Tier A, labelled not-for-sale; resolve the open-item
   target and control-account mapping first.

### P1

4. Invoice email / customer portal / Pay Now.
5. One live bank-feed aggregator.
6. Tax breadth: periodKey, boxes 2/8/9, VIES/ITSA/1099/state e-file.
7. Peppol/national e-invoice transmission and e-signature.
8. Cash-basis balance sheet/aging.
9. Approval-gate completeness with a test per bypass.

### P2

10. CAM C0/C2/C3 + accounting invariants; A2b/A2c/A2d; A4/A5/A6.
11. Inventory UI/chat/MCP; GDPR export/erasure; retention/legal hold; i18n.
12. Hosted tenancy proof (V1/V2/V3/V10, tenant background jobs, JWT refresh).

## 7. Verification state

- API: **4149 passed / 27 failed / 50 skipped**; failed set byte-identical to the
  self-hosted baseline. 27 = pre-existing Postgres-unavailable tests (V4).
- chat-ui: **290 passed / 1 failed** (`test_f56_inline_script_parses`, pre-existing).
- Gateway: **23 passed**; live `/health` 200, 44 tools.
- Lab: API/chat-ui healthy; systemd `ledger-lab.service` enabled/active, linger yes.
- No new failures from the credential vault, WS wiring, or self-hosted port.

## 8. Owner decisions needed

- CAM repository access method and the authoritative revision.
- eCom scope: payments only (Stripe/Paddle/Lemon Squeezy) or stores too (Whop/Gumroad/
  Kajabi/Shopify/WooCommerce)?
- Migration first slice and pilot source; open-item representation; `migration_mode`
  semantics; D8/inventory re-decision; certificate signing/bundle; dimension model;
  multi-entity aging fix; self-serve UI vs CLI; FX/rounding policy; vault privacy.
