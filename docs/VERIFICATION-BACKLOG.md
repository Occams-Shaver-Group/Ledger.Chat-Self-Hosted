# Verification backlog — claimed but not executed

Every entry here is something the code **claims** and the test suite does **not
prove on this machine**. They are not defects: each is either a slice that was
delivered in mechanism and needs one execution to close, or a proof that was
deliberately deferred to a later stage.

The register exists because the alternative — a green suite that quietly does
not test what it appears to test — is the failure mode this programme keeps
paying for. An entry leaves this file only when the command in *To prove it*
has been run and its result recorded on the entry.

**Environment fact behind most of it:** there is no Postgres on the build
machine. `docker-compose.yml` defines one (`postgres:16-alpine`), Docker is not
installed, and there are no CI workflows. Everything below marked
`needs: postgres` is blocked on that single absence.

Status values: `open` (never run), `blocked` (cannot run here), `partial`
(some of the claim is proven).

---

## V1 — Tenant `CREATE`/`DROP DATABASE` against a real server

| | |
|---|---|
| **Claim** | A tenant can be provisioned and dropped. |
| **Slice** | T6b (`T6b-tenant-databases.md` §7) |
| **Status** | `blocked` — needs: postgres |
| **What was run** | Provisioning *orchestration* against a fake admin and a real SQLite registry: order, compensation, resume, idempotency, confirmation, tombstone. The DDL asserted as strings: `CREATE DATABASE "tenant_x"`, `pg_terminate_backend` then `DROP DATABASE IF EXISTS "tenant_x"`, bind-parametered existence check, refusal of an unsafe identifier before any connection is built. |
| **What remains unproven** | That Postgres accepts those statements; that `AUTOCOMMIT` is required and sufficient; that terminating sessions lets `DROP` succeed; that `pg_database` answers the existence check as expected. |
| **To prove it** | `docker compose up -d postgres` then:<br>`python -m src.tenancy.bootstrap provision acme --name "Acme Ltd"`<br>`python -m src.tenancy.bootstrap report`<br>`python -m src.tenancy.bootstrap deprovision acme --confirm acme`<br>Assert `tenant_acme` appears in `SELECT datname FROM pg_database` after provision and is gone after deprovision, and that the registry row survives as `dropped`. |
| **Blocks** | The T6b gate sentence; any first real customer. |

## V2 — This application's migration chain on a fresh database

| | |
|---|---|
| **Claim** | `alembic upgrade head` produces a working schema. |
| **Slice** | T6b, and every slice before it |
| **Status** | `blocked` — needs: postgres |
| **What was run** | The fan-out mechanism proved end to end through a **throwaway** two-revision Alembic project on SQLite (all four drift states, upgrade to head, one broken database not blocking others). Offline compile checks on individual migrations (053). |
| **What remains unproven** | That migrations 001→057 apply, in order, to an **empty** Postgres. Every migration so far has been applied to a database that already existed; a fresh `createdb` has never been run through the chain. 057 is the newest link and has never been executed at all. |
| **To prove it** | `createdb fresh_check && ALEMBIC_DATABASE_URL=postgresql+asyncpg://…/fresh_check alembic upgrade head`, then `alembic current` = `057`, then run the suite with `DATABASE_URL` pointed at it. |
| **Blocks** | T6b; first-customer provisioning; any restore-from-nothing. |

## V3 — A request actually reaches the tenant's database

| | |
|---|---|
| **Claim** | Host → tenant → `get_db` → that customer's rows, and nobody else's. |
| **Slice** | T6b (`T6b-tenant-databases.md` §3) |
| **Status** | `blocked` — needs: postgres |
| **What was run** | Resolution in full (all three host outcomes, status filtering, `X-Forwarded-Host` ignored, apex refused, cache TTL/bounding/negative caching, request-to-request reset). `database_url_for` unit-tested including a password containing `/` and `@`. Engine cache tested with a fake engine. |
| **What remains unproven** | That `asyncpg` opens the derived URL, that a seeded row in `tenant_a` is invisible to a request for `tenant_b` **through the middleware**, and that the default database is untouched when a tenant resolves. |
| **To prove it** | Provision two tenants, seed one row each, set `TENANT_BASE_DOMAIN`, then `curl -H 'Host: a.tenants.…' /api/v1/coa/` and assert only A's row; repeat for B; assert the control database was never read. |
| **Blocks** | T6b gate; the "one customer cannot read another" claim itself. |

