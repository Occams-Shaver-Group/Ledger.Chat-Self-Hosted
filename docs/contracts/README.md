# Feature contracts

Each file records the contract for one feature: goal, exact changes, tests and
deployment notes. They are historical records of how a feature was specified;
the code and `README.md` describe what exists now.

| Contract | Feature |
|---|---|
| [F0](F0-baseline-repair.md) | Baseline repair |
| [F1](F1-formance-mirror.md) | Formance mirror |
| [F2](F2-ledger-parity.md) | Ledger parity |
| [F3](F3-skill-catalog.md) | Skill catalogue |
| [F4](F4-constructors.md) | Constructors |
| [F5](F5-formance-mcp.md) | Formance MCP |
| [F6](F6-orchestrator.md) | Orchestrator (classify → construct → preview → approve) |
| [F7](F7-chatui-rewire.md) | Chat UI rewire |
| [F8](F8-report-catalog.md) | Report catalogue |
| [F9](F9-formance-reports.md) | Formance reports |
| [F10](F10-reports-ui.md) | Reports UI |
| [F11](F11-entity-setup.md) | Entity setup |
| [F12](F12-entity-ledger-wiring.md) | Entity ledger wiring |
| [F13](F13-parity-hardening.md) | Parity hardening |
| [F14](F14-live-formance-e2e.md) | Live Formance e2e |
| [F15](F15-formance-mcp-wire-fix.md) | Formance MCP wire fix |
| [F16](F16-us-gaap-catalog.md) | US GAAP catalogue |
| [F18](F18-multi-entity-core.md) | Multi-entity core |
| [F19](F19-multi-entity-scope.md) | Multi-entity scope |
| [F20](F20-multi-entity-ui.md) | Multi-entity UI |
| [F23](F23-unify-ui.md) | Unify UI |
| [F24](F24-bs-current-profit.md) | Balance sheet current profit |
| [F27](F27-admin-ui.md) | Admin UI |
| [F29](F29-chat-capabilities.md) | Chat capabilities |
| [F30](F30-ar-ap-reports.md) | AR/AP reports |
| [F36b](F36b-card-purchase.md) | Card purchase |
| [F37](F37-ledger-aging-account-drilldown.md) | Ledger-derived aging + drill-down |
| [F38](F38-document-upload.md) | Document upload |
| [F42](F42-counterparty-contacts.md) | Counterparty contacts |
| [F43](F43-katra-vault-llm.md) | LLM key in the Katra Vault |
| [F45](F45-approval-policy.md) | Approval policy that is always satisfiable |
| [F46](F46-counterparty.md) | A purchase always names its counterparty |
| [F62](F62-bug-reporting.md) | Bug reporting, triage before publication, and the fixing worker |
| [F68](F68-external-egress.md) | External egress switch for air-gapped/local-LLM deployments |
| [F69](F69-advice-harness.md) | Accounting-advice harness: full COA snapshot, long-form answer, policy options |
| [F70](F70-bug-report-status.md) | Honest bug-report status when GitHub filing fails |

## Non-feature documents

Not every file here specifies a feature. These are design contracts that bind future work
rather than record shipped work.

| Document | Purpose |
|---|---|
| [MIGRATION-CAM.md](MIGRATION-CAM.md) | Accounting data migration: Mode A cutover, the CMIF canonical model, the AI Audit Vault, and the Ledger.Chat Migration Certificate issued through Certified Agentic Migration. Design contract, not implemented. |
| [cmif-example-contract.yaml](cmif-example-contract.yaml) | One worked migration contract: field dictionary, invariants, clearing rules, umbrella seal. Synthetic but internally consistent. |
| [TENANCY-ISOLATION.md](TENANCY-ISOLATION.md) | The cloud launch gate: database-per-customer, deny-by-default route declarations, automatic entity scoping, the eight generated isolation tests. T1 is built; T2–T8 are not. |
| [T1-isolation-audit.md](T1-isolation-audit.md) | Slice T1, delivered: a read-only AST inventory of every route, router dependency and model entity column. Audit mode only — it reports, it does not enforce. |
| [T2-route-declarations.md](T2-route-declarations.md) | Slice T2, delivered: every route declares its isolation contract, recorded in a committed golden manifest. Records intent; enforcement is T3/T4. |
| [T3-entity-scope.md](T3-entity-scope.md) | Slice T3, delivered: entity scope mechanism — mixin, session hook that injects the entity predicate into reads and writes, migration 053. Inert until T6 arms it. |
| [T3b-entity-scope-remaining.md](T3b-entity-scope-remaining.md) | Slice T3b, delivered: the six ledger tables T3's module scan missed, including `postings` and `vat_lines`. Migration 054. |
| [T4-permissions.md](T4-permissions.md) | Slice T4, delivered: permissions enforced from each route's own declaration. A `viewer` can no longer post, reverse or file VAT. |
| [T5a-attribution.md](T5a-attribution.md) | Slice T5a, delivered: every new transaction, posting, invoice and credit note records who created it. Migration 055. |
| [T5b-invites.md](T5b-invites.md) | Slice T5b, delivered: an owner can invite a bookkeeper without sharing a password. Hashed, single-use, expiring tokens. Migration 056. |
| [T6-tenant-context.md](T6-tenant-context.md) | Slice T6a, delivered: the request decides the entity scope, and `ENTITY_SCOPE_MODE` defaults to `log` — entity scoping starts filtering for any request that names an entity. |
| [T6b-tenant-databases.md](T6b-tenant-databases.md) | Slice T6b, delivered in mechanism: tenant registry, host→database resolver, provision/deprovision CLI, Alembic drift fan-out. `CREATE DATABASE` is **not executed** here — no Postgres on the build machine; §7 records the gap. |
| [T8-adversarial-matrix.md](T8-adversarial-matrix.md) | Slice T8, delivered for the half that needs no database: 281 generated cases from the manifest. Found a second `enforce` blocker and fixed it by teaching the binding to read a path parameter. Root isolation at scale is V10. |
| [T7-trust-boundary.md](T7-trust-boundary.md) | Slice T7, delivered: login throttling on two keys, CORS wildcard no longer carries credentials, and the chat socket's declared permission is enforced. JWT refresh deferred with a reason (G7); socket attribution still open (G2); `enforce` shown to be blocked by the documents surface (§5). |

**Cross-slice:** [../VERIFICATION-BACKLOG.md](../VERIFICATION-BACKLOG.md) — the
register of claims that are asserted but not yet executed on this machine
(mostly blocked on the absence of a Postgres), plus the known gaps that are
deliberately not built. Read it before treating a green suite as proof.

## Gap

**36 contract files exist** (F0–F70 — the notation skips numbers that were merged or dropped; the table above lists every file).
The code references numbers that have **no document here**: F39 (COA entity
scoping, `api/src/routes/coa.py`), F40 (balance sheet prior-period profit,
`api/src/services/report_service.py`) and F41 (Postgres retained earnings,
`api/src/services/report_service.py`). F17, F21, F22, F25, F26, F28 and
F31–F36a were either folded into later contracts or never written, and
F47–F56 are specified in `docs/loop/` instead (attachments, invoice
generation, the invoice approval flow). The numbered commits on `main` are
the record for anything without a contract.
