# T6b — Tenant databases: resolver, provisioning, Alembic fan-out

**Status:** delivered in mechanism; **the `CREATE DATABASE` half is not
executed** — see §7. T6a (`T6-tenant-context.md`) is the entity axis; this is
the tenant axis.

## 1. The two axes

| | Entity (T6a) | Tenant (T6b, this) |
|---|---|---|
| Boundary | a company inside one customer | one customer |
| Level | rows, `entity_id` | a whole database |
| Enforced by | `ENTITY_SCOPE_MODE` predicate injection | which database `get_db` connects to |
| Owner decision | T5b (roles are tenant-wide) | **T-D1: database-per-customer** |

They are orthogonal, and both are needed: entity scoping stops a query
silently spanning companies; tenant resolution stops a request reaching another
customer's server-side data. Neither substitutes for the other.

## 2. What a tenant is

One row in `tenants`, in the **control database** (`DATABASE_URL`):

| column | meaning |
|---|---|
| `slug` | the subdomain label, lowercase, `^[a-z][a-z0-9_]{0,62}$` |
| `database_name` | the Postgres database, **stored not derived** |
| `status` | `provisioning` / `active` / `suspended` / `dropped` |

`database_name` is stored because it is an *identity*. Deriving it from `slug`
would mean that renaming a slug silently repointed traffic at a different
database; a stored name keeps the row and the data together. Renaming a slug is
a routing change and must not be a data-location change.

The row is **never deleted**. `dropped` is a tombstone; resolution refuses it.
A deleted row erases the fact that the customer existed, which is the history a
disputed deletion or a data-export request needs.

## 3. Resolution — the property that matters

Resolution selects **which database is read**, so a resolver that can be
confused is not a routing bug, it is one customer reading another's books.
Four rules, each tested:

1. **`Host` only.** `X-Forwarded-Host` is client-supplied; trusting it lets an
   attacker name a victim's tenant and be served that customer's database. A
   proxy must rewrite `Host` (nginx: `proxy_set_header Host $host`).
2. **Three outcomes, one falls back.** A host is not-a-tenant-host (apex, API
   host, or no base domain — self-hosted), a well-formed tenant host, or a
   malformed one. A host *under* the base domain that is not exactly one label
   deep is **refused**, not guessed: `a.b.<base>` is indistinguishable between
   a misconfiguration and an attack, and both deserve a 404.
3. **Status is part of resolution.** `provisioning`, `suspended` and `dropped`
   are all "not found". Falling back to the default for a real-but-inactive
   tenant would serve the control database.
4. **`enforce` is not the only guard: the apex is refused too.** In hosted mode
   a request that resolves no tenant may only reach `CONTROL_PATHS`
   (`/health`, `/docs`, `/redoc`, `/openapi.json`, `/docs/oauth2-redirect`).
   Without this the apex host would be a side door into the registry and every
   other control table — the hole a "tenants only" resolver leaves open.

Refusals are a constant generic 404 (`Unknown tenant`), so an unauthenticated
caller learns neither which tenants exist nor what state one is in.

**Inert by default.** Unset `TENANT_BASE_DOMAIN` ⇒ every host is
not-a-tenant-host, nothing is bound, `get_db` serves the default database and
nothing is refused. A self-hosted install is byte-for-byte unchanged.

## 4. Lookup caching

The registry would otherwise be the hottest row in the system. A TTL cache
(30 s) is bounded at 512 entries and **caches misses too**, so a client spraying
random hostnames cannot grow a dict without limit or turn one request into one
query each. `provision`/`deprovision` invalidate the affected slug.

A registry *outage* is not caught by the resolver: it propagates as a 500. A
database outage must never degrade into a fallback to the control database.

## 5. Provisioning — the order is the safety

```
insert row (status=provisioning)      ← resolution refuses this status
create database
alembic upgrade head
set status=active                     ← only now is it reachable
```

Deprovisioning is the mirror: **mark `dropped` first, then drop the database.**
The opposite order leaves a window where the registry says `active` and the
database is gone, so requests fail with a connection error instead of a clean
404.

A migration failure **compensates fully**: the partial database is dropped and
the row removed, so `provision` is atomic by compensation and simply retryable.
Nothing is lost — it is the first provision, so the database holds only a
partial schema.