## V4 — The 27 Postgres-blocked tests

| | |
|---|---|
| **Claim** | Whatever those 27 tests assert. |
| **Slice** | Pre-existing (not introduced by the tenancy programme) |
| **Status** | `blocked` — needs: postgres |
| **What was run** | Nothing. They return **503 before their assertion executes** — verified on `test_orchestrator_routes.py::test_document_structured_error_maps_to_422`, which asserts `503 == 422`. So the behaviour is *not* being tested and the failure is a masked assertion, not a wrong result. |
| **The 27** | `tests/test_orchestrator_routes.py` (12) · `tests/integration/test_f57_chat_sale_invoice.py` (5) · `tests/test_orchestrator_duplicate_document.py` (3) · `tests/test_orchestrator_document_link.py` (3) · `tests/unit/test_multi_entity_scope.py` (2) · `tests/integration/test_orchestrator_e2e.py` (1) · `tests/integration/test_f58_invoice_draft_edit.py` (1) |
| **What remains unproven** | The orchestrator's error mapping, document linking and duplicate handling; the chat → sale → invoice integration path; multi-entity scope pass-through at the route layer. This is the **largest unverified surface in the repo** and it predates the programme. |
| **To prove it** | Run the full suite with Postgres up. Expect 27 green; investigate any that are not. |
| **Blocks** | Confidence in the orchestrator. Note it also means the T5b fixture fix to `test_orchestrator_e2e`'s fallback schema has never actually been exercised. |

## V5 — `enforce` as a deployment mode

| | |
|---|---|
| **Claim** | `ENTITY_SCOPE_MODE=enforce` refuses unscoped statements instead of recording them. |
| **Slice** | T6a (`T6-tenant-context.md`) |
| **Status** | `partial` — the known blocker is resolved; the deployment-wide drain is not run. |
| **What was run** | Unit tests set `enforce` and assert the 400 on a missing entity and the `UnscopedQuery` on an unscoped read/write. Proven at unit level. P9 added the end-to-end version for documents: with `enforce` and a bound scope, upload/list/get succeed, another entity's document is a 404 on every read route, and a read with no scope raises `UnscopedQuery` (`test_tenancy_trust_boundary.py::test_documents_are_entity_scoped_and_enforce_is_armed`). |
| **What remains unproven** | That a **real deployment** can run `enforce` without 500s — i.e. that `violations()` drains to empty under real traffic first. Arming it without that evidence is the step that would break the scheduler. |
| **Was known to be blocked — now resolved (P9, 2026-12-03)** | T7 found the concrete reason `violations()` could not drain: `Document` is `EntityScoped` but its six routes declared `scope="tenant"`, and `list_documents` issued `select(Document)` with no entity predicate — so `enforce` would 500 every document route. The owner **reversed** that decision: documents are attributable (all six routes `entity:required`, creation refuses 422 `document_entity_required` when no entity can be named, deduplication is per entity, migration 063 attributes legacy rows only when unambiguous). The known mismatch is closed; the remaining claim is now the runtime measurement below, not a known surface. `T7-trust-boundary.md` §5 records the reversal. |
| **To prove it** | Run with `ENTITY_SCOPE_MODE=log` under real traffic, drain `violations()`, then flip to `enforce` and watch for `UnscopedQuery`. |
| **Blocks** | The stronger form of the isolation claim ("queries cannot span companies" as an enforced property rather than a recorded one). |

## V6 — Engine eviction reclaims real sockets

| | |
|---|---|
| **Claim** | The per-tenant engine cache is bounded and disposes evicted pools. |
| **Slice** | T6b |
| **Status** | `partial` |
| **What was run** | LRU order, cap enforcement and `dispose()` calls asserted with a fake engine. |
| **What remains unproven** | That real `asyncpg` pools release their sockets, and that the 50-engine cap × (5 + 10) connections is a sane per-worker budget in practice. |
| **To prove it** | Load test resolving > 50 tenants in one worker; watch file descriptors and Postgres `pg_stat_activity`. |
| **Blocks** | Nothing today. Blocks the "50 tenants per worker" claim before PgBouncer. |

