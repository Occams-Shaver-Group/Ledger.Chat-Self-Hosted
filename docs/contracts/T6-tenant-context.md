# T6a — Entity context: the request decides the scope

**Status:** delivered. T6 is split; see §7 for what T6b still owes.

## 1. The gap this closes

T3 built the filter and a switch nobody threw. `ENTITY_SCOPE_MODE` was `off`,
nothing in the application set `current_entity_scope`, and the contract said
arming was T6's job. So for four slices the ledger has had a tested predicate
injector that never ran, and every query was exactly as unscoped as it was
before T3 existed.

T6a is the missing half: the request now resolves *which* entity it acts for
and installs it, and the default mode moved from `off` to `log`.

## 2. Where the entity comes from

Two signals, and **they must agree**:

| Signal | Notes |
|---|---|
| `X-Entity-Id` header | Canonical. Uniform; works on every route. |
| `entity_id` query parameter | Already how callers pass it (F39). Kept so there is no flag day. |
| `entity_id` path parameter | Added in T8: several routes spell the entity into the URL (`/entities/{entity_id}/tax-registrations`). Without this signal they had to stay `tenant`-scoped and were therefore unbound. |

If **any two** are present and name different entities the request is refused
with **400** — the check is over however many signals a request carries, not
over a pair. Choosing one would be a policy a caller could exploit by sending both;
refusing is the only answer that cannot smuggle a second entity past a client
that believes it is bound to the first.

A blank value is treated as **absent**, not invalid: proxies add empty headers,
and an empty header is not a request for entity `""`. A malformed value is
**400**, named after its source.

**The JSON body is not read.** A dependency that consumed `request.body()`
would take a second copy of a possibly large upload. Routes that carry
`entity_id` in the body are bounded *instead*: T3's listener ANDs the current
scope onto every ORM statement, so a body naming a different entity reads and
writes zero rows rather than crossing over. Where body and scope disagree the
scope wins — the safe direction. The cost is silence: a caller who sends the
wrong entity in the body gets an empty result, not an error.

## 3. The declaration decides

`PermissionRoute.__init__` appends `Depends(bind_entity_scope(scope))` to every
route whose declaration is `entity:required` or `entity:optional`. There is no
second list of scoped routes to keep in sync — the description *is* what binds.

| Declared scope | Bound? | Why |
|---|---|---|
| `entity:required` | yes | The route acts for one company. |
| `entity:optional` | yes, when given | `POST /tools/execute` — the tool may or may not be entity-bound. |
| `tenant` | no | Listing companies, managing users: binding these would hide the rows they exist to show. (Documents used to be listed here; P9 made them `entity:required`.) |
| `self` | no | The route acts for the caller, not a company. |
| `none` | no | `/health`. |

The dependency is added **unconditionally** — not behind `PERMISSION_MODE` —
because it has its own switch and must stay independent of whether permissions
are recorded, enforced or bypassed. It returns immediately in `off`, so a
deployment that has not moved `ENTITY_SCOPE_MODE` behaves exactly as before.

## 4. Modes

The same `ENTITY_SCOPE_MODE` T3 defines, read **at request time**:

| Mode | Binding | Unscoped statements |
|---|---|---|
| `off` | none — the header is not even read | untouched |
| **`log` (default)** | bound when supplied | recorded in `violations()`, allowed |
| `enforce` | bound; `entity:required` with none is **400** | raise `UnscopedQuery` |

**The default moved from `off` to `log` in this slice.** The reasoning is T5a's,
applied to the same problem: a mode that measures first beats a mode that
either does nothing or breaks the scheduler. `enforce` is deliberately *not*
the default because it turns every unscoped statement into a 500, and for a
nightly scheduler that is an outage.

What this means precisely: **entity scoping starts filtering for any request
that names an entity.** A request that names none is untouched in `log`, which
is why a self-hosted install (no entity signal) sees no change.

## 5. What this does NOT prove

**It is a correctness boundary, not an authorization boundary.** Roles are
tenant-wide (T5b). A user entitled to the tenant may name *any* entity of that
tenant, and this binds it. Per-entity membership — a bookkeeper restricted to
one of five companies — remains the deferred refinement T5b named.

So the honest claim is "queries cannot silently span companies", not "users
cannot see each other's companies".

**A bound scope hides `entity_id IS NULL`.** The criteria is
`entity_id == scope`, which excludes NULL. NULL is the legacy/global book and
is what a self-hosted install's rows look like. Correct for a multi-company
tenant; wrong for a single-company install whose rows predate the column. A
self-hosted deployment must stay on `off`/`log` with **no** entity signal — and
the risk is a client starting to send one. Pinned by
`test_a_bound_scope_hides_legacy_rows`.

**The chat WebSocket binds itself.** `PermissionRoute` is an `APIRoute`; a
WebSocket route is a different class and receives none of its dependencies. The
socket declares `entity:required`, so `@websocket_entity_scope` does the
binding in-handler. A test asserts the marker is present, so the exemption
cannot become aspirational.

**Two gaps on that socket remain, deliberately.** It enforces no
`module`/`access` permission and installs no attribution actor, for the same
structural reason. That is a T4 gap, not a T6 one; closing it changes chat
authorization and deserves its own review. Recorded for **T7**.

**A lost context loses the scope.** A handler that hands work to a task or
thread without copying the context drops the `ContextVar`; in `enforce` the
listener then raises rather than silently widening. Loud, not silent, but the
operator meets it as a 500 on that route.

## 6. The evidence bucket is bounded

`log` used to be a test-only mode, where an unbounded list is harmless. As a
deployment mode it is not: an unscoped read on a busy route would append one
row per statement forever, each holding its full SQL text. That is the shape of
every unbounded in-process buffer that has ever become an outage.

`MAX_RECORDED_VIOLATIONS = 1000` keeps the useful head (oldest first is the
first code path an operator fixes), and `dropped_violations()` reports the rest.
A cap must never hide that it capped.

## 7. What T6b still owes

T6a is the *entity* axis — intra-tenant, row-level. T6b is the *tenant* axis —
inter-customer, database-level — and is not started:

- **Tenant resolver** — host/subdomain → tenant → database URL.
- **DB-per-tenant provisioning** — create and drop a customer database.
- **Alembic fan-out** — migrate every tenant database, with drift detection.

Gate for T6b: *a tenant can be provisioned and dropped; `alembic upgrade head`
reaches every tenant database and reports which are behind.*

These are orthogonal. Arming entity scope did not need DB-per-tenant, and
DB-per-tenant does not filter rows within a company. Splitting them let the
security-relevant half land with a hard gate instead of waiting on
infrastructure.

## 8. Acceptance

| Check | Result |
|---|---|
| Full suite, default (`log`) | 3329 passed, 27 failed — the same 27 pre-existing Postgres-availability failures, **zero new** |
| Full suite, `off` | identical failure set |
| New tests | 28 across `test_tenancy_context.py` + the cap test |
| End-to-end filter proof | a request naming entity A sees only A's rows; the same request in `off` sees all three |
| Manifest | 160 routes, unchanged — the binding adds dependencies, not routes |
| `@isolated` ordering | preserved; `decl_order_ok` green for every route |

## 9. Provenance

- `T3-entity-scope.md` — the mechanism this slice arms.
- `T5b-invites.md` — why roles are tenant-wide, and the deferred refinement.
- `TENANCY-ISOLATION.md` §8 — the build sequence.
- Owner decision 2026-12-02: database-per-customer (T-D1), which makes the
  tenant axis a database boundary and leaves the entity axis to this slice.