`deprovision_tenant` requires `confirm_slug == slug`. Deleting a customer's
books must not be one shell-history accident away, and a boolean flag is too
easy to pass by default.

**`CREATE DATABASE` takes an identifier, not a bind parameter.** Every database
name passes `validate_database_name` (`^[a-z_][a-z0-9_]{0,62}$`) *before* it
reaches SQL, and the Postgres implementation quotes it as well. Validation is
the guarantee; quoting is the second lock. This is the one place a string
reaches DDL.

## 6. Alembic fan-out

`report_drift` asks each database for its revision and compares it with head:

| state | meaning | what to do |
|---|---|---|
| `current` | at head | nothing |
| `behind` | readable, older | `upgrade` |
| `unmigrated` | reachable, no `alembic_version` table | expected for a new tenant; `upgrade` |
| `error` | cannot be read | investigate; **do not** treat as a fresh tenant |

The `unmigrated`/`error` split is made by asking the same connection a second,
trivial question (`SELECT 1`) rather than by matching a dialect-specific error
code. Conflating the two makes every new tenant look like a broken one.

`upgrade_targets` reports failures **per tenant and continues**: one corrupt
customer must not fail a deploy for everyone else. The caller sets the exit code
from the returned list. A tenant whose version marker was rewound under a newer
schema is reported, not hidden — Alembic is not idempotent across that.

The URL travels in `Config.attributes`, never in the environment: mutating
`DATABASE_URL` to migrate one tenant would also redirect any request the same
process is serving. `alembic/env.py` now reads
`attributes["database_url"] → ALEMBIC_DATABASE_URL → DATABASE_URL`.

## 7. What is proven, and what is not

**Proven here (3429 passed, 27 pre-existing failures, zero new):**

- resolution: all three host outcomes, status filtering, unspoofability,
  cache bounding/TTL/negative-caching, request-to-request reset;
- provisioning: order, compensation, idempotency, resume, confirmation,
  tombstone, and that only `active` is visible to the resolver;
- the DDL: `CREATE DATABASE "x"`, session termination before
  `DROP DATABASE IF EXISTS "x"`, bind-parametered existence check, and
  refusal of an unsafe identifier *before* a connection is built;
- fan-out: all four states, and `upgrade` reaching head for a genuinely-behind
  and a fresh database, driven through a real Alembic project on SQLite.

**Not proven, and named rather than implied:** `CREATE DATABASE` and
`DROP DATABASE` **are not executed** against a real Postgres. There is no
Postgres server on the build machine (`docker-compose.yml` defines one; Docker
is absent, and the same absence is why 27 tests fail). The fan-out is proven
with a throwaway SQLite migration chain, not with this application's
Postgres-only chain.

So the gate — *"a tenant can be provisioned and dropped; `alembic upgrade head`
reaches every tenant database and reports which are behind"* — is met in
**mechanism**, and the execution half must be run once against a real Postgres
before T6b is called complete. That is a one-command check, not new work:
`python -m src.tenancy.bootstrap provision acme` then `report`.

## 8. Named limitations

- **Background jobs do not iterate tenants.** The scheduler, the report runner
  and the outbox replay call `get_db` with no request, so in a hosted
  deployment they run against the **control database**. That is wrong for a
  hosted install and must become a per-tenant loop before any scheduled work is
  enabled there. It is the most important open item in this slice.
- **Every database gets every table**, including an empty `tenants` table in
  each tenant database, because one chain means one head. A second branch would
  have to be kept in lockstep for no runtime benefit.
- **The engine cache is per-process.** Each worker holds its own pools; the cap
  (50) is a connection-budget limit, not a tenant limit. A tenant used again
  after eviction reconnects.
- **No per-tenant connection budget.** 50 cached engines × (5 + 10 overflow) is
  the worst case per worker; that is fine at today's scale and will need a
  shared pooler (PgBouncer) long before 50 tenants are active per worker.
- **Slug renames are not implemented.** The column and the stored
  `database_name` are shaped for it; the operation is not.

## 9. Provenance

- `T6-tenant-context.md` — the entity axis (T6a).
- `TENANCY-ISOLATION.md` §8 — the build sequence.
- Owner decisions 2026-12-02: **database-per-customer** (T-D1); two repos.
- `docker-compose.yml` — the Postgres this slice could not execute against.