## V7 — Formance queries derive `ledger_name` from the resolved entity

| | |
|---|---|
| **Claim** | A Formance query keys on the ledger of the *resolved* entity, never on caller input. |
| **Slice** | T7 (companion proof, `TENANCY-ISOLATION.md` §7) |
| **Status** | `open` |
| **What was run** | Nothing. The selector's source has never been audited for caller-supplied `ledger_name`. |
| **What remains unproven** | That no route accepts a ledger name from the request; that every Formance call derives it from `current_entity_scope`. |
| **To prove it** | AST/route audit for `ledger_name` flowing from a parameter, plus a test that two entities' ledgers are disjoint. |
| **Blocks** | T8's adversarial matrix. |

## V8 — Export and backup paths are entity-scoped

| | |
|---|---|
| **Claim** | Bulk export/backup does not leak across entities. |
| **Slice** | T7 (companion proof) |
| **Status** | `open` |
| **What was run** | Nothing. These paths bypass the ORM by design, so T3's listener never sees them. |
| **What remains unproven** | That any export/backup path filters by entity, or is admin-only and declared as such. |
| **To prove it** | Enumerate every non-ORM read path and assert its scope. |
| **Blocks** | T8. |

## V9 — The adversarial matrix

| | |
|---|---|
| **Claim** | Every declared isolation property is enforced, on every route. |
| **Slice** | T8 (`T8-adversarial-matrix.md`) |
| **Status** | `verified` for the no-database half; **root isolation is V10** |
| **What was run** | 281 generated cases from `tests/fixtures/route_manifest.json`: 127 entity-scoped HTTP routes refuse a malformed `X-Entity-Id` with 400; 126 of them refuse a *missing* entity with 400; 32 non-entity routes are **not** refused, proving the binding follows the declaration rather than applying globally. No database is needed because the binding runs before body validation and before any session opens — verified directly (`POST /api/v1/coa/` → 400, not 422). |
| **What it found** | T7 §5 claimed `documents` was the only `tenant`-scoped surface over an entity-scoped model. A second existed: `GET /entities/{entity_id}/tax-registrations` took the entity in the path, filtered correctly, and bound no scope — so `enforce` would have 500'd it. Fixed by teaching the binding to accept a path parameter and reclassifying the route. |
| **What remains** | That a scoped request cannot *reach* another entity's rows. The matrix proves enforcement is wired, not that roots are disjoint. |

## V10 — Root isolation at scale

| | |
|---|---|
| **Claim** | A request scoped to entity A cannot read or write entity B's rows, on any route. |
| **Slice** | T8's behavioural half |
| **Status** | `blocked` — needs: postgres |
| **What was run** | One end-to-end instance: T6a drives a real request through a real `AsyncSession` over SQLite with a synthetic model and shows entity A sees only A's rows while `off` sees all three. |
| **What remains unproven** | The same, generalised to the real handlers. They need Postgres-only constructs (`gen_random_uuid()`, `JSONB`, the invitation CHECK), so they cannot be mounted on SQLite. |
| **To prove it** | With Postgres up: seed two entities with a row each per table, drive every entity-scoped route once per entity, and assert zero overlap — the T8 matrix, run with a database instead of an overridden `get_current_user`. |
| **Blocks** | The programme's acceptance criterion in its strong form ("zero leaks"). V9 gives "zero unenforced declarations"; this gives "zero reachable rows". |

---

## Known gaps (not unproven — deliberately not built)

These are **defects or deferrals**, not missing proofs. They must not be
mistaken for "needs a Postgres".

