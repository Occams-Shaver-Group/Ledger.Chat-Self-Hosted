# TENANCY-ISOLATION

**Status:** programme contract. First slice (T1) is being built; T2–T8 are specified, not started.
**Date:** 2026-12-02
**Scope:** what must be true before the cloud tier takes a paying customer on a shared deployment.

This is the launch gate. `MIGRATION-CAM.md` is deliberately built **after** this and after a
drift check, because the migration importer writes into the same ledger the tenancy layer has
to fence.

---

## 1. Why

An audit of `api/src` at `afd1222` confirmed four blockers and found twelve things the source
spec did not mention. The relevant ones:

- **Entity scoping is half-finished.** `vat_service.py:271-284` builds `select(Transaction)`
  filtered on status and date only — no `entity_id` — so the 9-box return at `:416-426` pools
  every entity's 2210/2220 into box 1 and box 4. `vat_periods` has no entity column at all.
  `GET /transactions/` and `GET /bank/accounts` take no `entity_id`; the service supports it,
  the route never passes it.
- **Authorisation does not exist.** Authentication does. `require_module_access` with a full
  permission matrix sits at `middleware/auth.py:229` with **zero call sites**. A `viewer` can
  create, post and reverse transactions, file VAT returns and submit to HMRC.
- **There is no tenant model.** `users` has no organisation and no membership table; `role` is
  one global role, so an accountant on company A can write into company B.
- Documents are global (no `entity_id`, no `user_id`); chat memory is keyed by user+session,
  not entity; CORS is `*` with credentials; the JWT has a 900 s lifetime and no refresh.
- `GET /api/v1/entities/` is authenticated but **unscoped**: any logged-in user sees every
  company on the deployment. Its docstring claims the opposite — the docstring is the defect.

## 2. Decisions

| # | Decision | Consequence |
|---|---|---|
| T-D1 | **Database-per-customer.** One Postgres server, one database per tenant, app routes by subdomain. | Isolation is structural, not a matter of query discipline. Downgrades the VAT bug from a cross-customer leak to a within-customer correctness bug. Structurally solves global documents, global users, chat bleed and all-or-nothing backup. |
| T-D2 | **Two repos, verifiable import.** Self-hosted and cloud-hosted stay separate; the import is a script with a hash manifest, never a manual copy. | Drift is provable rather than suspected. |
| T-D3 | **Deny by default.** A route that has not declared its isolation contract cannot serve a request. | Classification is derived from code, never hand-maintained, so route #148 fails the build until it declares itself. |
| T-D4 | **Audit mode before gate mode.** | You cannot annotate 147 routes behind a red build and still tell progress from breakage. |

## 3. The rule

Two orthogonal axes, plus a permission.

```python
Auth  = Literal["public", "authenticated"]
Scope = Literal["none", "self", "tenant", "entity:required", "entity:optional"]

def isolated(*, auth: Auth, scope: Scope, module: str | None = None, access: str = "read"): ...
```

| Scope | Meaning |
|---|---|
| `none` | no session and no ledger data (health) |
| `self` | the caller's own record only (`/auth/me`) |
| `tenant` | whole-tenant data (`/entities/`, `/approval-settings/`) |
| `entity:required` | exactly one `entity_id`; unscoped access is an error |
| `entity:optional` | filter accepted and applied when present |

`module` + `access` feed the existing permission matrix — the one with no call sites.

## 4. Enforcement

**4a. Automatic scoping (reads).** Entity-bearing models inherit `EntityScoped`; one
`do_orm_execute` hook injects `with_loader_criteria(cls.entity_id == ctx.entity_id)` for every
scoped mapper. This is why the rule is worth having: the 9-box VAT bug becomes *inexpressible*
rather than fixed once.

**4b. Tripwire (writes).** `with_loader_criteria` does not constrain UPDATE/DELETE, so the same
hook asserts a predicate is present on write statements, and raises when no scope is set.

**4c. Core-select ban.** Core `select(Table)` and `text()` bypass the mapper. No route, service
or scheduler may use them against an entity-scoped table. AST-lintable, and therefore a hard
rule rather than a preference.

**4d. NULL is a tenant violation.** `entity_id` stays nullable so one schema serves
self-hosted (where NULL is the legacy global book); under `DEPLOYMENT_MODE=cloud` the tripwire
treats NULL as a failure.

## 5. The eight generated tests

| # | Test | Generated from | Asserts |
|---|---|---|---|
| 1 | `every_route_declares_its_isolation` | `app.routes` | routes == declarations, exactly; unclassified or stale → fail |
| 2 | `public_routes_are_the_blessed_set` | manifest | equality with an enumerated list |
| 3 | `entity_routes_reject_foreign_entity` | every `entity:required` route × id params | A2's id, B1's id, absent, malformed → 403/404/422, never a 200 carrying another entity's row |
| 4 | `entity_routes_never_return_unscoped_rows` | same | no row in the payload has `entity_id != A1` |
| 5 | `write_routes_enforce_the_role_matrix` | every write route × 5 roles | `viewer` gets 403 everywhere |
| 6 | `write_routes_record_an_actor` | every write route | mutated row carries `created_by` == caller |
| 7 | `no_core_selects_on_scoped_tables` | AST scan | zero violations |
| 8 | `tenant_resolution_cannot_be_spoofed` | resolver | A's token on B's host → 401; no `create_async_engine` outside the tenancy module |