| # | Gap | Consequence | Where it is named |
|---|---|---|---|
| G1 | **Background jobs do not iterate tenants.** The scheduler, report runner and outbox replay call `get_db` with no request. | In a hosted deployment they run against the **control database**. Anyone enabling scheduled work hosted gets wrong results, and possibly writes into the control plane. | `T6b-tenant-databases.md` §8 |
| G2 | The chat WebSocket installs no attribution actor. *(Its `module`/`access` **is** now enforced — T7 closed that half.)* | Rows the chat path creates get `created_by = NULL`; `ATTRIBUTION_MODE=log` records a violation each time. Fails into the log, not into corruption. | `T7-trust-boundary.md` §4 |
| G3 | Roles are tenant-wide; no per-company membership. | Entity scope is a **correctness** boundary, not authorisation: a tenant user may name any of its entities. | `T5b-invites.md`, `T6-tenant-context.md` §5 |
| G4 | Every database gets every table, including an empty `tenants` table. | Cosmetic; one chain means one head. | `T6b-tenant-databases.md` §8 |
| G5 | No slug rename. | Schema is shaped for it; the operation is not implemented. | `T6b-tenant-databases.md` §8 |
| G6 | `MIGRATION-CAM.md` decisions D1–D8 are committed; no migration has been executed. | Deferred by owner sequencing until the core is stable. | `MIGRATION-CAM.md` |
| G8 | **Our builder cannot hold two currencies in one transaction**, and amounts are fixed at 2 decimals. | Multi-currency sales are posted at spot in base currency; a marketplace settling EUR into a GBP account cannot be one transaction. **Verified live 2026-12-02:** the ledger accepts two assets in one transaction (200), `JPY/0` and `BTC/8` too — so the limit is entirely ours. | `investigation/FORMANCE-COVERAGE.md` F1/F2, §7 |
| G9 | **Greedy Dr↔Cr pairing** in `build_formance_postings`. | Balances are always correct; which credit funded which debit is arbitrary. A marketplace payout mirrors as flows that do not match the payout breakdown. `verify_parity` compares balances, so it cannot detect this. | `investigation/FORMANCE-COVERAGE.md` F3 |
| G10 | **One full settlement per invoice; credit notes are full-invoice only.** | Partial payments, deposits and partial refunds cannot be recorded. | `investigation/FORMANCE-COVERAGE.md` F5/F6 |
| G11 | **No COGS/stock relief on sale**; no fee/clearing/refund accounts in any template. | A physical-goods sale leaves inventory untouched; marketplace fees have no conventional home. | `investigation/FORMANCE-COVERAGE.md` F4/F7 |
| G7 | **No JWT refresh.** `ACCESS_TOKEN_TTL` is 900 s with no refresh token, so users re-enter a password every 15 minutes. | Deliberate: a correct refresh needs rotation + revocation (its own table, migration and revocation story). Sliding renewal of the access token would let a stolen token live forever — worse than nothing. | `T7-trust-boundary.md` §6 |

## Fixed during the Formance investigation (2026-12-02)

Three live defects in `src/services/formance_client.py`, invisible to the suite
because every test mocked `create_transaction` or faked the ledger. They are
listed here rather than deleted, for the same reason as the entries above: the
fact that they were once live is why the regression file exists.

| # | Defect | Fix |
|---|---|---|
| C1 | `create_transaction` raised `KeyError: 0` **after** a successful post (v2.3.21 returns `{"data": {"id": …}}`; the client indexed `data[0]` and looked for `txid`). Every retry therefore created another transaction. | `_created_transaction_id` accepts both envelopes and returns `None` rather than raising |
| C2 | `_normalise_transaction` read `txid`; the wire field is `id`, so every transaction came back `txid: null` | reads `id`, falls back to `txid` |
| C4 | `create_ledger` posted to `{base}/v2/{ledger}` while every other method used `{base}/{ledger}` — one of the two was always wrong, and the 404 was swallowed as "Formance unreachable" | base URL normalised once in `__init__`; a non-duplicate 400 is now reported, not swallowed |
| C3 | `get_balances` called `/{ledger}/balances`, which 404s on v2.3.21 — so **parity could never have compared against a live ledger** | reads `/{ledger}/accounts?expand=volumes` and normalises `volumes[asset].balance` |

Regression coverage: `api/tests/unit/test_formance_client_wire.py`, built from
payloads recorded off the running server.

## Recording a result

When one of these is closed, replace the row's `Status` with
`verified <date>` and add the command's output beneath it. Do not delete the
entry: the fact that it was once unproven is the reason it is trusted now.