Tests 3 and 4 are the ones that matter; the rest is hygiene around them.

## 6. Acceptance (binary)

- Zero unclassified routes; the public set is 10, enumerated rather than size-capped
  (9 until T5b added `POST /auth/invites/accept`).
- Every entity-scoped model in the mixin. **Satisfied by T3 + T3b** (15 tables, then the
  6 ledger tables T3's module scan missed). `approval`, `report` and `chat_memory` still
  need the explicit decision §5 records.
- Adversarial matrix green.
- The suite runs in the normal `pytest` invocation, not a special target.

## 7. Not covered here (companion proofs)

- **LLM context bleed** — `chat_memory` is keyed by user+session, not entity.
- **Formance cross-reads** — queries key on `ledger_name`; the selector must derive from the
  resolved entity, never from input. *(Tracked as V7 in `../VERIFICATION-BACKLOG.md`.)*
- **Export and backup paths** — these bypass the ORM by design. *(V8.)*
- **Declared cross-entity reports** — a report that legitimately sums across entities is
  indistinguishable from a leak by shape; the exemption list is the review artefact.

Anything in this section that is claimed but not executed belongs in
[`../VERIFICATION-BACKLOG.md`](../VERIFICATION-BACKLOG.md), not here. That file
is the single register of "asserted, not yet proven" across every slice.

## 8. Build sequence

| # | Slice | Gate |
|---|---|---|
| **T1** | Isolation inventory (AST audit tool, read-only) | Reports every route, every router's auth status, every model's entity column; self-consistent against the source; zero behaviour change |
| T2 | `@isolated` decorator + golden manifest + deny-by-default test | A new undeclared route fails the build |
| T3 | `EntityScoped` mixin + session hook + the columns | **Delivered** (T3: 15 tables, migration 053; T3b: the 6 ledger tables T3's module scan missed, migration 054) |
| T4 | Permissions enforced from each route's declaration | **Delivered.** `viewer` cannot post; matrix covers all 27 declared modules |
| T5a | `created_by` on transactions, postings, invoices, credit_notes + actor stamping | **Delivered.** `log` is the default because schedulers and importers have no user |
| T5b | Invitations: hashed single-use expiring tokens, accept flow | **Delivered.** An owner adds a bookkeeper without sharing a password. Roles are tenant-wide; per-company roles are a deferred refinement, named in the contract |
| T6a | Entity context: the request resolves the entity, `PermissionRoute` binds it from the declaration, **`ENTITY_SCOPE_MODE` defaults to `log`** | **Delivered.** Entity scoping starts filtering for any request that names an entity; unscoped statements are recorded, not refused. `enforce` remains an operator step |
| T6b | Tenant resolver, DB-per-tenant provisioning, Alembic fan-out | **Delivered in mechanism, not in execution.** Registry, `Host`→database resolution (unspoofable, fail-closed, apex refused), provision/deprovision CLI, drift fan-out all tested. **`CREATE DATABASE` never ran here** — no Postgres on the build machine; `T6b-tenant-databases.md` §7 names the gap. Background jobs still do not iterate tenants (§8) |
| T7 | Trust boundary: entities list scoping, documents, CORS, login throttle, JWT refresh; the chat socket's unenforced `module`/`access` | **Delivered in part.** Login throttled on two keys (pair + client); CORS `*` no longer carries credentials; the socket's declared permission is enforced (and refuses nobody, because `chat` read is `viewer`). **Deferred:** JWT refresh (G7 — needs rotation/revocation, its own slice); socket attribution (G2). **Found then resolved:** `enforce` was blocked by the documents surface; the owner reversed that decision (P9) — documents are attributable, all six routes bind an entity, and the armed mode is proven in tests (`T7-trust-boundary.md` §5; the runtime drain remains V5) |
| T8 | Adversarial matrix (tests 3–4) generated from the manifest | **Delivered for the no-database half.** 281 generated cases over 127 entity-scoped + 32 non-entity HTTP routes: every entity route refuses a bad entity before its handler runs, no non-entity route does. Found and fixed a second `enforce` blocker (`tax-registrations`). **Root isolation at scale needs Postgres** — V10 in `../VERIFICATION-BACKLOG.md` |

T1 is read-only; T2 is the point of no return for every later route.

## 9. Provenance

- Audit of `api/src` @ `afd1222`, 2026-12-02 (four blockers confirmed with file:line; twelve
  surprises).
- `docs/contracts/MIGRATION-CAM.md` — the work that must wait for this.
- Owner decisions 2026-12-02: database-per-customer; two repos with verifiable import.
